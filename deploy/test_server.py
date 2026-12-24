"""Tests for server.py, db.py and broker.py. Run from anywhere:

    python deploy/test_server.py

Uses a temporary data folder and free ports, so it never touches a running
server or its database.
"""
import asyncio
import base64
import contextlib
import gzip
import http.client
import io
import json
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["GWENT_DATA_DIR"] = _tmp.name
os.environ["GWENT_USE_SQLITE"] = "1"

KEG, POWDER = 49085943257433578, 317845682944953259


def _reward(event_type, params, options, slots=1):
    def block(goods):
        return {"item_definitions": [], "currencies": [], "cards": [], **goods}
    return {"id": "1", "event_type": event_type, "event_params": params,
            "rewards": {"slots": slots, "with_repititions": False,
                        "options": [{"chance": c, "rewards": block(g)} for c, g in options]}}


def _ore(n):
    return {"currencies": [{"id": 1, "amount": n}]}



REWARDS = [
    # two seasons: only the newest counts
    *[_reward("rank_up", {"season_id": s, "rank_id": str(r)}, [(1, _ore(ore))])
      for s, ore in (("5", 999), ("6", 7)) for r in range(2, 22)],
    *[_reward("season_end", {"season_id": "6", "rank_id": str(r)},
              [(1, {"item_definitions": [{"id": 1}, {"id": 30150}], **_ore(10)})]) for r in range(2, 22)],
    *[_reward("quest_complete", {"quest_definition_id": q}, [(1, _ore(40 if q % 2 else 60))]) for q in range(1, 24)],
    # Arena, like the original: ore in a range, and a card for all nine wins
    *[_reward("quest_complete_optional_objective", {"quest_objective_definition_id": 1000001, "value": wins},
              [(1, {"item_definitions": [{"id": 1}]}),
               (1, {"currencies": [{"id": 1, "amount": 100 + wins, "min_amount": 100 + wins, "max_amount": 110 + wins, "step": 5}]}),
               *([(0.5, {"cards": [{"amount": 1, "card_rarity": "Legendary", "premium": False}]})] if wins == 9 else [])],
              slots=3) for wins in range(10)],
    _reward("level_up", {"level": 1}, [(1, {})]),
    _reward("level_up", {"level": 2}, [(1, {"item_definitions": [{"id": 1}]})]),
    _reward("level_up", {"level": 3}, [(1, {"cards": [{"amount": 1, "card_rarity": "Legendary", "premium": True}]})]),
    _reward("progression_tier_finished", {"daily_progression_stage": 1}, [(1, _ore(100))]),
    _reward("progression_tier_finished", {"daily_progression_stage": 2}, [(1, _ore(75))]),
    _reward("progression_small_reward", [], [(0.5, _ore(15)), (0.5, _ore(15))]),
    _reward("accomplishment", {"accomplishment": "challenge_x"},
            [(1, {"cards": [{"amount": 2, "card_definition_id": "20257201"}], **_ore(50)})]),
    _reward("accomplishment", {"accomplishment": "holiday_03_06"}, [(1, {"item_definitions": [{"id": 45020}], **_ore(50)})]),
]
with open(os.path.join(_tmp.name, "rewards.json"), "w", encoding="utf-8-sig") as f:
    json.dump({"items": REWARDS}, f)

import arena  # noqa: E402
import broker  # noqa: E402
import db  # noqa: E402
import quests  # noqa: E402
import relay  # noqa: E402
import seasons  # noqa: E402
import server  # noqa: E402

for name in ("online_ids", "_searching", "online_players"):      # the tests don't want to wait until an answer is worked out again
    setattr(server, name, getattr(server, name).__wrapped__)
server.LEADERBOARD_SECONDS = 0
server.Door.MOST = server.RequestHandler.door.rate = server.RequestHandler.door.places = 10**6
server._card_pool = {1: [101], 2: [202], 4: [404], 8: [808, 202572]}
sent = []   # what server.py would hand to broker.py
_real_trigger = server.trigger_broker


def _capture(payload, data):
    sent.append(payload)


server.trigger_broker = _capture


def _serve(handler):
    s = server._ThreadedInternalServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d" % s.server_address[1]


GAME, INTERNAL, PUBLIC, DIRECT = map(_serve, (server.GwentHandler, server.InternalHandler,
                                               server.InviteHandler, server.DirectHandler))


def call(url, body=None, method=None, uid=None):
    req = urllib.request.Request(url, method=method or ("GET" if body is None else "POST"),
                                 data=None if body is None else json.dumps(body).encode())
    if uid:
        part = base64.urlsafe_b64encode(json.dumps({"sub": str(uid)}).encode()).decode().rstrip("=")
        req.add_header("Authorization", f"Bearer x.{part}.x")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            code = r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, raw


def get_as(host, url):
    """GET with another Host header, as if the server had been reached under that name."""
    c = http.client.HTTPConnection(url[7:].split("/")[0], timeout=20)
    c.request("GET", "/" + url[7:].partition("/")[2], headers={"Host": host})
    r = c.getresponse()
    return r.status, json.loads(r.read() or "null")


class Base(unittest.TestCase):
    _next_uid = 1000

    def setUp(self):
        Base._next_uid += 10
        self.uid = Base._next_uid
        for u in (self.uid, self.uid + 1):
            db.save_user({"id": u, "username": f"p{u}"})
        sent.clear()

    def data(self, uid=None):
        return db.load_data(uid or self.uid)

    def amount(self, currency, uid=None):
        return server.get_currency(self.data(uid), currency)["amount"]

    def set(self, **values):
        d = self.data()
        d.update(values)
        db.save_data(d, self.uid)

    def finish(self, game_id, rounds=2, won=True, uid=None, base=INTERNAL):
        return call(base + "/internal/game_finish", {"game_id": game_id, "user_id": str(uid or self.uid),
                                                     "rounds_won": rounds, "won": won})

    def buy(self, product, count=1, price=0):
        return call(f"{GAME}/users/{self.uid}/transactions",
                    {"total_price": price, "products": [{"product_id": product, "count": count}]})


class Shop(Base):
    def test_kegs(self):
        code, r = self.buy(KEG, 3)
        self.assertEqual((code, r["transaction"]["total_price"]), (200, 300))
        self.assertEqual((self.amount(1), self.data()["inventory"]), (700, {"1": 3}))

    def test_powder_gives_powder_and_no_kegs(self):
        self.buy(POWDER, 2)
        self.assertEqual((self.amount(1), self.amount(3)), (800, 3000))
        self.assertEqual(self.data()["inventory"], {})

    def test_not_enough_ore(self):
        code, r = self.buy(KEG, 11)
        self.assertEqual((code, r["error"]), (400, "invalid_currency_amount"))
        self.assertEqual((self.amount(1), self.data()["inventory"]), (1000, {}))

    def test_unknown_product(self):
        self.assertEqual(self.buy(5)[0], 404)
        self.assertEqual(self.amount(1), 1000)


class Matches(Base):
    def test_pays_once(self):
        self.finish(500)
        first = self.data()
        code, r = self.finish(500)
        self.assertEqual((code, r["status"]), (200, "duplicate"))
        self.assertEqual(self.data(), first)
        self.assertEqual(len(sent), 1)
        self.assertEqual((first["experience"], first["crown_pieces_today"], first["wins_today"]), (75, 2, 1))

    def test_xp(self):
        for result, won, crowns, rounds, cards, xp in (
                ("win 2:0", True, 2, 2, 13, 114), ("win 2:1", True, 2, 3, 16, 143), ("loss 1:2", False, 1, 3, 16, 93),
                ("loss 0:2", False, 0, 2, 13, 64), ("draw", False, 2, 3, 16, 123), ("gave up in round 1", False, 0, 0, 2, 6),
                ("opponent gave up in round 1", True, 2, 0, 2, 56)):
            report = {"rounds": rounds, "hand_cards": cards, "cards_played": [1] * (cards + 4)}
            self.assertEqual(server.match_xp(report, won, crowns), xp, result)
        # an older mod: finished rounds from the result, and all cards
        self.assertEqual(server.match_xp({"cards_played": [1] * 10}, False, 1), 45 + 30)
        self.assertEqual(server.match_xp({}, True, 2), 75)

    def test_xp_is_what_both_ways_of_reporting_bring(self):
        report = {"won": False, "rounds_won": 1, "rounds": 3, "hand_cards": 16, "cards_played": [1] * 20}
        call(INTERNAL + "/internal/game_finish", {"game_id": 510, "user_id": str(self.uid), **report})
        call(f"{DIRECT}/users/{self.uid + 1}/ai_matches", {"game_id": 511, "mode": "quick", **report})
        self.assertEqual([self.data(u)["experience"] for u in (self.uid, self.uid + 1)], [93, 93])

    def test_both_players_of_a_match_are_paid(self):
        self.finish(501)
        self.finish(501, rounds=1, won=False, uid=self.uid + 1)
        self.assertEqual(self.data(self.uid + 1)["experience"], 45)
        self.assertEqual(self.data(self.uid + 1)["wins_today"], 0)
        _, r = call(f"{GAME}/users/{self.uid}/opponents")
        self.assertEqual(r["items"][0]["user_id"], self.uid + 1)

    def test_level_up_keg_and_random_legendary(self):
        self.set(experience=399)
        self.finish(502)
        self.assertEqual(self.data()["inventory"], {"1": 1})
        self.assertEqual(sent[0]["level_goods"]["items"][0]["item_def_id"], 1)
        self.set(experience=899)
        self.finish(503)
        card = self.data()["cards"][-1]["card_definition"]
        self.assertEqual((card["rarity"], card["premium"], card["id"] % 100), (8, True, 1))
        self.assertEqual(sent[1]["level_goods"]["cards"][0]["card_definition_id"], card["id"])
        self.assertEqual((sent[1]["level_before"], sent[1]["level_after"]), (2, 3))

    def test_daily_rewards_at_the_crowns_the_client_shows(self):
        ore = [self.amount(1)]
        for i in range(9):
            self.finish(600 + i)
            ore.append(self.amount(1))
        # totals 2, 4 small; 6 tier 1; 8..16 small; 18 tier 2
        self.assertEqual([b - a for a, b in zip(ore, ore[1:])], [15, 15, 100, 15, 15, 15, 15, 15, 75])

    def test_ai_match_pays_like_any_other(self):
        self.finish(900, rounds=1, won=False)
        url = f"{DIRECT}/users/{self.uid + 1}/ai_matches"
        body = {"game_id": 901, "mode": "quick", "won": False, "rounds_won": 1}
        self.assertEqual(call(url, body), (200, {"status": "ok"}))
        self.assertEqual(call(url, body), (200, {"status": "duplicate"}))
        keep = ("experience", "crown_pieces_today", "wins_today", "currencies")
        self.assertEqual(*[{k: self.data(u)[k] for k in keep} for u in (self.uid, self.uid + 1)])
        self.assertEqual((len(sent), sent[1]["game_id"], sent[1]["target_user_id"]), (2, 901, str(self.uid + 1)))
        row = sqlite3.connect(db.DB_PATH).execute(
            "SELECT mode, source, won, rounds_won FROM matches WHERE user_id=?", (self.uid + 1,)).fetchall()
        self.assertEqual(row, [("quick", "client", 0, 1)])
        self.assertEqual(call(f"{GAME}/users/{self.uid + 1}/opponents")[1]["items"], [])

    def test_crowns_stop_at_the_daily_maximum(self):
        self.set(crown_pieces_today=66, crown_pieces_date=time.strftime("%Y-%m-%d", time.gmtime()))
        self.finish(620)
        self.assertEqual(self.data()["crown_pieces_today"], 66)

    def test_mode_comes_from_the_queue(self):
        a = call(GAME + "/tickets", {"type": "ranked"}, uid=self.uid)[1]
        b = call(GAME + "/tickets", {"type": "ranked"}, uid=self.uid + 1)[1]
        self.assertTrue(b["lobby_id"])
        now = int(time.time())
        self.finish(now + 3)
        self.finish(now + 4000)   # a later match that did not come from this pairing
        rows = dict(sqlite3.connect(db.DB_PATH).execute(
            "SELECT game_id, mode FROM matches WHERE user_id=?", (self.uid,)))
        self.assertEqual(rows, {now + 3: "ranked", now + 4000: "unknown"})
        self.assertNotEqual(a["id"], b["id"])

    def test_nothing_is_lost_when_requests_overlap(self):
        def refresh():
            call(f"{GAME}/users/{self.uid}/currencies")
        jobs = [threading.Thread(target=self.finish, args=(700 + i, 0, False)) for i in range(15)]
        jobs += [threading.Thread(target=self.buy, args=(KEG,)) for _ in range(10)]
        jobs += [threading.Thread(target=refresh) for _ in range(15)]
        for j in jobs:
            j.start()
        for j in jobs:
            j.join()
        d = self.data()
        # 15 lost matches x 25 XP for two finished rounds (below level 2), 10 kegs
        self.assertEqual((d["experience"], d["inventory"], self.amount(1)), (375, {"1": 10}, 0))


