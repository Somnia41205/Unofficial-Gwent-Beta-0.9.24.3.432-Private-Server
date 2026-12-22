"""Tests for server.py, db.py and broker.py. Run from anywhere:

    python deploy/test_server.py

Uses a temporary data folder and free ports, so it never touches a running
server or its database.
"""
import base64
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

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
    _reward("level_up", {"level": 1}, [(1, {})]),
    _reward("level_up", {"level": 2}, [(1, {"item_definitions": [{"id": 1}]})]),
    _reward("level_up", {"level": 3}, [(1, {"cards": [{"amount": 1, "card_rarity": "Legendary", "premium": True}]})]),
    _reward("progression_tier_finished", {"daily_progression_stage": 1}, [(1, _ore(100))]),
    _reward("progression_tier_finished", {"daily_progression_stage": 2}, [(1, _ore(75))]),
    _reward("progression_small_reward", [], [(0.5, _ore(15)), (0.5, _ore(15))]),
    _reward("accomplishment", {"accomplishment": "challenge_x"},
            [(1, {"cards": [{"amount": 2, "card_definition_id": "20257201"}], **_ore(50)})]),
]
with open(os.path.join(_tmp.name, "rewards.json"), "w", encoding="utf-8-sig") as f:
    json.dump({"items": REWARDS}, f)

import broker  # noqa: E402
import db  # noqa: E402
import server  # noqa: E402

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

    def amount(self, currency):
        return server.get_currency(self.data(), currency)["amount"]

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
        self.assertEqual((first["experience"], first["crown_pieces_today"], first["wins_today"]), (150, 2, 1))

    def test_both_players_of_a_match_are_paid(self):
        self.finish(501)
        self.finish(501, rounds=1, won=False, uid=self.uid + 1)
        self.assertEqual(self.data(self.uid + 1)["experience"], 50)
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
        # 15 lost matches x 25 XP (below level 2), 10 kegs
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
        self.assertNotIn(str(self.uid), str(call(DIRECT + "/online")[1]["players"][0]["status"]))


class Challenges(Base):
    def test_reward_once_progress_always(self):
        url = f"{GAME}/users/{self.uid}/accomplishments"
        call(url, {"type": "challenge_x"})
        call(url, {"type": "challenge_x"})
        d = self.data()
        self.assertEqual([c["card_definition"]["id"] for c in d["cards"]], [20257201] * 2)
        self.assertEqual(self.amount(1), 1000 + 50 + 15 + 15)   # challenge once, small daily reward twice
        self.assertEqual((d["experience"], d["crown_pieces_today"], len(d["accomplishments"])), (300, 4, 1))
        self.assertEqual((len(sent[0]["cards"]), len(sent[1]["cards"])), (2, 0))

    def test_level_reward_is_paid_after_a_challenge(self):
        self.set(experience=399)
        call(f"{GAME}/users/{self.uid}/accomplishments", {"type": "challenge_y"})
        self.assertEqual(self.data()["inventory"], {"1": 1})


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

    def test_what_nginx_answers(self):
        version = "0.9.24_sWHdAdzgBlivTN7cfpTu"
        get = lambda p: call(f"{DIRECT}/host/seawolf-{p}")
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


class Rewards(Base):
    def test_served_to_the_client(self):
        self.assertEqual(len(call(GAME + "/rewards")[1]["items"]), len(REWARDS))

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


if __name__ == "__main__":
    unittest.main()