class Queues(Base):
    def setUp(self):
        super().setUp()
        server._mm_tickets.clear()
        server._last_seen.clear()

    def search(self, uid, type_="quick", version="0.9.24"):
        return call(GAME + "/tickets", {"type": type_, "game_version": version}, uid=uid)[1]

    def test_only_equal_queues_and_versions_meet(self):
        self.search(self.uid)
        self.assertIsNone(self.search(self.uid + 1, "ranked")["lobby_id"])
        self.assertIsNone(self.search(self.uid + 1, version="0.9.24-mod")["lobby_id"])
        self.assertIsNotNone(self.search(self.uid + 1)["lobby_id"])

    def ranked(self, uid, rank, points=None, waited=0):
        """A player with this rank who has been searching for `waited` seconds."""
        row = {"rank": rank, "points": seasons.RANK_POINTS[rank - 1] if points is None else points}
        with unittest.mock.patch.object(server, "ranked_row", lambda _: row), \
                unittest.mock.patch.object(server, "find_opponent", lambda _: None):
            t = self.search(uid, "ranked")["id"]
        server._mm_tickets[t]["created"] -= waited
        return t

    def poll(self, ticket):
        return call(f"{GAME}/tickets/{ticket}")[1]

    def test_ranked_looks_for_the_same_rank_first(self):
        near, same = self.ranked(1, 9), self.ranked(2, 10)
        me = self.poll(self.ranked(3, 10))
        self.assertEqual(me["lobby_id"], self.poll(same)["lobby_id"])
        self.assertIsNotNone(me["lobby_id"])
        self.assertIsNone(self.poll(near)["lobby_id"])
        self.assertTrue(self.poll(same)["access_key"].startswith("host") and me["access_key"].startswith("client"))

    def test_ranked_range_grows_with_waiting(self):
        for waited, apart, found in ((0, 1, False), (4, 1, False), (6, 3, True), (6, 4, False), (11, 7, True),
                                     (11, 8, False), (16, 20, True)):
            server._mm_tickets.clear()
            self.ranked(1, 1, waited=waited)
            self.assertEqual(self.poll(self.ranked(2, 1 + apart))["lobby_id"] is not None, found, (waited, apart))

    def test_ranked_takes_the_closest(self):
        far, close, closest = self.ranked(1, 20), self.ranked(2, 13), self.ranked(3, 12, points=2010)
        self.ranked(4, 12, points=2090)
        me = self.poll(self.ranked(5, 12, points=2000, waited=16))
        self.assertEqual(me["lobby_id"], self.poll(closest)["lobby_id"])
        self.assertIsNone(server._mm_tickets[far]["lobby_id"])
        self.assertIsNone(server._mm_tickets[close]["lobby_id"])

    def both_modes(self, waited=(16, 16)):
        """A casual and a ranked player who have searched for so many seconds."""
        casual, ranked = self.search(self.uid)["id"], self.search(self.uid + 1, "ranked")["id"]
        for ticket, seconds in zip((casual, ranked), waited):
            server._mm_tickets[ticket]["created"] -= seconds
        return casual, ranked

    def test_casual_and_ranked_players_meet_when_nobody_else_is_there(self):
        for waited, found in (((14, 60), False), ((60, 14), False), ((16, 16), True)):
            server._mm_tickets.clear()
            casual, ranked = self.both_modes(waited)
            self.assertEqual(self.poll(casual)["lobby_id"] is not None, found, waited)
        self.assertEqual(self.poll(casual)["lobby_id"], self.poll(ranked)["lobby_id"])
        # each of them plays in the mode they chose; without points this season an opponent counts as equal
        self.assertEqual([(server._pairings[u]["type"], server._pairings[u]["points"]) for u in (self.uid, self.uid + 1)],
                         [("quick", None), ("ranked", None)])

    def test_the_own_mode_comes_first(self):
        casual, ranked = self.both_modes()
        other = self.search(self.uid + 2)["id"]
        self.assertEqual(self.poll(casual)["lobby_id"], self.poll(other)["lobby_id"])
        self.assertIsNone(self.poll(ranked)["lobby_id"])

    def test_own_mode_only(self):
        ask = lambda uid, more="": call(f"{PUBLIC}/internal/game_invitations/pending/{uid}{more}")[0]
        for uid in (self.uid, self.uid + 1):
            self.assertEqual(ask(uid, "?own_mode_only=1"), 200)
            casual, ranked = self.both_modes()
            self.assertIsNone(self.poll(casual)["lobby_id"])
            ask(uid)        # changed their mind
            self.assertIsNotNone(self.poll(casual)["lobby_id"])
            server._mm_tickets.clear()

    def test_the_arena_stays_apart(self):
        for ticket in (self.search(self.uid, "arena"), self.search(self.uid + 1)):
            server._mm_tickets[ticket["id"]]["created"] -= 99
        self.assertIsNone(self.poll(ticket["id"])["lobby_id"])

    def test_who_is_searching(self):
        poll = lambda uid: json.loads(call(f"{PUBLIC}/internal/game_invitations/pending/{uid}")[1].get("searching", "[]"))
        self.assertEqual(poll(self.uid), [])
        self.search(self.uid)
        self.assertEqual(poll(self.uid), [])        # not about yourself
        self.assertEqual(poll(self.uid + 1), [{"name": f"p{self.uid}", "type": "quick"}])
        self.assertEqual(call(DIRECT + "/online")[1]["searching"], [{"name": f"p{self.uid}", "type": "quick"}])
        self.set(hide_online=True)
        server._public_info.clear()
        self.assertEqual(poll(self.uid + 1), [{"name": "", "type": "quick"}])

    def test_nobody_meets_themselves(self):
        self.search(self.uid)
        self.assertIsNone(self.search(self.uid)["lobby_id"])

    def test_nobody_meets_a_client_that_has_gone(self):
        gone = self.search(self.uid)
        server._mm_tickets[gone["id"]]["last_poll"] -= 60
        here = self.search(self.uid + 1)
        self.assertIsNone(here["lobby_id"])
        call(f"{GAME}/tickets/{here['id']}")
        self.assertIsNotNone(self.search(self.uid)["lobby_id"])

    def test_online_list(self):
        online = lambda: {p["name"]: p["status"] for p in call(DIRECT + "/online")[1]["players"]}
        a, b = f"p{self.uid}", f"p{self.uid + 1}"
        self.assertEqual(online(), {})
        for u in (self.uid, self.uid + 1):
            call(f"{PUBLIC}/internal/game_invitations/pending/{u}")   # what the mod polls
        call(f"{DIRECT}/users/{self.uid}/status", {"data": {"metadata": '{"status":"Menus"}'}})
        self.search(self.uid + 1, "ranked")
        self.assertEqual(online(), {a: "menus", b: "searching:ranked"})
        call(f"{DIRECT}/users/{self.uid}/status", {"data": {"metadata": '{"status":"Game"}'}})
        self.assertEqual(online()[a], "playing")
        hide = lambda uid, v: call(DIRECT + "/online/visibility", {"username": a, "id": uid, "visible": v})[0]
        self.assertEqual((hide(self.uid + 1, False), hide(self.uid, False)), (404, 200))
        self.assertEqual(list(online()), [b])
        hide(self.uid, True)
        server._last_seen[self.uid + 1] -= 60
        self.assertEqual(list(online()), [a])
        # hidden players count, but are not listed, and the poll says who is hidden
        poll = lambda uid: {k: v for k, v in call(f"{PUBLIC}/internal/game_invitations/pending/{uid}")[1].items() if k in ("online", "visible")}
        poll(self.uid + 1)
        hide(self.uid, False)
        self.assertEqual((poll(self.uid), poll(self.uid + 1)), ({"online": "1", "visible": "false"}, {"online": "1", "visible": "true"}))
        self.assertEqual(call(DIRECT + "/online/visibility", {"username": a, "id": self.uid})[1], {"visible": False})

    def test_player_search(self):
        me, friend, other = 1700000000000000 + self.uid, 1700000000100000 + self.uid, 1700000000200000 + self.uid
        for uid, name in ((me, "Seeker"), (friend, "Old Friend"), (other, "Someone")):
            db.save_user({"id": uid, "username": name})
        server._friends[me] = {friend: 2}
        find = lambda name: call(f"{DIRECT}/users?_gog_request_id=1&allows_be_searched=use_privacy_settings&username={name}", uid=me)[1]
        self.assertEqual(find("old+friend")["id"], str(friend))
        found = find("SOMEONE")
        self.assertEqual((found["username"], server._temporary_ids[int(found["id"])]), ("Someone", other))
        self.assertEqual([find(name)["total_count"] for name in ("Seeker", "Nobody")], [0, 0])

    def test_avatars_of_many_players(self):
        number = server.temporary_id(self.uid + 1)
        data = server.load_data(self.uid)
        data["equipped_vanity"] = [{"id": 45020, "category": "Avatar"}]
        server.save_data(data, self.uid)
        items = call(f"{DIRECT}/host/seawolf-inventory.gog.com/users/public?user_ids={self.uid},{number}&_version=14")[1]["items"]
        self.assertEqual([(i["user_id"], sorted(e["id"] for e in i["equipped"])) for i in items],
                         [(self.uid, [29999, 39999, 45020]), (number, [29999, 39999, 40008])])
        self.assertEqual({e["item_definition"]["item_template"]["category"] for e in items[0]["equipped"]}, {"Avatar", "Border", "Title"})

    def test_chat(self):
        a, b = self.uid, self.uid + 1
        poll = lambda uid: json.loads(call(f"{PUBLIC}/internal/game_invitations/pending/{uid}")[1].get("chat", "[]"))
        say = lambda text, id=a, to=b: call(DIRECT + "/chat", {"username": f"p{a}", "id": id, "to": str(to), "text": text})[1]["delivered"]
        server._friends[a], server._friends[b] = {b: 2}, {a: 2}
        self.assertFalse(say("too early"))
        self.assertEqual(poll(b), [])
        self.assertEqual([say("hi"), say("wie geht's? \U0001f600"), say("not me", id=b), say("no friend", to=a)], [True, True, False, False])
        self.assertEqual(poll(b), [{"from": str(a), "text": "hi"}, {"from": str(a), "text": "wie geht's? \U0001f600"}])
        self.assertEqual((poll(b), server._chat), ([], {}))      # passed on and forgotten
        server._friends[a] = {}
        self.assertFalse(say("not a friend any more"))

    def test_temporary_ids(self):
        """The online list lets you visit, befriend and challenge others, but not sign in as them."""
        other = 1700000000000000 + self.uid
        db.save_user({"id": other, "username": "Stranger"})
        server.save_data(server.load_data(self.uid), other)
        call(f"{PUBLIC}/internal/game_invitations/pending/{other}")
        data = server.load_data(other)
        data.update(equipped_vanity=[{"id": 45020, "category": "Avatar"}], decks=[{"id": 1}])
        server.save_data(data, other)
        text = json.dumps(call(DIRECT + "/online")[1])
        self.assertNotIn(str(other), text)
        shown, = json.loads(text)["players"]
        self.assertEqual((shown["name"], shown["avatar"], shown["border"]), ("Stranger", 45020, 39999))
        number = shown["id"]
        self.assertEqual(call(DIRECT + "/online")[1]["players"][0]["id"], number)
        pages = [f"/host/seawolf-profile.gog.com/users/{number}/public", f"/host/seawolf-inventory.gog.com/users/{number}/public",
                 f"/host/seawolf-rankings.gog.com/users/{number}/public", f"/host/seawolf-deck.gog.com/users/{number}/cards/public?_gog_request_id=1",
                 f"/users?_gog_request_id=1&ids={number}"]
        for page in pages:
            status, answer = call(DIRECT + page)
            self.assertEqual(status, 200, page)
            self.assertNotIn(str(other), json.dumps(answer), page)
        self.assertEqual((answer["id"], answer["username"]), (number, "Stranger"))
        status, answer = call(f"{DIRECT}/users/{self.uid}/friends/{number}?_gog_request_id=1", {"status": 1}, "PUT")
        self.assertEqual((status, answer["user_id_2"] in (number, int(number))), (200, True))
        self.assertEqual(server._friends[other][self.uid], 3)
        call(f"{PUBLIC}/internal/game_invitations/{number}", {"sender_id": self.uid, "connection_string": "c"})
        self.assertEqual(call(f"{PUBLIC}/internal/game_invitations/pending/{other}")[1]["inv_id"], "c")
        self.assertEqual(call(f"{DIRECT}/token?grant_type=password&password={number}&username=Stranger")[0], 401)
        self.assertEqual([len(call(f"{DIRECT}/users/{uid}/decks")[1]["items"]) for uid in (other, number)], [1, 0])


class Ranked(Base):
    def setUp(self):
        super().setUp()
        con = sqlite3.connect(db.DB_PATH)
        con.execute("DELETE FROM rankings")
        con.commit()
        con.close()
        server._game_finish_pairs.clear()   # these tests use the current second as game_id
        server._rank_ready.clear()
        server._last_seen.clear()
        self.now = 202612
        patch = unittest.mock.patch.object(server, "current_season", lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)

    def join(self, uid=None):
        return call(f"{DIRECT}/seasons/{self.now}/leaderboards/all_platforms/users", {}, uid=uid or self.uid)

    def play(self, game_id, rounds=2, won=True, uid=None):
        uid = uid or self.uid
        return call(f"{DIRECT}/users/{uid}/ai_matches",
                    {"game_id": game_id, "mode": "ranked", "won": won, "rounds_won": rounds})

    def row(self, uid=None):
        return db.get_rankings(uid or self.uid)[0]

    def points(self, value, uid=None, rank=None):
        db.save_ranking({**self.row(uid), "points": value, "rank": rank or seasons.rank_for(value)})
        db.save_data(self.data(uid), uid or self.uid)   # commits

    def pair(self):
        """The two players find each other, however far apart they are."""
        server._mm_tickets.clear()
        first = call(GAME + "/tickets", {"type": "ranked"}, uid=self.uid)[1]
        server._mm_tickets[first["id"]]["created"] -= 60
        self.assertIsNotNone(call(GAME + "/tickets", {"type": "ranked"}, uid=self.uid + 1)[1]["lobby_id"])

    def test_calendar(self):
        at = lambda *a: seasons.season_at(datetime(*a, tzinfo=timezone.utc))
        self.assertEqual([at(2026, 12, 23), at(2027, 1, 1, 8, 59), at(2027, 1, 1, 9), at(2027, 1, 31)],
                         [202612, 202612, 202701, 202701])
        self.assertEqual([seasons.shift(202612, n) for n in (-12, -1, 1, 13)], [202512, 202611, 202701, 202801])
        d = seasons.describe(202612)
        self.assertEqual((d["name"], d["date_starts"], d["date_ends"]),
                         ("Season of the Wild Hunt", "2026-12-01T09:00:00+00:00", "2027-01-01T09:00:00+00:00"))
        self.assertEqual((len(d["ranks"]), d["ranks"][1], d["ranks"][20]["score_from"]),
                         (21, {"id": 2, "name": "2", "score_from": 300, "score_to": 399}, 4200))
        self.assertEqual([seasons.rank_for(p) for p in (0, 299, 300, 4199, 4200, 9999)], [1, 1, 2, 20, 21, 21])

    def test_rewards_of_a_season(self):
        items = call(DIRECT + "/rewards")[1]["items"]
        mine = [r for r in items if r["event_params"] and dict(r["event_params"] or {}).get("season_id") == "202612"]
        self.assertEqual(len(mine), 20 + 20 + 3)
        ids = lambda r: [d["id"] for d in r["rewards"]["options"][0]["rewards"]["item_definitions"]]
        end = {r["event_params"]["rank_id"]: ids(r) for r in mine if r["event_type"] == "season_end"}
        self.assertEqual((end["9"], end["10"], end["15"], end["20"]),
                         ([1, 30150], [1, 30130, 20130], [1, 30131, 20131, 40131], [1, 30132, 20132]))
        top = {(r["event_params"]["position_from"], r["event_params"]["position_to"]): ids(r)
               for r in mine if r["event_type"] == "season_end_elite_vanity"}
        self.assertEqual(top, {(4, 10): [30133, 20133], (2, 3): [30134, 20134], (1, 1): [30135, 20135]})
        self.assertFalse([r for r in items if dict(r["event_params"] or {}).get("season_id") in ("5", "6")])
        known = {v["id"] for v in server.VANITY_ITEMS}
        self.assertEqual(seasons.ranked_items() - known, set())

    def test_join_play_and_leaderboard(self):
        self.assertEqual(call(f"{DIRECT}/users/{self.uid}/seasons?season_ids=202612")[1]["items"], [])
        code, r = self.join()
        self.assertEqual((code, r["score"], r["rank_id"], r["leaderboard"]), (201, 0, 1, "all_platforms"))
        self.assertEqual((sent[0]["type"], sent[0]["goods"]), ("season_join", server.NO_GOODS))
        self.points(290)
        self.play(1)                         # 340: rank 2
        self.assertEqual(sent[1]["season"], {"season_id": 202612, "score_from": 290, "score_to": 340,
                                             "rank_from": 1, "rank_to": 2})
        self.assertEqual(sent[1]["rank_goods"]["currencies"], [{"id": 1, "amount": 7}])
        self.play(1)                         # reported twice
        for i in (2, 3, 4):
            self.play(i, rounds=1, won=False)
        self.play(5, rounds=2, won=False)    # a draw
        row = self.row()
        self.assertEqual((row["points"], row["rank"], row["wins"], row["losses"], row["draws"]), (190, 2, 1, 3, 1))
        self.join(self.uid + 1)              # joined, but has not played
        self.play(6, uid=self.uid + 1)
        self.points(5000, self.uid + 1)
        board = call(f"{DIRECT}/seasons/202612/leaderboards/all_platforms/users?limit=1&page=2")[1]
        self.assertEqual((board["total_count"], board["items"][0]["username"], board["items"][0]["position"]),
                         (2, f"p{self.uid}", "2"))
        self.assertEqual(call(f"{DIRECT}/seasons/202612/users/{self.uid + 1}")[1]["position"], "1")
        self.assertEqual(call(f"{DIRECT}/seasons/202612/users/1")[0], 404)
        public = call(f"{DIRECT}/host/seawolf-rankings.gog.com/users/{self.uid}/public")[1]
        self.assertEqual(public["current_season"], {"rank_id": 2, "season_id": 202612})

    def test_regions(self):
        self.assertEqual([server.continent_of(c) for c in ("de", "US", "JP", "AU", "BR", "ZA", "", "??")],
                         ["EU", "NA", "AS", "OC", "SA", "AF", "Unknown", "Unknown"])
        every = [c for countries in server.CONTINENTS.values() for c in countries]
        self.assertEqual(len(every), len(set(every)))
        for u, country, points in ((self.uid, "DE", 1000), (self.uid + 1, "US", 2000), (self.uid + 2, "FR", 3000)):
            db.save_user({"id": u, "username": f"p{u}"})
            call(f"{DIRECT}/users/{u}/region", {"country": country})
            self.assertNotIn(country, json.dumps(self.data(u)))
            self.join(u)
            self.play(u, uid=u)
            self.points(points, u)
        board = lambda query: [(r["position"], r["username"], r["continent"]) for r in call(
            f"{DIRECT}/seasons/202612/leaderboards/all_platforms/users?{query}page=1&limit=7")[1]["items"]]
        a, b, c = (f"p{self.uid + i}" for i in range(3))
        self.assertEqual(board(""), [("1", c, "EU"), ("2", b, "NA"), ("3", a, "EU")])
        self.assertEqual(board("continent=EU&"), [("1", c, "EU"), ("2", a, "EU")])
        self.assertEqual(board("continent=OC&"), [])
        mine = call(f"{DIRECT}/seasons/202612/users/{self.uid}")[1]
        self.assertEqual((mine["position"], mine["continental_position"], mine["username"]), ("3", "2", a))

    def test_profile_counts_wins_by_faction(self):
        self.set(decks=[{"id": 1, "faction": "NorthernRealms", "is_current": True}])
        self.join()
        self.play(1)
        self.play(2, won=False)
        self.finish(3)                  # friend match
        self.set(decks=[{"id": 1, "faction": "Skellige", "is_current": True}])
        self.play(4)
        public = call(f"{DIRECT}/host/seawolf-profile.gog.com/users/{self.uid}/public")[1]
        self.assertEqual({k: v for k, v in public["stats"]["wins"].items() if v}, {"NorthernKingdom": 1, "Skellige": 1})
        self.assertEqual(len(public["stats"]["wins"]), 5)

    def test_points_never_below_zero_and_casual_does_not_count(self):
        self.join()
        self.play(10, rounds=0, won=False)
        self.finish(11)
        self.assertEqual((self.row()["points"], self.row()["wins"], self.row()["losses"]), (0, 0, 1))

    def test_good_game(self):
        self.pair()
        game = int(time.time())
        gg = lambda uid, game: call(f"{DIRECT}/host/seawolf-games-log.gog.com/games/{game}/gg", {"username": f"p{uid}"}, uid=uid)[0]
        self.assertEqual(gg(self.uid, 5), 200)          # an AI opponent: nobody to pay
        for uid in (self.uid, self.uid + 1):
            self.finish(game, won=uid == self.uid, uid=uid)
        ore = [self.amount(1, uid) for uid in (self.uid, self.uid + 1)]
        sent.clear()
        self.assertEqual([gg(self.uid, game), gg(self.uid, game)], [200, 200])     # only pays once
        self.assertEqual([self.amount(1, uid) for uid in (self.uid, self.uid + 1)], [ore[0], ore[1] + 5])
        message, = sent
        self.assertEqual((message["type"], message["target_user_id"], message["payload"]["sender"]["username"], message["context"]["game_id"]),
                         ("good_game", str(self.uid + 1), f"p{self.uid}", game))
        self.assertEqual((self.data(self.uid)["ggs_sent"], self.data(self.uid + 1)["ggs_received"]), (3, 1))
        gg(self.uid + 1, game)
        self.assertEqual(self.amount(1), ore[0] + 5)

    def test_points_depend_on_the_opponent(self):
        change = seasons.points_change
        self.assertEqual([change("win", 1000), change("loss", 1000), change("draw", 1000, 0)], [50, -50, 0])
        self.assertEqual([change("win", 1000, o) for o in (0, 500, 1000, 1500, 2000, 9000)], [30, 40, 50, 60, 70, 70])
        self.assertEqual([change("loss", 1000, o) for o in (0, 500, 1000, 1500, 9000)], [-70, -60, -50, -40, -30])

    def test_ranked_match_between_two_people(self):
        for u, points in ((self.uid, 1000), (self.uid + 1, 1500)):
            self.join(u)
            self.points(points, u)
        self.pair()
        game = int(time.time())
        self.finish(game)
        self.finish(game, rounds=0, won=False, uid=self.uid + 1)
        self.assertEqual((self.row()["points"], self.row(self.uid + 1)["points"]), (1060, 1440))

    def test_what_the_relay_passes_on(self):
        player = unittest.mock.AsyncMock()
        def finish(run):
            tracker = {"lock": asyncio.Lock(), "players": (player, player), "service_id_1": 7, "service_id_2": 8, "game_id": 9}
            with unittest.mock.patch.object(relay, "trigger_broker_profile_progress") as told, \
                    unittest.mock.patch.object(relay.asyncio, "sleep", unittest.mock.AsyncMock()):
                asyncio.run(run(tracker))
            return [c.args for c in told.call_args_list]
        self.assertEqual(relay._reports({"p1": 2, "c1": [5], "c2": [6, 7], "h1": 1, "h2": 2, "rounds": 3}),
                         [{"cards_played": [5], "hand_cards": 1, "rounds": 3}, {"cards_played": [6, 7], "hand_cards": 2, "rounds": 3}])
        self.assertEqual(relay._reports({"p1": 2, "c1": [5], "c2": []}), [{"cards_played": [5]}, {"cards_played": []}])
        # without a report nobody is said to have won
        self.assertEqual(finish(lambda t: relay._finish_without_report(t)),
                         [(2, 9, "7", False, {}), (2, 9, "8", False, {})])
        # unless the other one has left
        self.assertEqual(finish(lambda t: relay._finish_without_report({**t, "winner": 2})),
                         [(0, 9, "7", False, {}), (2, 9, "8", True, {})])
        self.assertEqual(finish(lambda t: relay._finish_without_report({**t, "game_finish_triggered": True})), [])

    def test_draw_between_two_people(self):
        self.assertEqual([relay.match_winners(w) for w in (1, 2, 3)], [(True, False), (False, True), (False, False)])
        for u, points in ((self.uid, 1000), (self.uid + 1, 1500)):
            self.join(u)
            self.points(points, u)
        self.pair()
        game = int(time.time())     # once: both report the same match
        for u in (self.uid, self.uid + 1):
            self.finish(game, rounds=2, won=False, uid=u)
            row = self.row(u)
            self.assertEqual((row["points"], row["wins"], row["draws"], self.data(u)["wins_today"]),
                             (1000 if u == self.uid else 1500, 0, 1, 0))
        self.assertEqual(call(f"{GAME}/users/{self.uid}/opponents")[1]["items"][0]["player_result"], "draw")

    def test_ai_matches_can_be_switched_off(self):
        def settings(text):
            with open(os.path.join(_tmp.name, "settings.json"), "w") as f:
                f.write(text)
        self.addCleanup(lambda: os.remove(os.path.join(_tmp.name, "settings.json")))
        self.join()
        self.assertEqual(call(DIRECT + "/settings")[1], {"ranked_ai": True, "holiday": server.holiday_season()})
        self.play(40)
        settings('{"ranked_ai": false}')
        self.assertIs(call(DIRECT + "/settings")[1]["ranked_ai"], False)
        xp = self.data()["experience"]
        self.play(41)
        self.assertEqual((self.row()["points"], self.row()["wins"], self.data()["experience"] - xp), (50, 1, 75))
        self.assertEqual((sent[-1]["season"]["score_from"], sent[-1]["season"]["score_to"]), (50, 50))
        self.pair()                                                     # people still count
        self.finish(int(time.time()))
        self.assertEqual(self.row()["points"], 99)             # the other one has 0
        settings("{oops")
        self.play(42)
        self.assertEqual(self.row()["points"], 149)

    def test_season_end_pays_once_and_the_next_starts_with_half(self):
        self.set(ranked_items=[])
        for u, points in ((self.uid, 1550), (self.uid + 1, 90)):
            self.join(u)
            self.play(20, uid=u)
            self.points(points, u)
        self.points(1200, rank=10)           # lost points again, but was rank 10
        ore, kegs = self.amount(1), self.data()["inventory"].get("1", 0)
        server.settle_seasons()
        self.assertEqual(self.amount(1), ore)           # still running
        self.now = 202701
        for _ in range(2):
            server.settle_seasons()
        self.assertEqual((self.amount(1) - ore, self.data()["inventory"]["1"] - kegs), (90, 9))
        self.assertEqual(sorted(i for i in self.data()["ranked_items"] if i not in (20150, 30150)),
                         [20130, 20133, 20134, 20135, 30130, 30133, 30134, 30135])
        self.assertNotIn(30131, {i["id"] for i in call(f"{GAME}/users/{self.uid}/items")[1]["items"]})

        sent.clear()
        server.announce_season_ends()
        self.assertEqual(sent, [])                      # nobody is in the game
        call(f"{DIRECT}/users/{self.uid}/seasons?season_ids=202701")
        server._last_seen[self.uid] = time.time()
        for _ in range(2):
            server.announce_season_ends()
        self.assertEqual([(s["type"], s["season_id"], s["user"]["rank_id"], s["user"]["position"]) for s in sent],
                         [("season_end", 202612, 10, "1")])
        self.assertEqual(sent[0]["goods"]["currencies"], [{"id": 1, "amount": 90}])

        ore = self.amount(1)
        self.assertEqual((self.join()[1]["score"], self.row()["rank"]), (600, 5))
        self.assertEqual(self.amount(1) - ore, 4 * 7)   # paid for ranks 2 to 5
        self.assertEqual(self.join()[1]["score"], 600)
        self.assertEqual(self.amount(1) - ore, 4 * 7)

    def test_what_the_client_is_told(self):
        got = []
        with unittest.mock.patch.object(broker, "push_notification", lambda n, target_user_id=None: got.append(n)), \
                unittest.mock.patch.object(broker.time, "sleep"):
            self.join()
            self.points(290)
            self.play(30)
            broker.send_match_notifications(json.loads(json.dumps(sent[1])), "1")
            tags = [(n["type"], n["context"].get("tag")) for n in got]
            self.assertIn(("reward_promise", "season_progress_reward"), tags)
            self.assertIn(("currencies_added", "season_progress_reward"), tags)
            self.assertEqual([n["payload"]["rank_change"] for n in got if n["type"] == "season_progress"],
                             [{"from": 1, "to": 2}])
            got.clear()
            self.finish(31)
            broker.send_match_notifications(json.loads(json.dumps(sent[2])), "1")
            self.assertNotIn("season_progress", [n["type"] for n in got])
            got.clear()
            broker.send_season_notifications({"type": "season_end", "season_id": 202612, "user": {"rank_id": 2},
                                              "goods": {**server.NO_GOODS, "currencies": [{"id": 1, "amount": 5}]},
                                              "currency_totals": {"1": 50}}, "1")
        self.assertEqual([(n["type"], n["context"].get("tag"), n["context"]["season_id"]) for n in got],
                         [("reward_promise", "season_ended_reward", 202612), ("season_ended", None, 202612),
                          ("currencies_added", "season_ended_reward", 202612)])


class Quests(Base):
    def setUp(self):
        super().setUp()
        self.day = "2026-12-23"
        patch = unittest.mock.patch.object(server, "today", lambda: self.day)
        patch.start()
        self.addCleanup(patch.stop)
        server._rank_ready.clear()
        server._last_seen.clear()
        server._quests_checked.clear()

    def fetch(self):
        return call(f"{DIRECT}/users/{self.uid}/quests?state=active")[1]["items"]

    def give(self, *numbers, faction="Skellige"):
        self.set(quests={"active": [{"id": 100 + n, "quest": n, "value": 0, "date": "2026-12-23T00:00:00+00:00"}
                                    for n in numbers], "granted": self.day, "swapped": ""},
                 decks=[{"id": 1, "faction": "Monster"}, {"id": 2, "faction": faction, "is_current": True}])

    def values(self):
        return {q["quest"]: q["value"] for q in self.data()["quests"]["active"]}

    def play(self, game_id, won=True, mode="quick", cards=0):
        call(f"{DIRECT}/users/{self.uid}/ai_matches",
             {"game_id": game_id, "mode": mode, "won": won, "rounds_won": 2 if won else 0, "cards_played": [1] * cards})

    def test_definitions(self):
        items = call(DIRECT + "/quest_definitions")[1]["items"]
        self.assertEqual([d["id"] for d in items], list(range(1, 24)))
        for d in items:     # what the client can describe (DailyQuestObjective.ApplyFilters)
            f = d["objective_definitions"][0]["filters"]
            self.assertTrue(all(len(v) == 1 for k, v in f.items() if k != "quest_id"))
            self.assertIn(f.get("game_types", ["ranked"]), [["ranked"], ["arena"]])
            self.assertEqual(f.get("quest_id", 1000000), 1000000)

    def test_one_a_day_up_to_three_of_different_kinds(self):
        for day, count in (("23", 1), ("23", 1), ("24", 2), ("25", 3), ("26", 3)):
            self.day = "2026-12-" + day
            self.assertEqual(len(self.fetch()), count)
        kinds = {quests.group(q["quest_definition"]["id"]) for q in self.fetch()}
        self.assertEqual((len(kinds), len({q["id"] for q in self.fetch()})), (3, 3))
        for _ in range(200):
            self.assertNotIn(quests.pick([1, 5, 12], without=9), (1, 2, 5, 6, 11, 12, 9, 10))

    def test_what_counts(self):
        self.give(1, 7, 19)                                 # play 5; win 3 ranked; win 1 as Skellige
        self.play(1, won=False)
        self.assertEqual(self.values(), {1: 1, 7: 0, 19: 0})
        self.play(2, mode="ranked")
        self.assertEqual(self.values(), {1: 2, 7: 1})       # 19 is completed
        self.play(2, mode="ranked")                         # reported twice
        self.finish(3)                                      # friend match
        self.assertEqual(self.values(), {1: 2, 7: 1})
        self.give(12, 9, faction="Skellige")
        self.play(4, cards=25)
        self.assertEqual(self.values(), {12: 0, 9: 25})     # other faction
        self.give(15, faction="NorthernRealms")
        self.play(5)
        self.assertEqual(self.values(), {})
        self.give(3, 11, 2, 6, 10, 22, faction="Monster")   # ranked; as Monsters; play 10; win 5; cards; win 3 in the Arena
        self.play(6, mode="arena", cards=9)
        self.assertEqual(self.values(), {3: 0, 11: 0, 2: 1, 6: 1, 10: 9, 22: 1})

    def test_pays_once(self):
        self.give(9)
        for i in range(3):
            self.play(10 + i, won=False, cards=15)
        self.assertEqual((self.amount(1), self.values()), (1000 + 40, {}))
        self.assertEqual([[q["quest"]["user_quest_objectives"][0]["current_value"] for q in s["quests"]] for s in sent],
                         [[15], [30], [40]])
        self.assertEqual(sent[2]["quests"][0]["goods"]["currencies"], [{"id": 1, "amount": 40}])
        self.play(13, won=False, cards=15)
        self.assertEqual((sent[3]["quests"], self.amount(1)), ([], 1040))

    def test_swap_once_a_day(self):
        self.give(1, 5)
        swap = lambda n: call(f"{DIRECT}/users/{self.uid}/quests/{n}/abandonment", {})[0]
        self.assertEqual((swap(999), swap(101)), (403, 200))
        now = [q["id"] for q in self.fetch()]
        self.assertEqual((len(now), 101 in now, 105 in now), (2, False, True))
        self.assertEqual(sent[-1]["quests"][0]["quest"]["id"], now[1])
        self.assertEqual(swap(105), 403)
        self.day = "2026-12-24"
        self.assertEqual(swap(105), 200)

    def test_new_day_while_playing(self):
        self.fetch()
        server._rank_ready.add(self.uid)
        server._last_seen[self.uid] = time.time()
        server.grant_quests_to_online_players()
        self.assertEqual(sent, [])
        self.day = "2026-12-24"
        for _ in range(2):
            server.grant_quests_to_online_players()
        self.assertEqual((len(sent), len(self.data()["quests"]["active"])), (1, 2))

    def test_what_the_client_is_told(self):
        self.give(1, 19)
        self.play(20)
        got = []
        with unittest.mock.patch.object(broker, "push_notification", lambda n, target_user_id=None: got.append(n)), \
                unittest.mock.patch.object(broker.time, "sleep"):
            broker.send_match_notifications(json.loads(json.dumps(sent[0])), "1")
        mine = [(n["type"], n["context"].get("tag")) for n in got if "user_quest_id" in n["context"]]
        self.assertEqual(mine, [("quest_updated", None), ("quest_completed", "quest_completed"),
                                ("reward_promise", "quest_completed"), ("currencies_added", "quest_completed")])
        self.assertEqual([n["payload"]["user_quest"]["state"] for n in got if "user_quest" in n["payload"]],
                         ["active", "complete"])


class Arena(Base):
    TICKET = 1000000

    def setUp(self):
        super().setUp()
        server._pairings.clear()
        server._mm_tickets.clear()
        cards = {tier: range(1000 * tier, 1000 * tier + 12) for tier in (1, 2, 4, 8)}
        tiers = {card: tier for tier, ids in cards.items() for card in ids}
        for name, value in (("_tier_map", {**tiers, **{spy: 4 for spy in arena.SPIES}}),
                            ("_faction_map", {card: 8 for card in tiers})):
            patch = unittest.mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def use(self):
        """Buy a ticket and use it, as the client does."""
        self.buy(self.TICKET)
        return self.start()

    def start(self):
        return call(f"{DIRECT}/users/{self.uid}/items/638700000000000000/consumption", {"quest_definition_id": 1000000})

    def decks(self, path="", body=None):
        return call(f"{DIRECT}/users/{self.uid}/quest_decks{path}", body)

    def draft(self):
        """Take the first card each time. Returns everything that was on offer."""
        deck, offers = self.decks("", {"type": "arena"})[1]["id"], []
        status = self.decks(f"/{deck}/building")[1]
        while status["actions"]:
            step = status["actions"][0]
            offers.append([c["id"] for c in step["current_step"]["choice"]])
            status = self.decks(f"/{deck}/building/actions/select_card_definition",
                                {"step_id": step["current_step_id"],
                                 "step_params": {"card_definition_ids": offers[-1][:1]}})[1]
        return offers

    def play(self, game_id, won=True, rounds=None, cards=()):
        call(f"{DIRECT}/users/{self.uid}/ai_matches",
             {"game_id": game_id, "mode": "arena", "won": won, "rounds_won": 2 * won if rounds is None else rounds,
              "cards_played": list(cards), "opponent": f"AI {game_id}"})

    def run_(self):
        r = self.data()["arena"]
        return r["wins"], r["losses"], r["state"]

    def beaten(self, page=1):
        url = f"{DIRECT}/users/{self.uid}/opponents?game_type=arena&unique=0&result=1&page={page}&limit=20"
        return [o["username"] for o in call(url)[1]["items"]]

    def test_ticket(self):
        products = call(DIRECT + "/platforms/GOG/products")[1]
        self.assertEqual([(p["category"]["id"], p["prices"][0]["price"]) for p in products["items"]],
                         [("CardPacks", 100), ("Gems", 100), ("ArenaTickets", 150)])
        self.assertEqual(self.start()[0], 404)
        self.buy(self.TICKET)
        self.assertEqual(self.amount(1), 850)
        owned = [i["item_definition"] for i in call(f"{DIRECT}/users/{self.uid}/items")[1]["items"] if i["id"] < 20000]
        self.assertEqual([d["item_template"]["category"] for d in owned], ["ArenaTicket"])
        self.assertIn(owned[0], call(DIRECT + "/item_definitions")[1]["items"])
        code, r = self.start()
        self.assertEqual((code, self.data()["inventory"]), (200, {}))
        self.assertEqual(self.start(), (200, r))        # the answer got lost: still the same run
        self.assertEqual(sent[0]["quests"][0]["quest"]["id"], r["user_quest_id"])

    def test_the_run_is_an_active_quest(self):
        run = self.use()[1]["user_quest_id"]
        for q in (call(f"{DIRECT}/users/{self.uid}/quests?state=active")[1]["items"][-1],
                  call(f"{DIRECT}/users/{self.uid}/quests/{run}")[1]):
            self.assertEqual((q["id"], q["state"], q["quest_definition"]), (run, "active", {"id": 1000000, "type": "arena"}))
            self.assertEqual([(o["current_value"], o["quest_objective_definition"]["value"],
                               o["quest_objective_definition"]["filters"]["player_results"])
                              for o in q["user_quest_objectives"]], [(0, 3, ["Lose"]), (0, 9, ["Win"])])

    def test_draft(self):
        run = self.use()[1]["user_quest_id"]
        first = self.decks(f"/{run}/building")
        self.assertEqual(self.decks(f"/{run}/building"), first)     # no new cards by asking again
        wrong = {"step_id": 1, "step_params": {"card_definition_ids": [99900]}}
        self.assertEqual(self.decks(f"/{run}/building/actions/select_card_definition", wrong)[0], 400)
        offers = self.draft()
        tiers = [{server._tier_map[c // 100] for c in o} for o in offers]
        self.assertEqual((len(offers), {len(t) for t in tiers}, tiers[-1]), (27, {1}, {1}))
        self.assertEqual([len({c // 100 for c in o}) for o in offers], [4] * 26 + [3])
        self.assertFalse(arena.SPIES & {c // 100 for o in offers for c in o})
        [deck] = self.decks(f"?user_quest_id={run}")[1]["items"]
        self.assertEqual((deck["state"], deck["user_quest_id"], [c["id"] for c in deck["card_definitions"]]),
                         ("ready", run, [o[0] for o in offers]))

    def test_how_often_colours_come(self):
        pool = server.arena_pool()
        picks = [arena.offer(pool, 0) for _ in range(6000)]
        share = lambda tier: sum(server._tier_map[p[0] // 100] == tier for p in picks) / len(picks)
        for tier, expected in ((8, 7 / 26), (4, 9 / 26), (2, 10 / 26)):
            self.assertAlmostEqual(share(tier), expected, delta=0.03)
        self.assertAlmostEqual(sum(c % 100 for p in picks for c in p) / 24000, 0.25, delta=0.02)

    def test_nine_wins(self):
        self.set(ranked_items=[], crown_pieces_today=1, crown_pieces_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                 quests={"active": [{"id": 5, "quest": 21, "value": 0, "date": "2026-12-23T00:00:00+00:00"}],
                         "granted": "", "swapped": ""})
        run = self.use()[1]["user_quest_id"]
        self.draft()
        before = self.amount(1)
        for n in range(10):
            self.play(7000 + n, won=n != 4, cards=[132215] if n == 2 else [1])
            if n < 9:
                self.assertEqual(self.data()["inventory"], {"1": 1} if n >= 5 else {})     # a level, no Arena reward yet
        self.assertEqual(self.run_(), (9, 1, "complete"))
        d = self.data()
        self.assertEqual((d["crown_pieces_today"], d["wins_today"]), (1, 0))
        self.assertEqual(d["experience"], 9 * 78 + 28)
        self.assertEqual(sorted(d["ranked_items"]), [28000, 38000, 48000])
        card = d["cards"][-1]["card_definition"]
        self.assertEqual((card["rarity"], card["premium"]), (8, True))
        arena_change, quest_21 = sent[-1]["quests"]
        self.assertEqual((arena_change["quest"]["id"], arena_change["quest"]["state"]), (run, "complete"))
        ore = arena_change["goods"]["currencies"][0]["amount"]
        self.assertIn(ore, (109, 114, 119))
        self.assertEqual(self.amount(1) - before, ore + 40)
        self.assertEqual([i["item_def_id"] for i in arena_change["goods"]["items"]], [1, 38000, 28000, 48000])
        self.assertEqual(quest_21["quest"]["state"], "complete")
        self.assertEqual(self.beaten()[:2], ["AI 7009", "AI 7008"])
        self.assertEqual((len(self.beaten()), self.beaten(page=2)), (9, []))
        # it stays readable for a client that missed the message, but it is over
        self.assertEqual(call(f"{DIRECT}/users/{self.uid}/quests/{run}")[1]["state"], "complete")
        self.assertEqual(self.decks(f"?user_quest_id={run}")[1]["items"], [])
        self.play(7100)
        self.assertEqual((self.run_(), sent[-1]["quests"]), ((9, 1, "complete"), []))
        self.assertNotEqual(self.use()[1]["user_quest_id"], run)
        self.assertEqual((self.run_(), self.beaten()), ((0, 0, "active"), []))

    def test_three_losses_and_draws(self):
        self.use()
        self.play(7200, won=False, rounds=2)        # a draw
        self.assertEqual((self.run_(), sent[-1]["quests"][0]["quest"]["state"]), ((0, 0, "active"), "active"))
        self.play(7201)
        for n in (2, 3, 4):
            self.play(7200 + n, won=False, rounds=1)
        self.assertEqual(self.run_(), (1, 3, "complete"))
        goods = sent[-1]["quests"][0]["goods"]
        self.assertEqual([i["item_def_id"] for i in goods["items"]], [1])       # not enough wins for the border
        self.assertIn(goods["currencies"][0]["amount"], (101, 106, 111))

    def test_items_are_only_for_who_misses_them(self):
        self.use()
        self.set(arena={**self.data()["arena"], "wins": 8, "gaunter": True})
        self.play(7300)
        self.assertEqual([i["item_def_id"] for i in sent[-1]["quests"][0]["goods"]["items"]], [1])

    def test_giving_up(self):
        run = self.use()[1]["user_quest_id"]
        self.set(arena={**self.data()["arena"], "wins": 4, "gaunter": True}, ranked_items=[],
                 quests={"active": [{"id": 5, "quest": 21, "value": 0, "date": "2026-12-23T00:00:00+00:00"}],
                         "granted": "", "swapped": ""})
        give_up = lambda: call(f"{DIRECT}/users/{self.uid}/quests/{run}/abandonment", {})[0]
        self.assertEqual((give_up(), self.run_()), (200, (4, 0, "abandoned")))
        [change] = sent[-1]["quests"]
        self.assertEqual((change["quest"]["state"], [i["item_def_id"] for i in change["goods"]["items"]]), ("abandoned", [1]))
        self.assertEqual((give_up(), self.data()["inventory"]), (403, {"1": 1}))
        self.assertEqual(self.data()["quests"]["active"][0]["value"], 0)

    def test_between_two_people(self):
        self.use()
        self.draft()
        search = lambda uid: call(GAME + "/tickets", {"type": "arena", "game_version": "1"}, uid=uid)[1]
        with unittest.mock.patch.object(server, "find_opponent", lambda _: None):
            for uid, wins in ((self.uid + 1, 7), (self.uid + 2, 1)):
                server.save_data({**server.load_data(str(uid)), "arena": {"wins": wins, "state": "active"}}, str(uid))
                search(uid)
        self.assertIsNotNone(search(self.uid)["lobby_id"])
        self.assertEqual(server._pairings[self.uid]["opponent"], self.uid + 2)      # 0 and 1 wins are closer than 0 and 7
        with unittest.mock.patch.object(relay, "SERVER_PORT", int(INTERNAL.rsplit(":", 1)[1])):
            deck = json.loads(relay.fetch_battle_deck_from_server(self.uid))
            self.assertIsNone(relay.fetch_battle_deck_from_server(self.uid + 5))    # has no deck at all
        self.assertEqual((len(deck["Cards"]), deck["FactionId"]), (26, 8))
        drafted = [c["id"] for c in self.decks("?user_quest_id=1")[1]["items"][0]["card_definitions"]]
        self.assertEqual([c["TemplateId"] * 100 + c["IsPremium"] for c in [*deck["Cards"], deck["Leader"]]], drafted)
        server._pairings[self.uid]["opponent"] = self.uid + 1       # who has an account
        self.finish(int(time.time()))
        self.assertEqual((self.run_(), self.beaten()), ((1, 0, "active"), [f"p{self.uid + 1}"]))

    def test_deck_for_the_ai(self):
        deck = call(DIRECT + "/arena/opponent")[1]
        self.assertEqual((len(deck["Cards"]), server._tier_map[deck["Leader"]["TemplateId"]]), (26, 1))

    def test_no_arena_without_card_data(self):
        with unittest.mock.patch.object(server, "_tier_map", {}):
            self.assertEqual(len(call(DIRECT + "/platforms/GOG/products")[1]["items"]), 2)
            self.assertEqual(self.buy(self.TICKET)[0], 404)

    def test_what_the_client_is_told(self):
        self.use()
        self.set(arena={**self.data()["arena"], "wins": 8})
        self.play(7400)
        got = []
        with unittest.mock.patch.object(broker, "push_notification", lambda n, target_user_id=None: got.append(n)), \
                unittest.mock.patch.object(broker.time, "sleep"):
            broker.send_match_notifications(json.loads(json.dumps(sent[-1])), "1")
        mine = [n for n in got if n["context"].get("user_quest_id") == self.data()["arena"]["id"]]
        self.assertEqual([n["type"] for n in mine],
                         ["quest_completed", "reward_promise", "currencies_added", "items_added", "cards_added"])
        self.assertEqual(mine[1]["payload"], {"items_added": 1, "currencies_added": 1, "cards_added": 1})
        self.assertTrue(all(n["context"]["tag"] == "quest_completed" for n in mine))
        card = mine[4]["payload"]["cards_added"][0]["card_definition"]
        self.assertEqual(card["card_template"]["id"], card["id"] // 100)


class Challenges(Base):
    def test_reward_once_progress_always(self):
        url = f"{GAME}/users/{self.uid}/accomplishments"
        call(url, {"type": "challenge_x"})
        call(url, {"type": "challenge_x"})
        d = self.data()
        self.assertEqual([c["card_definition"]["id"] for c in d["cards"]], [20257201] * 2)
        self.assertEqual(self.amount(1), 1000 + 50)     # once
        self.assertEqual((d["experience"], d.get("crown_pieces_today", 0), len(d["accomplishments"])), (0, 0, 1))
        self.assertEqual((len(sent[0]["cards"]), len(sent[1]["cards"])), (2, 0))

    def test_level_reward_is_paid_after_a_challenge(self):
        self.set(experience=399)
        call(f"{GAME}/users/{self.uid}/accomplishments", {"type": "holiday_03_01"})
        self.assertEqual(self.data()["inventory"], {"1": 1})

    def test_xp_only_for_matches(self):
        def xp(uid, **body):
            before = self.data(uid).get("experience", 0)
            call(f"{GAME}/users/{uid}/accomplishments", body)
            return self.data(uid).get("experience", 0) - before
        self.assertEqual(xp(self.uid, type="challenge_faction_1_leader_1_match_1", rounds=3, hand_cards=16), 93)
        self.assertEqual(xp(self.uid, type="holiday_03_02", rounds=1, hand_cards=7), 26)
        self.assertEqual(xp(self.uid, type="challenge_faction_1_leader_1_match_2"), 64)     # an older mod
        self.assertEqual(xp(self.uid, type="shop_tutorial_started", rounds=2, hand_cards=9), 0)
        self.assertEqual((self.data().get("crown_pieces_today", 0), self.data().get("wins_today", 0)), (0, 0))
        self.assertEqual([s["crowns_after"] for s in sent], [0] * 4)                        # but the client is told


class Holidays(Base):
    def test_avatar_has_to_be_won(self):
        self.assertTrue(server.owns_vanity(self.data(), 45020))         # an older account
        self.set(ranked_items=[])
        self.assertFalse(server.owns_vanity(self.data(), 45020))
        call(f"{GAME}/users/{self.uid}/accomplishments", {"type": "holiday_03_06", "rounds": 1, "hand_cards": 5})
        self.assertTrue(server.owns_vanity(self.data(), 45020))
        self.assertEqual((sent[0]["items"][0]["item_def_id"], self.amount(1), self.data()["experience"]), (45020, 1050, 20))

    def test_every_winter(self):
        def at(setting, *date):
            with unittest.mock.patch.object(server, "server_setting", lambda name: setting):
                return server.holiday_season(datetime(*date, tzinfo=timezone.utc))
        winter = {"id": "holiday_03", "start": "2026-12-19T00:00:00+00:00", "end": "2027-01-09T13:00:00+00:00"}
        following = {"id": "holiday_03", "start": "2027-12-19T00:00:00+00:00", "end": "2028-01-09T13:00:00+00:00"}
        self.assertEqual([at("season", *d) for d in ((2026, 12, 18, 23), (2026, 12, 19), (2027, 1, 9, 12), (2027, 1, 9, 13), (2026, 7, 1))],
                         [winter, winter, winter, following, winter])
        self.assertEqual(at("always", 2026, 7, 1), {"id": "holiday_03", "start": "2026-06-30T00:00:00+00:00", "end": "2027-01-09T13:00:00+00:00"})
        self.assertIsNone(at("off", 2026, 12, 24))


class Ports(Base):
    def test_public_port_only_serves_invitations(self):
        self.assertEqual(self.finish(800, base=PUBLIC)[0], 404)
        self.assertNotIn("experience", self.data())
        self.assertEqual(call(f"{PUBLIC}/internal/user_battle_deck/{self.uid}")[0], 404)
        url = f"{PUBLIC}/internal/game_invitations/"
        self.assertEqual(call(url + str(self.uid), {"sender_id": self.uid + 1, "connection_string": "c"})[0], 200)
        self.assertEqual(call(url + "pending/" + str(self.uid))[1]["inv_id"], "c")


class Direct(Base):
    """Clients whose mod connects straight to the server."""

    def sign_in(self, name, uid):
        return call(f"{DIRECT}/token?client_id=1&grant_type=password&password={uid}&username={name}")

    def test_sign_in_and_renewal(self):
        code, r = self.sign_in(f"p{self.uid}", self.uid)
        self.assertEqual((code, r["user_id"]), (200, str(self.uid)))
        self.assertEqual(server._extract_uid_from_jwt("Bearer " + r["access_token"]), self.uid)
        code, again = call(f"{DIRECT}/token?grant_type=refresh_token&refresh_token={r['refresh_token']}")
        self.assertEqual((code, again["user_id"]), (200, str(self.uid)))

    def test_wrong_sign_in_is_refused(self):
        self.assertEqual(self.sign_in(f"p{self.uid}", self.uid + 1)[0], 401)
        self.assertEqual(self.sign_in("nobody", self.uid)[0], 401)

    def test_login_of_the_launcher_still_works(self):
        ok = call(GAME + "/login", {"username": f"P{self.uid}", "id": str(self.uid)})
        self.assertEqual((ok[0], ok[1]["id"]), (200, self.uid))
        self.assertEqual(call(GAME + "/login", {"username": f"p{self.uid}", "id": self.uid + 1})[0], 404)

    def test_same_path_on_different_services(self):
        path = f".gog.com/users/{self.uid}/public"
        self.assertIn("progress_bar", call(f"{DIRECT}/host/seawolf-profile{path}")[1])
        self.assertIn("equipped", call(f"{DIRECT}/host/seawolf-inventory{path}")[1])
        self.assertIn("current_season", call(f"{DIRECT}/host/seawolf-rankings{path}")[1])

    def test_match_address_is_the_one_the_player_uses(self):
        old = call(GAME + "/tickets", {"type": "quick"}, uid=self.uid)[1]["id"]
        new = call(DIRECT + "/tickets", {"type": "quick"}, uid=self.uid + 1)[1]["id"]
        self.assertEqual(call(f"{GAME}/tickets/{old}")[1]["endpoint"], "ws://127.0.0.1:7777")
        ticket = get_as("my.server:8448", f"{DIRECT}/host/seawolf-matchmaking.gog.com/tickets/{new}")[1]
        self.assertEqual(ticket["endpoint"], "ws://my.server:7777")
        lobby = get_as("192.168.1.5:8448", f"{DIRECT}/lobbies/{ticket['lobby_id']}")[1]
        self.assertEqual(lobby["endpoint"], "ws://192.168.1.5:7777")

    def test_answers_that_are_the_same_for_everyone(self):
        def old_launcher(p):    # the service is only in the Host header
            host, _, path = ("seawolf-" + p).partition("/")
            return get_as(host, f"{GAME}/{path}")
        for get in (lambda p: call(f"{DIRECT}/host/seawolf-{p}"), old_launcher):
            with self.subTest(get=get):
                self.same_for_everyone(get)

    def same_for_everyone(self, get):
        version = "0.9.24_sWHdAdzgBlivTN7cfpTu"
        self.assertIn("configs", get(f"config.gog.com/game/{version}/config.json?_version=14")[1])
        self.assertEqual(get(f"config.gog.com/game/{version}/news/1/GOG/news.initial.en-us")[0], 200)
        self.assertEqual([p["id"] for p in get("shop.gog.com/platforms/GOG/products")[1]["items"]],
                         [str(KEG), str(POWDER)])
        self.assertIn("base_prices", get("deck.gog.com/card_definitions/prices")[1])
        self.assertEqual(get("inventory.gog.com/item_definitions")[1]["items"][0]["id"], 1)
        self.assertEqual(get("config.gog.com/game/../../server.py")[0], 404)

    def test_buying_through_it(self):
        call(f"{DIRECT}/host/seawolf-shop.gog.com/users/{self.uid}/transactions",
             {"products": [{"product_id": KEG, "count": 1}]})
        self.assertEqual(self.data()["inventory"], {"1": 1})


class SignIn(Base):
    """Sign-in codes. "home" and "elsewhere" are two addresses."""

    def ask(self, address, url, body=None):
        c = http.client.HTTPConnection(url[7:].split("/")[0], timeout=20)
        c.request("GET" if body is None else "POST", "/" + url[7:].partition("/")[2], None if body is None else json.dumps(body),
                  {"X-Real-IP": address})
        r = c.getresponse()
        return r.status, json.loads(r.read() or "null")

    def login(self, address, base=DIRECT, **who):
        return self.ask(address, base + "/login", who)

    def moved(self):
        """The code of an account that has been used with a new launcher at home."""
        return self.login("home", username=f"p{self.uid}", id=self.uid)[1]["code"]

    def test_new_accounts_get_one(self):
        code, account = self.ask("home", DIRECT + "/register", {"username": f"new{self.uid}"})
        self.assertEqual((code, len(account["code"])), (201, 16))
        self.assertEqual(self.login("elsewhere", code=account["code"])[1]["username"], f"new{self.uid}")
        old = self.ask("home", GAME + "/register", {"username": f"old{self.uid}"})[1]
        self.assertNotIn("code", old)
        self.assertIsNone(db.get_sign_in(old["id"])["code"])

    def test_an_older_account_gets_one_by_itself(self):
        code = self.moved()
        self.assertEqual(self.moved(), code)                    # and keeps it
        as_typed = "-".join((code[:4], code[4:8], code[8:12], code[12:])).lower()
        status, account = self.login("elsewhere", code=as_typed)
        self.assertEqual((status, account["id"], account["code"]), (200, self.uid, code))
        self.assertEqual(self.login("elsewhere", code="ABCD-ABCD-ABCD-ABCD")[0], 404)

    def test_afterwards_the_user_id_only_works_at_home(self):
        self.assertEqual(self.login("elsewhere", GAME, username=f"p{self.uid}", id=self.uid)[0], 200)
        self.moved()
        for base, hint in ((GAME, "github.com"), (DIRECT, "sign-in code")):
            self.assertEqual(self.login("home", base, username=f"p{self.uid}", id=self.uid)[0], 200)
            status, answer = self.login("elsewhere", base, username=f"p{self.uid}", id=self.uid)
            self.assertEqual(status, 404)
            self.assertIn(hint, answer["error"])
        rename = {"user_id": self.uid, "new_username": f"stolen{self.uid}"}
        self.assertEqual(self.ask("elsewhere", GAME + "/change_username", rename)[0], 404)
        self.assertEqual(self.ask("home", GAME + "/change_username", dict(rename, new_username=f"mine{self.uid}"))[0], 200)
        visible = {"username": f"mine{self.uid}", "id": self.uid}
        self.assertEqual(self.ask("elsewhere", DIRECT + "/online/visibility", visible)[0], 404)
        self.assertEqual(self.ask("elsewhere", DIRECT + "/online/visibility", dict(visible, code=self.moved_code()))[0], 200)

    def moved_code(self):
        return db.get_sign_in(self.uid)["code"]

    def test_the_game_signs_in_with_it(self):
        token = lambda address, base, **q: self.ask(address, base + "/token?" + urllib.parse.urlencode(q))
        old = {"refresh_token": f"privateserver_{self.uid}", "grant_type": "refresh_token"}
        self.assertEqual(token("elsewhere", GAME, **old)[0], 200)       # not moved yet
        code = self.moved()
        self.assertEqual([token(a, b, **old)[0] for a in ("home", "elsewhere") for b in (GAME, DIRECT)], [200, 200, 401, 401])
        with_id = {"grant_type": "password", "username": f"p{self.uid}", "password": self.uid}
        self.assertEqual([token(a, DIRECT, **with_id)[0] for a in ("home", "elsewhere")], [200, 401])
        with contextlib.redirect_stdout(io.StringIO()) as log:
            status, r = token("elsewhere", DIRECT, **dict(with_id, password=code))
        self.assertEqual((status, r["user_id"]), (200, str(self.uid)))
        self.assertNotIn(code, log.getvalue())
        # the library renews it by itself, also after the address has changed
        self.assertEqual(token("on the train", DIRECT, refresh_token=r["refresh_token"], grant_type="refresh_token")[0], 200)
        self.assertEqual(token("on the train", DIRECT, refresh_token=r["refresh_token"] + "x", grant_type="refresh_token")[0], 401)

    def test_old_launchers_hear_of_the_new_one_once(self):
        start = lambda base, uid: call(f"{base}/token?grant_type=refresh_token&refresh_token=privateserver_{uid}")
        heard = lambda uid: "github.com" in call(f"{PUBLIC}/internal/game_invitations/pending/{uid}")[1].get("sender_name", "")
        with unittest.mock.patch.object(server, "release_is_out", lambda: False):
            start(GAME, self.uid)
            self.assertFalse(heard(self.uid))
        with unittest.mock.patch.object(server, "release_is_out", lambda: True):
            start(DIRECT, self.uid + 1)
            self.assertFalse(heard(self.uid + 1))
            for _ in range(3):
                start(GAME, self.uid)
            self.assertEqual([heard(self.uid), heard(self.uid)], [True, False])
            start(GAME, self.uid)
            self.assertFalse(heard(self.uid))


class Cards(Base):
    # template: (faction, tier, rarity). 13 has no rarity in the kegs' pool, like Poor F'ing Infantry.
    TEMPLATES = {10: (1, 2, 1), 11: (1, 8, 8), 12: (8, 4, 4), 13: (8, 2, 2)}

    def setUp(self):
        super().setUp()
        known = {t: v for t, v in self.TEMPLATES.items() if t != 13}
        for name, value in (("_faction_map", {t: v[0] for t, v in known.items()}),
                            ("_tier_map", {t: v[1] for t, v in known.items()}),
                            ("_rarity_map", {t: v[2] for t, v in self.TEMPLATES.items()}),
                            ("_card_pool", {1: [10], 2: [], 4: [12], 8: [11]})):
            patch = unittest.mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def craft(self, full_id):
        return call(f"{GAME}/users/{self.uid}/cards/craft", {"card_definition_id": full_id})[1]["user_card"]

    def test_crafted_card_is_like_any_other(self):
        self.assertEqual(self.craft(1100)["card_definition"],
                         {"id": 1100, "card_template_id": 11, "rarity": 8, "premium": False, "is_deleted": False})
        self.assertEqual(self.craft(1301)["card_definition"],
                         {"id": 1301, "card_template_id": 13, "rarity": 2, "premium": True, "is_deleted": False})
        self.assertEqual([c["card_definition"]["id"] for c in self.data()["cards"]], [1100, 1301])

    def test_cards_crafted_before_are_repaired(self):
        good = {"id": 1200, "card_template_id": 12, "rarity": 4, "premium": False, "is_deleted": False}
        self.set(cards=[{"id": 1, "state": "Seen", "card_definition": {"id": 1301, "card_template_id": 1301, "rarity": 1,
                                                                       "premium": False, "is_deleted": False}},
                        {"id": 2, "state": "New", "card_definition": good}], experience=7)
        server.repair_crafted_cards()
        self.assertEqual(self.data()["cards"], [
            {"id": 1, "state": "Seen", "card_definition": {"id": 1301, "card_template_id": 13, "rarity": 2,
                                                           "premium": True, "is_deleted": False}},
            {"id": 2, "state": "New", "card_definition": good}])
        self.assertEqual(self.data()["experience"], 7)

    def test_profile_counts_what_can_be_used(self):
        # five normal and one premium bronze, only a premium gold, both kinds of a silver, and a card nobody knows
        owned = [1000] * 5 + [1001, 1101, 1200, 1201, 9900]
        self.set(cards=[{"id": n, "card_definition": {"id": i}} for n, i in enumerate(owned)])
        counts = call(f"{GAME}/users/{self.uid}/cards/public")[1]["collection"]
        used = {kind: {k: n for k, n in by.items() if n} for kind, by in counts.items()}
        self.assertEqual(used, {"any": {"Neutral": 4, "NorthernKingdom": 1},
                                "non_premium": {"Neutral": 3, "NorthernKingdom": 1},
                                "premium": {"Neutral": 2, "NorthernKingdom": 1}})
        self.assertEqual(set(counts["any"]), set(server.FACTION_INT_TO_GOG.values()))


class UserData(unittest.TestCase):
    TEXT = '{"cards": [{"id": 1, "card_definition": {"id": 100}}, {"id": 2, "card_definition": {"id": 200}}], "decks": [{"id": 5}], "x": 1}'

    def load(self):
        data = db.UserData.from_json(self.TEXT)
        self.assertIsNotNone(data.cards_text)       # not read yet
        return data

    def test_the_cards_never_get_lost(self):
        whole = json.loads(self.TEXT)
        for use in (dict, lambda d: {**d}, lambda d: {k: d[k] for k in d}, lambda d: dict(d.items()), lambda d: json.loads(json.dumps(dict(d))),
                    lambda d: json.loads(d.to_json())):
            self.assertEqual(use(self.load()), whole)
        data = self.load()
        self.assertTrue("cards" in data and "nothing" not in data)
        data["x"] = 2
        self.assertIsNotNone(data.cards_text)
        self.assertEqual(json.loads(data.to_json()), dict(whole, x=2))
        data["cards"].append({"id": 3})
        self.assertEqual(len(json.loads(data.to_json())["cards"]), 3)
        data = self.load()
        data.update(cards=[])
        self.assertEqual(json.loads(data.to_json())["cards"], [])

    def test_other_orders_work_too(self):
        for text in ('{"x": 1, "cards": [], "decks": []}', '{"cards": [], "x": 1, "decks": []}', '{"cards": [], "decks": []}'):
            data = db.UserData.from_json(text)
            self.assertEqual((dict(data), json.loads(db.UserData.from_json(text).to_json() if len(data) > 2 else text)), (json.loads(text),) * 2)


class Load(Base):
    """What keeps the server usable with a thousand players, see the roadmap."""

    def test_worked_out_only_once_in_a_while(self):
        calls = []
        function = server.cached(60)(lambda: calls.append(1) or len(calls))
        self.assertEqual([function(), function()], [1, 1])
        function.forget()
        self.assertEqual(function(), 2)

    def test_fewer_polls_with_many_players(self):
        pause = lambda uid: call(f"{PUBLIC}/internal/game_invitations/pending/{uid}")[1].get("pause")
        self.assertIsNone(pause(self.uid))
        with unittest.mock.patch.dict(server._last_seen, {10**12 + i: time.time() for i in range(500)}):
            self.assertEqual(pause(self.uid), "10")
            self.assertGreater(server._last_seen[self.uid], time.time() + 5)      # still there until the next poll
            with unittest.mock.patch.dict(server._chatting, {self.uid: time.time() + 9}):
                self.assertIsNone(pause(self.uid))
            answer = call(f"{DIRECT}/online?first=3")[1]
            self.assertLessEqual(len(answer["players"]), 3)

    def test_compressed_answers(self):
        plain = urllib.request.urlopen(f"{DIRECT}/rewards").read()
        r = urllib.request.urlopen(urllib.request.Request(f"{DIRECT}/rewards", headers={"Accept-Encoding": "gzip,deflate"}))
        self.assertEqual((r.headers["Content-Encoding"], gzip.decompress(r.read())), ("gzip", plain))

    def test_cards_straight_from_the_database(self):
        cards = [{"id": i, "card_definition": {"id": 100 * i, "premium": False}, "state": "New"} for i in range(3)]
        self.set(cards=cards)
        answer = call(f"{DIRECT}/users/{self.uid}/cards")[1]
        self.assertEqual((answer["items"], answer["total_count"]), (cards, 3))

    def test_the_door(self):
        clock = [time.monotonic()]

        def rush(door, delay, seconds):     # 10 per second want to come in
            inside = 0
            for _ in range(seconds * 10):
                clock[0] += .1
                inside += door.lets_in(delay, clock[0])
            return inside / seconds
        with unittest.mock.patch.object(server.Door, "MOST", 6.0):
            door = server.Door()
            self.assertAlmostEqual(rush(door, 0, 60), 6, delta=.2)
            rush(door, 2, 30)
            self.assertLess(rush(door, 2, 30), .4)          # too much to do: nearly nobody, but not nobody
            self.assertGreater(rush(door, 2, 100), .2)
            rush(door, 0, 250)
            self.assertAlmostEqual(rush(door, 0, 30), 6, delta=.2)

    def test_players_in_the_game_do_not_notice_the_door(self):
        login = {"username": f"p{self.uid}", "id": self.uid}
        with unittest.mock.patch.object(server.Door, "lets_in", lambda self, delay: False):
            code, answer = call(f"{DIRECT}/login", login)
            self.assertEqual((code, "Very many players" in answer["error"]), (503, True))
            self.assertEqual(call(f"{DIRECT}/register", {"username": f"n{self.uid}"})[0], 503)
            self.assertEqual(call(f"{DIRECT}/users/{self.uid}/decks")[0], 200)
        self.assertEqual(call(f"{DIRECT}/login", login)[0], 200)

    def test_results_of_matches_never_wait(self):
        for _ in range(8):
            server.RequestHandler.WORKING.acquire()
        try:
            self.assertEqual(call(f"{INTERNAL}/internal/friends_rev/1")[0], 200)
        finally:
            for _ in range(8):
                server.RequestHandler.WORKING.release()

    def test_nothing_is_done_for_those_who_have_left(self):
        done = []
        patch = unittest.mock.patch.object(server, "server_setting", side_effect=lambda name: done.append(name))
        for _ in range(8):
            server.RequestHandler.WORKING.acquire()
        with patch:
            stays, leaves = (socket.create_connection(("127.0.0.1", int(DIRECT.rsplit(":", 1)[1]))) for _ in range(2))
            for s in (stays, leaves):
                s.sendall(b"GET /settings HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(.2)
            leaves.close()
            time.sleep(3.1)
            for _ in range(8):
                server.RequestHandler.WORKING.release()
            self.assertIn(b"200", stays.recv(100))
            stays.close()
            time.sleep(.2)
        self.assertEqual(done.count("ranked_ai"), 1)

    def test_threads_are_used_again(self):
        before = threading.active_count()
        for _ in range(40):
            call(f"{DIRECT}/settings")
        self.assertLess(threading.active_count(), before + 5)

    def test_older_databases_get_the_continents(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = os.path.join(folder, "gwent.db")
            old = sqlite3.connect(path)
            old.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, avatar_image_id TEXT, created_date TEXT, data TEXT)")
            old.execute("""INSERT INTO users VALUES (1, 'a', '', '', '{"cards": [], "decks": [], "continent": "EU"}')""")
            old.commit()
            old.close()
            code = "import db; db.init_db(); print(db._get_conn().execute('SELECT continent FROM users').fetchone()[0])"
            r = subprocess.run([sys.executable, "-B", "-c", code], env=dict(os.environ, GWENT_DATA_DIR=folder), capture_output=True,
                               text=True, cwd=os.path.dirname(os.path.abspath(__file__)))
            self.assertEqual(r.stdout.strip(), "EU", r.stderr)

    def test_new_accounts_with_all_cards(self):
        accounts = []
        for n in range(2):
            code, account = call(f"{DIRECT}/register", {"username": f"all{n}-{self.uid}", "full_collection": True})
            self.assertEqual(code, 201)
            data = db.load_data(account["id"])
            wanted = [i for rarity, ids in server._card_pool.items() for t in ids for i in (100 * t, 100 * t + 1)
                      for _ in range(3 if rarity < 3 else 1)]
            self.assertEqual([c["card_definition"]["id"] for c in data["cards"]], wanted)
            self.assertEqual([c["id"] for c in data["cards"]], list(range(100001, data["next_card_id"])))
            self.assertEqual(data["cards"][0], {"id": 100001, "state": "New", "card_definition": server.card_definition(wanted[0])
                                                | {"rarity": 1}})
            accounts.append(account["id"])
        data = db.load_data(accounts[0])
        data["cards"].clear()       # what one does with them has nothing to do with the other
        db.save_data(data, accounts[0])
        self.assertEqual(len(db.load_data(accounts[1])["cards"]), len(wanted))

    def test_a_failed_registration_leaves_the_name_free(self):
        name = f"late{self.uid}"
        with unittest.mock.patch.object(db, "save_data", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(call(f"{DIRECT}/register", {"username": name})[0], 500)
        self.assertEqual(call(f"{DIRECT}/register", {"username": name})[0], 201)


class CardData(unittest.TestCase):
    def test_found_next_to_the_program_too(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "Templates.xml")
            with open(path, "w") as f:
                f.write('<Template Type="CardTemplate" Id="7" Availability="1"><Rarity>1</Rarity><Kind>1</Kind></Template>')
            with unittest.mock.patch.multiple(server, CARD_TEMPLATES_FILE="nowhere", _card_pool=None, _faction_map={}, _tier_map={},
                                              _rarity_map={}, find_card_templates_file=lambda: path):
                self.assertEqual(server.load_card_pool()[1], [7])


class StarterDecks(unittest.TestCase):
    def test_built_from_the_players_own_cards(self):
        cards = [{"id": n, "card_definition": {"card_template_id": t, "premium": p}}
                 for n, (t, p) in enumerate([(1, False), (1, True), (2, True), (2, True), (2, False), (3, True)])]
        with unittest.mock.patch.object(server, "STARTER_DECKS", [
                ("A", "Monster", [1, 2, 2]), ("missing card", "Monster", [1, 9]), ("B", "Skellige", [3, 1])]):
            decks = server.make_starter_decks(cards, 7)
        self.assertEqual([(d["id"], d["name"], d["is_current"], [c["id"] for c in d["user_cards"]]) for d in decks],
                         [(1, "A", True, [1, 2, 3]), (2, "B", False, [5, 1])])
        self.assertTrue(all(len(d[2]) == 26 for d in server.STARTER_DECKS))


class Rewards(Base):
    def test_served_to_the_client(self):
        served = [r for r in call(GAME + "/rewards")[1]["items"] if "season_id" not in (r["event_params"] or {})]
        self.assertEqual(served, [r for r in REWARDS if "season_id" not in (r["event_params"] or {})])

    def test_slots(self):
        block = _reward("x", {}, [(1, _ore(1)), (1, _ore(2)), (0.5, _ore(3)), (0.5, _ore(4)), (0.5, _ore(5))], slots=4)["rewards"]
        for _ in range(50):
            got = [r["currencies"][0]["amount"] for r in server.roll_reward(block)]
            self.assertEqual(got[:2], [1, 2])
            self.assertEqual(len(set(got)), 4)
        self.assertEqual(server.roll_reward(None), [])


class Broker(unittest.TestCase):
    RESULT = dict(level_before=1, level_after=2, xp_before=399, xp_after=149, cells_before=4, cells_after=1,
                  crowns_before=4, crowns_after=6, wins_today=3, currency_totals={"1": 1100})
    ORE = {"currencies": [{"id": 1, "amount": 100}], "items": [], "cards": []}
    KEG = {"currencies": [], "items": [{"id": 9, "item_def_id": 1}], "cards": []}

    def test_dead_connections_end(self):
        with socket.create_server(("127.0.0.1", 0)) as listener, socket.create_connection(listener.getsockname()):
            conn, _ = listener.accept()
            with conn:
                broker.notice_when_gone(conn)
                self.assertTrue(conn.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))
                if hasattr(socket, "TCP_KEEPIDLE"):
                    self.assertEqual(conn.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE), 60)

    def push(self, **extra):
        out = []
        broker.push_notification = lambda n, target_user_id=None: out.append(n)
        broker.time = type("T", (), {"sleep": staticmethod(lambda s: None), "time": staticmethod(time.time)})
        broker.send_match_notifications({**self.RESULT, **extra}, "7")
        return out

    def check(self, out, tags):
        """What the client needs: every promise once, and exactly the promised goods."""
        promises = {n["context"]["tag"]: n["payload"] for n in out if n["type"] == "reward_promise"}
        self.assertEqual(sorted(promises), sorted(tags))
        self.assertEqual(sum(n["type"] == "profile_progress" for n in out), 1)
        for tag, promise in promises.items():
            for kind, count in promise.items():
                got = [n for n in out if n["type"] == kind and n["context"]["tag"] == tag]
                self.assertEqual(len(got), 1 if count else 0)
                self.assertEqual(sum(len(n["payload"][kind]) for n in got), count)
        return promises

    def test_match(self):
        out = self.push(game_id=77, level_goods=self.KEG, tier_goods=self.ORE)
        p = self.check(out, ["profile_progress_reward", "tier_progress_reward", "game_finish_reward"])
        self.assertEqual(p["profile_progress_reward"]["items_added"], 1)
        self.assertEqual(p["tier_progress_reward"]["currencies_added"], 1)
        self.assertTrue(all(n["context"]["game_id"] == 77 for n in out))

    def test_challenge(self):
        out = self.push(acc_type="challenge_x", **self.ORE)
        p = self.check(out, ["profile_progress_reward", "tier_progress_reward", "game_finish_reward",
                             "accomplishment_activated"])
        self.assertEqual(p["accomplishment_activated"]["currencies_added"], 1)
        self.assertTrue(all(n["context"]["type"] == "challenge_x" and "game_id" not in n["context"] for n in out))


class GameClient:
    """As much of the game's network code as the relay sees: it numbers its messages, repeats
    them when asked to, and rejects old numbers."""
    def __init__(self, user_id, key):
        self.user_id, self.key = user_id, key
        self.sent, self.last, self.history, self.got = 0, 0, [], []

    async def connect(self, port):
        self.ws = await websockets.connect(f"ws://127.0.0.1:{port}")
        await self.send(0xff, relay.CMD_PLAYER_AUTHENTICATES, relay.write_string(str(self.user_id))
                        + struct.pack("<Q", self.user_id) + relay.write_string(self.key))
        self.reading = asyncio.ensure_future(self.read(self.ws))
        return self

    async def send(self, kind, command, payload, lost=False):
        self.sent += 1
        msg = bytes([kind, command, 2, 0]) + struct.pack("<I", self.sent) + payload
        self.history.append(msg)
        if not lost:
            await self.ws.send(msg)

    async def say(self, text, lost=False):
        await self.send(0, 1, text.encode(), lost)

    async def read(self, ws):
        try:
            async for msg in ws:
                number, payload = struct.unpack_from("<I", msg, 4)[0], msg[8:]
                if number <= self.last:
                    self.got.append("REJECTED")
                    continue
                self.last = number
                if msg[0] == 0:
                    self.got.append(payload.decode())
                elif msg[1] == relay.CMD_SETUP_PLAYERS:
                    self.got.append(("players", payload[0], struct.unpack_from("<Q", payload, 12)[0], struct.unpack_from("<Q", payload, 24)[0]))
                elif msg[1] == relay.CMD_BROADCAST_EVENT:
                    self.got.append(("event",) + struct.unpack("<hih", payload))
                elif msg[1] == relay.CMD_GAME_FINISHED:
                    self.got.append("finished")
                elif msg[1] == relay.CMD_CONFIRM_RECEIVED and payload[4]:
                    for old in self.history:
                        if struct.unpack_from("<I", old, 4)[0] > struct.unpack_from("<I", payload)[0]:
                            await ws.send(old)
        except websockets.exceptions.ConnectionClosed:
            pass
        self.got.append("closed")

    async def wait(self, *expected):
        """The next messages are these."""
        for _ in range(300):
            if len(self.got) >= len(expected):
                break
            await asyncio.sleep(0.01)
        got, self.got = self.got[:len(expected)], self.got[len(expected):]
        assert got == list(expected), (got, "instead of", expected)


class Relay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.told = []
        for name, value in (("RECONNECT_SECONDS", 0.6), ("PARTNER_SECONDS", 0.6),
                            ("trigger_broker_profile_progress", lambda *a: self.told.append(a[2:4]))):
            patch = unittest.mock.patch.object(relay, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.server = await relay.serve(relay.handler, "127.0.0.1", 0, ping_interval=None)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()

    async def until(self, true):
        for _ in range(300):
            if true():
                return
            await asyncio.sleep(0.01)
        self.fail("waited in vain")

    async def pair(self, a=1, b=2):
        keys = server.access_keys(a, b)
        one, two = await GameClient(a, keys[0]).connect(self.port), await GameClient(b, keys[1]).connect(self.port)
        await one.wait(("players", 1, a, b))
        await two.wait(("players", 2, a, b))
        return one, two

    async def test_two_matches_at_once(self):
        (a1, a2), (b1, b2) = server.access_keys(1, 2), server.access_keys(3, 4)
        clients = [await GameClient(*c).connect(self.port) for c in ((1, a1), (3, b1), (4, b2), (2, a2))]
        await asyncio.gather(clients[0].wait(("players", 1, 1, 2)), clients[3].wait(("players", 2, 1, 2)),
                             clients[1].wait(("players", 1, 3, 4)), clients[2].wait(("players", 2, 3, 4)))
        await clients[0].say("hello")
        await clients[3].wait("hello")
        self.assertEqual([c.got for c in clients], [[], [], [], []])
        for c in clients:
            await c.ws.close()

    async def test_a_break(self):
        one, two = await self.pair()
        await one.say("1")
        await two.wait("1")
        await two.say("arrived")
        await one.wait("arrived")
        two.ws.transport.abort()
        await one.wait(("event", 8, 2, 2))            # opponent reconnecting
        await one.say("2")
        await one.say("3")
        await two.say("lost", lost=True)
        await two.wait("closed")
        await two.connect(self.port)
        await one.wait(("event", 7, 2, 1), "lost")
        await two.say("4")
        await one.wait("4")
        await one.say("5")
        await self.until(lambda: "5" in two.got)
        self.assertEqual([m for m in two.got if m != "REJECTED"], ["2", "3", "5"])
        # the new connection can come before the old one is known to be dead
        await one.connect(self.port)
        await one.say("6")
        await self.until(lambda: two.got[-1] == "6")
        self.assertEqual(self.told, [])
        for c in (one, two):
            await c.ws.close()

    async def test_a_quiet_moment(self):
        """The game numbers its pings like its messages; the answers must not run ahead."""
        one, two = await self.pair()
        for _ in range(50):
            one.sent += 1
            await one.ws.send(bytes([0xff, relay.FRAME_PING, 0, 0xff]) + struct.pack("<I", one.sent))
        await one.say("are you still there?")
        await two.wait("are you still there?")
        await two.say("yes")
        await one.wait("yes")
        for c in (one, two):
            await c.ws.close()

    async def test_leaving_for_good(self):
        for goodbye in (False, True):
            self.told.clear()
            one, two = await self.pair()
            if goodbye:
                await one.ws.close()
                await two.wait(("event", 11, 1, 0))
            else:
                one.ws.transport.abort()
                await two.wait(("event", 8, 1, 2), ("event", 11, 1, 0))
            # the mod of who stayed reports the result; nobody else has to
            await two.send(0, relay.CMD_RELAY_CROWNS, b"\0" + '{"p1":1,"p2":0,"winner":2,"game_id":0}'.encode("utf-16-le"))
            await two.wait("finished")
            await self.until(lambda: len(self.told) == 2)
            self.assertEqual(self.told, [("1", False), ("2", True)])
            await two.ws.close()
            await self.until(lambda: not relay._matches)

    async def test_nobody_waits_for_a_player_who_cancelled(self):
        keys = server.access_keys(1, 2)
        for close in (lambda ws: ws.close(), lambda ws: asyncio.sleep(0, ws.transport.abort()), lambda ws: asyncio.sleep(0.7)):
            one = await GameClient(1, keys[0]).connect(self.port)
            await asyncio.sleep(0.05)
            self.assertEqual(len(relay._matches), 1)
            await close(one.ws)
            await one.wait("closed")
            await self.until(lambda: not relay._matches)
        for c in await self.pair():
            await c.ws.close()


if __name__ == "__main__":
    unittest.main()
