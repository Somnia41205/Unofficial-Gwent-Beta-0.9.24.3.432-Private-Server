#!/usr/bin/env python3
"""
Gwent Beta WebSocket relay + lobby server.

Both clients connect here. The relay:
1. Receives both PlayerAuthenticates messages (TypeID=0xff, CommandID=0x00)
2. Parses each client's ServiceId from the join payload
3. Sends SetupPlayers (TypeID=0xff, CommandID=0x01) to each client with correct
   PlayerID assignment and the PlayerIDs dict containing both players' ServiceIds
4. Forwards all subsequent game messages bidirectionally, rewriting BundleIDs
   so each client sees a monotonically-increasing sequence from "the server"
5. Responds to application-level pings (ff15) with pongs (ff16)
6. Intercepts PlayerInitialized (CommandID=0x02) from each client; when both
   received, sends BroadcastEvent(PlayerReady) then BroadcastEvent(LobbyInitialized)
7. Intercepts PlayerTimeReq (CommandID=0x05) from each client and replies with
   CurrentTimeRes (CommandID=0x06) directly — not forwarded to the peer
8. Sends ConfirmReceivedMessages ACKs for all received game messages
9. Takes a player back whose connection broke, see Player

RedBundle wire format: [TypeID][CommandID][Target][TargetPlayerID][BundleID LE32][Payload...]
  TypeID=0xff for all internal commands
  TypeID=0x00 for game commands (GwentCommand)
  Application-level ping: ff 15 00 ff [seq LE32]  (8 bytes)
  Application-level pong: ff 16 00 ff [seq LE32]  (8 bytes)

SetupPlayers payload:
  int   PlayerID            (4-byte LE)
  int   dict_count          (4-byte LE)
  for each entry:
    int   key  (PlayerID)   (4-byte LE)
    ulong value (ServiceId) (8-byte LE)
  string SessionID          (7-bit-encoded length prefix + UTF-8; empty = 0x00)

PlayerTimeReq payload:  double SendTime              (8 bytes)
CurrentTimeRes payload: double RequestSendTime       (8 bytes)
                        double RequestReceiveTime    (8 bytes)
                        double ResponseSendTime      (8 bytes)

BroadcastEvent payload: short  EventType            (2 bytes)
                        int    PlayerID              (4 bytes)
                        short  Status               (2 bytes)
"""
import asyncio
import collections
import http.client
import json
import logging
import os
import socket as _socket
import struct
import sys
import tempfile
import time

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [RELAY] %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("relay")

try:
    import websockets
    from websockets.server import serve
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "websockets"])
    import websockets
    from websockets.server import serve

HOST = "0.0.0.0"
PORT = 7777
SERVER_PORT = 8444   # server.py, on this machine only

FRAME_PING  = 0x15
FRAME_PONG  = 0x16
MAGIC       = 0xff
TYPE_INTERNAL = 0xff
TYPE_GAME     = 0x00  # GwentCommand TypeID

CMD_PLAYER_AUTHENTICATES    = 0x00
CMD_SETUP_PLAYERS           = 0x01
CMD_PLAYER_INITIALIZED      = 0x02
CMD_PLAYER_TIME_REQ         = 0x05
CMD_CURRENT_TIME_RES        = 0x06
CMD_BROADCAST_EVENT         = 0x08
CMD_CONFIRM_RECEIVED        = 0x14  # ConfirmReceivedMessages (20)
CMD_GAME_FINISHED           = 0x03  # GameFinished: GameServiceID string + IsServerError bool

# ── Relay-private deck-push message (Problem 2 fix) ───────────────────────────
# TypeID=0x42 is unused by any game handler; RedLobbyManager routes it to the
# executor registered by the mod's Patch_OnlineNetworkConnector_Initialize Postfix.
# CommandID=0x01 signals "here is a player's BattleDeck JSON".
# bytes[3] (TargetPlayerID) = the player slot (1=P1, 2=P2) whose deck this is.
# Payload (bytes[8:]) = UTF-8 BattleDeck JSON string.
TYPE_RELAY_DECK_PUSH  = 0x00  # Routed via TypeID=0x00 executor (RedLobbyManager only dispatches 0x00)
CMD_RELAY_DECK        = 0xF0  # must match RELAY_DECK_CMD in GwentBetaModMain.cs

# ── Relay-private playerinfo-push message (vanity fix) ────────────────────────
# TypeID=0x43 is unused by any game handler; routes to the mod's 0x43 executor.
# CommandID=0x01 signals "here is a player's RelayPlayerInfo JSON".
# bytes[3] (TargetPlayerID) = the player slot (1=P1, 2=P2) whose info this is.
# Payload (bytes[8:]) = UTF-8 RelayPlayerInfo JSON string.
TYPE_RELAY_INFO_PUSH  = 0x00  # Routed via TypeID=0x00 executor (RedLobbyManager only dispatches 0x00)
CMD_RELAY_INFO        = 0xF1  # must match RELAY_INFO_CMD in GwentBetaModMain.cs

# ── Client→relay crown report (round-counting fix) ───────────────────────────
# The AUTHORITY client (P1/C1) sends this at game end with the final per-player
# crown counts (= rounds won). The relay intercepts CommandID=0xF2 in pipe(),
# parses the JSON, and does NOT forward it to the peer. CrownsReportCommand in
# GwentBetaModMain.cs sends [Channel byte][UTF-16LE JSON] as bundle.Payload.
# JSON: {"p1":<int>,"p2":<int>,"winner":<1|2|3>,"game_id":<int>}
CMD_RELAY_CROWNS      = 0xF2  # must match CMD_CROWNS_REPORT in GwentBetaModMain.cs

# LobbyEventType enum values (short)
LOBBY_EVENT_LOBBY_INITIALIZED         = 2
LOBBY_EVENT_LOBBY_ENTERED_BY_OTHER    = 7
LOBBY_EVENT_LOBBY_LEFT_BY_OTHER       = 8
LOBBY_EVENT_PLAYER_READY              = 9
LOBBY_EVENT_PLAYER_DISCONNECTED       = 11
STATUS_RECONNECTED, STATUS_WILL_RECONNECT = 1, 2   # LobbyEventArgs.StatusCode

# ── EActionID enum (for payload decoding) ────────────────────────────────────
ACTION_NAMES = {
    1: "SyncGameSettings",
    2: "SetupPlayer",
    3: "SetupPlayerDeck",
    10: "SwitchGameState",
    100: "DrawCard",
    101: "MulliganCard",
    102: "PlayCard",
    103: "PassRound",
    104: "EndGame",
    105: "RequestPlayerReady",
    106: "ReportPlayerStatus",
    107: "RequestPlayerFinished",
    108: "TimerStarted",
    109: "TimerElapsed",
    110: "CancelRequest",
}

# ── EPlayerStatus enum ────────────────────────────────────────────────────────
PLAYER_STATUS_NAMES = {
    0: "Loading",
    1: "Ready",
    2: "Active",
    3: "Finished",
    4: "Blocked",
    5: "CompromisedClientState",
}

# ── EPlayerId enum (bit flags) ────────────────────────────────────────────────
PLAYER_ID_NAMES = {
    0: "None",
    1: "P1",
    2: "P2",
    3: "AllPlayers",
}


def load_battle_deck_json(data_json_path: str):
    """Read data.json and return BattleDeck JSON string for the current deck.
    Returns None if no deck found or resolution fails.

    BattleDeck format expected by BattleSetupFactory:
      { "FactionId": "NorthernKingdom",
        "Leader": {"TemplateId": 201595, "Premium": true},
        "Cards": [{"TemplateId": ..., "Premium": ...}, ...],
        "Name": "Cursed" }

    The first card in user_cards is treated as the leader (per game client convention).
    """
    try:
        with open(data_json_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log.warning("load_battle_deck_json: could not read %s: %s", data_json_path, e)
        return None

    # Build instance_id -> card_definition lookup
    card_map = {
        c["id"]: c["card_definition"]
        for c in data.get("cards", [])
        if c.get("card_definition")
    }

    # Find the current (active) deck — fall back to first deck
    decks = data.get("decks", [])
    if not decks:
        log.warning("load_battle_deck_json: no decks in data.json")
        return None
    current_deck = next((d for d in decks if d.get("is_current")), decks[0])

    # data.json sometimes uses "NorthernKingdom(s)" but the C# EFactionId enum
    # only has "NorthernRealms". Map any non-canonical strings to the enum values.
    FACTION_ALIASES = {
        "northernkingdom": "NorthernRealms",
        "northernkingdoms": "NorthernRealms",
        "northern_kingdom": "NorthernRealms",
        "northern_kingdoms": "NorthernRealms",
        "northernrealm": "NorthernRealms",
        "northernrealms": "NorthernRealms",
        "neutral": "Neutral",
        "monsters": "Monsters",
        "monster": "Monsters",
        "nilfgaard": "Nilfgaard",
        "scoiatael": "Scoiatael",
        "skellige": "Skellige",
    }

    def normalize_faction(raw):
        if not raw:
            return "Neutral"
        key = raw.replace(" ", "").replace("-", "").lower()
        return FACTION_ALIASES.get(key, raw)

    user_cards = current_deck.get("user_cards", [])
    leader = None
    cards = []
    for i, uc in enumerate(user_cards):
        card_def = card_map.get(uc["id"])
        if not card_def:
            log.debug("load_battle_deck_json: instance id %d not found in card pool", uc["id"])
            continue
        entry = {"TemplateId": card_def["card_template_id"], "Premium": bool(card_def.get("premium", False))}
        if i == 0:
            leader = entry
        else:
            cards.append(entry)

    if leader is None:
        log.warning("load_battle_deck_json: could not resolve leader card")
        return None

    battle_deck = {
        "FactionId": normalize_faction(current_deck.get("faction")),
        "Leader": leader,
        "Cards": cards,
        "Name": current_deck.get("name", "Deck"),
    }
    result = json.dumps(battle_deck, separators=(",", ":"))
    log.info("load_battle_deck_json: resolved deck '%s' faction=%s leader=%d cards=%d",
             battle_deck["Name"], battle_deck["FactionId"], leader["TemplateId"], len(cards))
    return result


# Path to server data.json (same directory as this script)
_DATA_JSON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")
# Cached BattleDeck JSON string (loaded once at startup, refreshed per session if None)
_CACHED_BATTLE_DECK_JSON = None  # type: str | None


def get_battle_deck_json():
    """Return cached BattleDeck JSON, loading from data.json if not yet cached."""
    global _CACHED_BATTLE_DECK_JSON
    if _CACHED_BATTLE_DECK_JSON is None:
        _CACHED_BATTLE_DECK_JSON = load_battle_deck_json(_DATA_JSON_PATH)
    return _CACHED_BATTLE_DECK_JSON

def fetch_battle_deck_from_server(service_id):
    """Fetch a player's BattleDeck JSON from server.py's internal API: the drafted one for an
    Arena match, otherwise the active one. Returns None on failure."""
    try:
        server = http.client.HTTPConnection("127.0.0.1", SERVER_PORT, timeout=3)
        server.request("GET", f"/internal/user_battle_deck/{service_id}")
        answer = server.getresponse()
        deck_json = answer.read().decode("utf-8")
        server.close()
        if answer.status != 200:
            log.warning("fetch_battle_deck_from_server(%s): HTTP %s %s", service_id, answer.status, deck_json)
            return None
        log.info("fetch_battle_deck_from_server(%s): got %d bytes", service_id, len(deck_json))
        return deck_json
    except Exception as e:
        log.warning("fetch_battle_deck_from_server(%s) failed: %s", service_id, e)
        return None


def write_deck_files_for_dll_fallback(p1_deck_json: str = None, p2_deck_json: str = None):
    """
    Write deck JSON to %TEMP%/gwent_relay_deck_<0|1>.json.

    gwent_relay_deck_0.json → P1's deck (game.Settings.P1.Deck)
    gwent_relay_deck_1.json → P2's deck (game.Settings.P2.Deck)

    When p1_deck_json / p2_deck_json are provided (cross-network: each player sent
    their own deck in PlayerInitialized), the correct per-player decks are written.
    When not provided (single-machine fallback), both slots get the same data.json deck.

    These files are read by the mod's LobbyInitialized lambda as a last-resort fallback
    when neither the relay-push cache (TypeID=0x42) nor the local OnStartMatchmaking
    cache has been populated.  The relay-push path is preferred for cross-network play.
    """
    fallback_json = get_battle_deck_json()

    p1_json = p1_deck_json or fallback_json
    p2_json = p2_deck_json or fallback_json

    if not p1_json and not p2_json:
        log.warning("write_deck_files_for_dll_fallback: no deck available for either player — skipping")
        return False

    tmp = tempfile.gettempdir()
    ok = True
    for idx, deck_json in [(0, p1_json), (1, p2_json)]:
        if not deck_json:
            log.warning("write_deck_files_for_dll_fallback: no deck for slot %d — skipping", idx)
            continue
        p = os.path.join(tmp, f"gwent_relay_deck_{idx}.json")
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write(deck_json)
            log.info("Wrote deck fallback file: %s (%d bytes)", p, len(deck_json))
        except Exception as e:
            log.warning("Failed to write deck fallback file %s: %s", p, e)
            ok = False
    return ok


def decode_game_action_summary(payload: bytes) -> str:
    """Decode a GwentCommand payload to extract action info.
    GwentCommand payload: [channel 1B][Unicode-encoded StringDataBuffer content...]
    StringDataBuffer format: actionId(int32) networkId(int32) ... action-specific params
    """
    if len(payload) < 5:
        return f"(too short: {len(payload)}B)"

    channel = payload[0]
    # The rest is UTF-16LE encoded string that represents serialized action data
    # StringDataBuffer writes: actionId, networkId, firesTriggers, delay, then action-specific
    # But it's encoded as a string of pipe-separated values
    try:
        text = payload[1:].decode('utf-16-le', errors='replace')
        parts = text.split(';')
        if len(parts) >= 1:
            try:
                action_id = int(parts[0])
                action_name = ACTION_NAMES.get(action_id, f"Unknown({action_id})")
            except (ValueError, IndexError):
                return f"ch={channel} raw={text[:80]}"

            detail = f"ActionID={action_id}({action_name})"

            # For ReportPlayerStatus (106): parts are actionId|networkId|triggers|delay|playerId|status|hash
            if action_id == 106 and len(parts) >= 6:
                try:
                    player_id = int(parts[4])
                    player_name = PLAYER_ID_NAMES.get(player_id, f"?{player_id}")
                    status = int(parts[5])
                    status_name = PLAYER_STATUS_NAMES.get(status, f"?{status}")
                    hash_val = parts[6] if len(parts) >= 7 else ""
                    detail += f" player={player_name} status={status_name}"
                    if hash_val:
                        detail += f" hash={hash_val[:20]}"
                except (ValueError, IndexError):
                    pass

            # For RequestPlayerReady (105) / RequestPlayerFinished (107):
            # parts: actionId|networkId|triggers|delay|requestId|playerId|targetPlayer|canCancel|...
            elif action_id in (105, 107) and len(parts) >= 7:
                try:
                    req_id = int(parts[4])
                    player_id = int(parts[5])
                    target_player = int(parts[6])
                    player_name = PLAYER_ID_NAMES.get(player_id, f"?{player_id}")
                    target_name = PLAYER_ID_NAMES.get(target_player, f"?{target_player}")
                    detail += f" reqId={req_id} player={player_name} target={target_name}"
                except (ValueError, IndexError):
                    pass

            # For SwitchGameState (10):
            elif action_id == 10 and len(parts) >= 6:
                try:
                    from_state = int(parts[4])
                    to_state = int(parts[5])
                    STATE_NAMES = {1: "Init", 2: "DrawCards", 4: "Mulligan", 8: "ChoosePlayer",
                                   16: "RoundStart", 32: "TurnStart", 64: "Turn", 128: "TurnEnd",
                                   256: "RoundEnd", 384: "ClearBoard", 512: "Results"}
                    detail += f" from={STATE_NAMES.get(from_state, from_state)} to={STATE_NAMES.get(to_state, to_state)}"
                except (ValueError, IndexError):
                    pass

            # For SetupPlayer (2):
            elif action_id == 2 and len(parts) >= 5:
                try:
                    player_id = int(parts[4])
                    player_name = PLAYER_ID_NAMES.get(player_id, f"?{player_id}")
                    detail += f" player={player_name}"
                except (ValueError, IndexError):
                    pass

            # DIAG (timeout investigation): always append the raw leading fields so the
            # status-report round-trip (ready/finished/status) can be read empirically
            # regardless of name-map correctness. parts = actionId;networkId;triggers;delay;...
            try:
                detail += " raw=[" + ";".join(parts[:8]) + "]"
            except Exception:
                pass
            return detail
    except Exception as e:
        return f"(decode error: {e})"

    return f"(undecoded {len(payload)}B)"


def make_pong(ping_msg: bytes) -> bytes:
    pong = bytearray(ping_msg)
    pong[1] = FRAME_PONG
    return bytes(pong)


def is_ping(msg: bytes) -> bool:
    return (len(msg) == 8
            and msg[0] == MAGIC
            and msg[1] == FRAME_PING
            and msg[3] == MAGIC)


def is_join(msg: bytes) -> bool:
    """PlayerAuthenticates: TypeID=0xff, CommandID=0x00"""
    return (len(msg) >= 8
            and msg[0] == TYPE_INTERNAL
            and msg[1] == CMD_PLAYER_AUTHENTICATES)


def is_player_initialized(msg: bytes) -> bool:
    """PlayerInitialized: TypeID=0xff, CommandID=0x02"""
    return (len(msg) >= 8
            and msg[0] == TYPE_INTERNAL
            and msg[1] == CMD_PLAYER_INITIALIZED)


def is_time_req(msg: bytes) -> bool:
    """PlayerTimeReq: TypeID=0xff, CommandID=0x05"""
    return (len(msg) >= 16  # 8 header + 8 double
            and msg[0] == TYPE_INTERNAL
            and msg[1] == CMD_PLAYER_TIME_REQ)


def is_confirm_received(msg: bytes) -> bool:
    """ConfirmReceivedMessages: TypeID=0xff, CommandID=0x14"""
    return (len(msg) >= 8
            and msg[0] == TYPE_INTERNAL
            and msg[1] == CMD_CONFIRM_RECEIVED)


def is_game_command(msg: bytes) -> bool:
    """Game action: TypeID=0x00"""
    return len(msg) >= 8 and msg[0] == TYPE_GAME


def get_seq(msg: bytes) -> int:
    return struct.unpack_from("<I", msg, 4)[0]


def rewrite_bundle_id(msg: bytes, new_id: int) -> bytes:
    """Replace bytes [4:8] (BundleID LE32) with new_id."""
    buf = bytearray(msg)
    struct.pack_into("<I", buf, 4, new_id)
    return bytes(buf)


def read_string_from(data: bytes, offset: int):
    """Read a .NET BinaryWriter string (7-bit encoded length + UTF-8 bytes).
    Returns (string_value, new_offset)."""
    length = 0
    shift = 0
    while offset < len(data):
        b = data[offset]
        offset += 1
        length |= (b & 0x7f) << shift
        if not (b & 0x80):
            break
        shift += 7
    s = data[offset:offset + length].decode("utf-8", errors="replace")
    return s, offset + length


def read_dict_from(data: bytes, offset: int):
    """Read a .NET RedBinaryWriter Dictionary<string,string>.
    Format: int32 count, then count * (7bit-string key, 7bit-string value).
    Returns (dict, new_offset)."""
    if offset + 4 > len(data):
        return {}, offset
    count = struct.unpack_from("<i", data, offset)[0]
    offset += 4
    d = {}
    for _ in range(count):
        key, offset = read_string_from(data, offset)
        val, offset = read_string_from(data, offset)
        d[key] = val
    return d, offset


def parse_player_authenticates(msg: bytes):
    """Parse PlayerAuthenticates from raw wire message.
    Returns (name, service_id, access_key) or None on failure."""
    if len(msg) < 8:
        return None
    payload = msg[8:]
    try:
        offset = 0
        name, offset = read_string_from(payload, offset)
        if offset + 8 > len(payload):
            return None
        service_id = struct.unpack_from("<Q", payload, offset)[0]
        offset += 8
        access_key, offset = read_string_from(payload, offset)
        return name, service_id, access_key
    except Exception as e:
        log.warning("Failed to parse PlayerAuthenticates: %s", e)
        return None


def parse_player_initialized(msg: bytes):
    """Parse PlayerInitialized (CMD=0x02) from raw wire message.
    Format: Name (7bit+utf8), ServiceId (ulong LE8), Params (Dictionary<string,string>).
    Returns (name, service_id, params_dict) or None on failure."""
    if len(msg) < 8:
        return None
    payload = msg[8:]
    try:
        offset = 0
        name, offset = read_string_from(payload, offset)
        if offset + 8 > len(payload):
            return None
        service_id = struct.unpack_from("<Q", payload, offset)[0]
        offset += 8
        params, offset = read_dict_from(payload, offset)
        return name, service_id, params
    except Exception as e:
        log.warning("Failed to parse PlayerInitialized: %s", e)
        return None


def write_7bit_encoded_int(value: int) -> bytes:
    """Encode an int using .NET BinaryWriter 7-bit encoding."""
    result = bytearray()
    while value > 0x7f:
        result.append((value & 0x7f) | 0x80)
        value >>= 7
    result.append(value & 0x7f)
    return bytes(result)


def write_string(s: str) -> bytes:
    """Encode a string as .NET BinaryWriter 7-bit-length-prefixed UTF-8."""
    enc = s.encode("utf-8")
    return write_7bit_encoded_int(len(enc)) + enc


def write_dict(d: dict) -> bytes:
    """Encode a Dictionary<string,string> as RedBinaryWriter.Write(dict).
    Format: int32 count, then count * (7bit-string key, 7bit-string value)."""
    buf = bytearray()
    buf += struct.pack("<i", len(d))
    for k, v in d.items():
        buf += write_string(k)
        buf += write_string(v)
    return bytes(buf)


def build_player_initialized_payload(name: str, service_id: int, params: dict) -> bytes:
    """Build PlayerInitialized (CMD=0x02) payload.
    Format: Name (7bit+utf8), ServiceId (ulong LE8), Params (Dictionary<string,string>)."""
    buf = bytearray()
    buf += write_string(name)
    buf += struct.pack("<Q", service_id)
    buf += write_dict(params)
    return bytes(buf)


def build_setup_players_payload(player_id: int, player_ids: dict, session_id: str = "") -> bytes:
    """
    Build SetupPlayers payload matching RedBinaryWriter output:
      Write(int PlayerID)
      Write(Dictionary<int,ulong> PlayerIDs)  -> 4-byte count + (4-byte int + 8-byte ulong) each
      Write(string SessionID)                 -> 7-bit length + UTF-8
    """
    buf = bytearray()
    buf += struct.pack("<i", player_id)
    buf += struct.pack("<i", len(player_ids))
    for k, v in player_ids.items():
        buf += struct.pack("<i", k)
        buf += struct.pack("<Q", v)
    encoded = session_id.encode("utf-8")
    buf += write_7bit_encoded_int(len(encoded))
    buf += encoded
    return bytes(buf)


def build_red_bundle(command_id: int, payload: bytes, bundle_id: int = 1,
                     target: int = 0, target_player_id: int = 0) -> bytes:
    """Build a full RedBundle wire message."""
    header = bytes([
        TYPE_INTERNAL,
        command_id,
        target,
        target_player_id & 0xff
    ]) + struct.pack("<I", bundle_id)
    return header + payload


def build_broadcast_event(event_type: int, bundle_id: int,
                           player_id: int = 0, status: int = 0) -> bytes:
    """
    BroadcastEvent (CommandID=0x08) payload:
      short EventType  (2 bytes LE)
      int   PlayerID   (4 bytes LE)
      short Status     (2 bytes LE)
    """
    payload = struct.pack("<hih", event_type, player_id, status)
    return build_red_bundle(CMD_BROADCAST_EVENT, payload, bundle_id=bundle_id)


def build_confirm_received(last_bundle_id: int, ack_bundle_id: int,
                           should_send_unreceived: bool = False) -> bytes:
    """
    ConfirmReceivedMessages (CommandID=0x14) payload:
      uint LastReceivedBundleId (4 bytes LE)
      bool ShouldSendUnreceived (1 byte)
    ack_bundle_id: the relay's own outgoing bundleId for this ACK message.
    """
    payload = struct.pack("<IB", last_bundle_id, 1 if should_send_unreceived else 0)
    return build_red_bundle(CMD_CONFIRM_RECEIVED, payload, bundle_id=ack_bundle_id)


def build_deck_push(player_slot: int, deck_json: str, bundle_id: int) -> bytes:
    """
    Build a relay-private deck-push bundle (TypeID=0x42, CommandID=0x01).
    player_slot: 1 for P1, 2 for P2.
    deck_json:   UTF-8 BattleDeck JSON to deliver.
    Payload = UTF-8 deck JSON bytes starting at byte offset 8.
    The receiving mod executor reads bytes[8:] as the deck JSON.
    """
    payload = deck_json.encode("utf-8")
    header = bytes([
        TYPE_RELAY_DECK_PUSH,       # TypeID  (0x42)
        CMD_RELAY_DECK,              # CommandID (0x01)
        0x00,                        # Target (unused)
        player_slot & 0xff,          # TargetPlayerID = player slot
    ]) + struct.pack("<I", bundle_id)
    return header + payload


def build_info_push(player_slot: int, info_json: str, bundle_id: int) -> bytes:
    """
    Build a relay-private playerinfo-push bundle (TypeID=0x43, CommandID=0x01).
    player_slot: 1 for P1, 2 for P2.
    info_json:   UTF-8 RelayPlayerInfo JSON to deliver.
    Payload = UTF-8 info JSON bytes starting at byte offset 8.
    The receiving mod executor reads bytes[8:] as the info JSON.
    """
    payload = info_json.encode("utf-8")
    header = bytes([
        TYPE_RELAY_INFO_PUSH,       # TypeID  (0x43)
        CMD_RELAY_INFO,              # CommandID (0x01)
        0x00,                        # Target (unused)
        player_slot & 0xff,          # TargetPlayerID = player slot
    ]) + struct.pack("<I", bundle_id)
    return header + payload


def build_current_time_res(request_send_time: float, request_receive_time: float,
                            response_send_time: float, bundle_id: int) -> bytes:
    """
    CurrentTimeRes (CommandID=0x06) payload:
      double RequestSendTime    (8 bytes LE)
      double RequestReceiveTime (8 bytes LE)
      double ResponseSendTime   (8 bytes LE)
    """
    payload = struct.pack("<ddd", request_send_time, request_receive_time, response_send_time)
    return build_red_bundle(CMD_CURRENT_TIME_RES, payload, bundle_id=bundle_id)


def build_game_finished(game_service_id: str, bundle_id: int, is_server_error: bool = False) -> bytes:
    """Build a GameFinished (CommandID=0x03) bundle.

    Mirrors RedNetwork.GameFinished.GetBytes():
      string GameServiceID   (.NET BinaryWriter 7-bit-length-prefixed UTF-8)
      bool   IsServerError   (1 byte, 0=false)

    Fires LobbyEventType.GameFinished in RedLobbyManager, which calls
    AppGameOutcomeState.OnEndGameDataReceived and sets GameLogId = int(GameServiceID).
    Must be sent to both clients so each enters the reward state machine.
    """
    payload = write_string(game_service_id) + bytes([1 if is_server_error else 0])
    return build_red_bundle(CMD_GAME_FINISHED, payload, bundle_id=bundle_id)


# ── The two players of a match ──────────────────────────────────────────────
JOIN_SECONDS      = 30   # until a new connection says who it is
PARTNER_SECONDS   = 90   # until the other player of the match has to be here
SILENCE_SECONDS   = 30   # without a sign of life (the game pings every 2.5 s) a connection is dead
RECONNECT_SECONDS = 50   # for coming back, per player and match, like the original

_matches = {}            # { match: {"players": [Player, ...], "full": Event} }


def match_key(access_key):
    """(user ID, match) from server.py's "host-key-<user ID>-<match>"."""
    user_id, _, match = (access_key or "").split("-key-", 1)[-1].partition("-")
    return int(user_id) if user_id.isdigit() else 0, match


class Player:
    """One side of a match. When its connection breaks, the game calls again by itself for
    up to 51 seconds, and then both sides repeat what the other one has not confirmed. So
    the rest of the relay only sees a pause.

    The game rejects a message with a lower number than the last one, so they are numbered
    here, at the moment they are sent. That includes the answers to its pings: with the
    number of the ping they would run ahead in quiet moments, and the game would reject what
    comes after them."""
    NOT_REPEATED = (FRAME_PONG, CMD_CURRENT_TIME_RES, CMD_CONFIRM_RECEIVED)

    def __init__(self, ws, user_id):
        self.ws, self.user_id = ws, user_id
        self.slot, self.other, self.tracker = 0, None, {}
        self.sent = 0                             # number of the last message to the player
        self.unconfirmed = collections.deque()    # (number, message)
        self.received, self.last = set(), 0       # numbers of the messages from the player
        self.sending, self.returned = asyncio.Lock(), asyncio.Event()
        self.seconds_left, self.gone = RECONNECT_SECONDS, False

    async def send(self, msg):
        async with self.sending:
            await self._send(msg)

    async def _send(self, msg):
        self.sent += 1
        msg = rewrite_bundle_id(msg, self.sent)
        if msg[0] != TYPE_INTERNAL or msg[1] not in self.NOT_REPEATED:
            self.unconfirmed.append((self.sent, msg))
        try:
            await self.ws.send(msg)
        except websockets.exceptions.ConnectionClosed:
            pass    # repeated when the player is back

    async def event(self, event_type, slot, status=0):
        await self.send(build_broadcast_event(event_type, 0, slot, status))

    def confirmed(self, number):
        while self.unconfirmed and self.unconfirmed[0][0] <= number:
            self.unconfirmed.popleft()

    async def __aiter__(self):
        """The player's messages, until they have left for good."""
        while True:
            ws = self.ws
            try:
                while True:
                    yield await asyncio.wait_for(ws.recv(), SILENCE_SECONDS)
            except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                ws.transport.abort()
            if self.ws is ws and not await self._wait_for_return():
                return

    async def _wait_for_return(self):
        playing = lambda: not self.tracker.get('game_finish_triggered')
        started = time.monotonic()
        self.returned.clear()
        # 1006: broken. Everything else is a goodbye, then the game does not call again.
        if self.ws.close_code in (None, 1006) and not self.other.gone:
            log.info("P%d lost the connection, %d s to come back", self.slot, self.seconds_left)
            if playing():
                await self.other.event(LOBBY_EVENT_LOBBY_LEFT_BY_OTHER, self.slot, STATUS_WILL_RECONNECT)
            try:
                await asyncio.wait_for(self.returned.wait(), self.seconds_left)
                self.seconds_left -= time.monotonic() - started
                return True
            except asyncio.TimeoutError:
                pass
        self.gone = True
        log.info("P%d has left", self.slot)
        if playing() and not self.other.gone:
            await self.other.event(LOBBY_EVENT_PLAYER_DISCONNECTED, self.slot)
            asyncio.ensure_future(_finish_without_report(self.tracker, winner=self.other.slot))
        return False

    async def come_back(self, ws):
        self.ws.transport.abort()    # it may not know yet that it is dead
        async with self.sending:
            self.ws = ws
            for _, msg in self.unconfirmed:
                await ws.send(msg)
            await self._send(build_confirm_received(self.last, 0, should_send_unreceived=True))
        self.returned.set()
        log.info("P%d is back, repeated %d messages", self.slot, len(self.unconfirmed))
        if not self.tracker.get('game_finish_triggered'):
            await self.other.event(LOBBY_EVENT_LOBBY_ENTERED_BY_OTHER, self.slot, STATUS_RECONNECTED)


async def recv_join(ws, label) -> bytes:
    """Drain pings (respond with pongs) until we get the join message."""
    async for msg in ws:
        if not isinstance(msg, bytes):
            continue
        if is_ping(msg):
            await ws.send(make_pong(msg))
            continue
        if is_join(msg):
            log.info("%s join received (%d bytes) [%s]", label, len(msg), msg[:24].hex())
            return msg
        log.info("%s unknown frame type=0x%02x (%d bytes) before join",
                 label, msg[1] if len(msg) > 1 else 0, len(msg))


TARGET_SERVER        = 0x00
TARGET_TARGET_PLAYER = 0x01
TARGET_ALL_PLAYERS   = 0x02
TARGET_ALL_PLAYERS2  = 0x03  # observed in the wild as broadcast


def trigger_broker_profile_progress(rounds_won: int = 1, game_id: int = 0,
                                    user_id: str = None, won: bool = None, report=None):
    """Notify server.py of a regular match win so it can update XP/crowns in data.json
    and then trigger broker.py to push a profile_progress notification.
    Calls the /internal/game_finish endpoint on server.py (HTTP, no TLS, port 8444).
    rounds_won: how many rounds the local player won (1 or 2), used for crown pieces.
    user_id: GOG user ID string to target the correct per-user data file.
    report: more about this player's match from the mod, see _reports().
    """
    try:
        body = {**(report or {}), "rounds_won": rounds_won, "game_id": game_id}
        if won is not None:
            body["won"] = bool(won)
        if user_id:
            body["user_id"] = str(user_id)
        payload = json.dumps(body)
        header = (
            f"POST /internal/game_finish HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"\r\n"
        )
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(("127.0.0.1", SERVER_PORT))
        s.sendall(header.encode() + payload.encode())
        s.recv(256)
        s.close()
        log.info("GAME FINISH trigger sent: rounds_won=%d won=%s game_id=%d",
                 rounds_won, won, game_id)
    except Exception as e:
        log.warning("GAME FINISH trigger failed: %s", e)


def match_winners(winner):
    """(P1 won, P2 won) from the reported winner: 1=P1, 2=P2, 3=both, which is a draw
    and a win for nobody."""
    return winner == 1, winner == 2


def _reports(crowns):
    """What server.py needs besides the result, for P1 and P2: the cards played (for
    quests), and the finished rounds and cards played from the hand (for XP). Mods from
    before December 2026 leave some of it out."""
    names = {"cards_played": "c{}", "hand_cards": "h{}", "rounds": "rounds"}
    return [{name: crowns[key.format(slot)] for name, key in names.items() if key.format(slot) in crowns}
            for slot in (1, 2)]


async def _finish_without_report(init_tracker, winner=0):
    """The match is over; give the mod's report some time. Without it nobody knows who
    won, so it is a draw: both players get past the outcome screen and nobody is paid
    for a win that wasn't one. Unless the other player has left: then winner is the slot
    of who stayed."""
    game_id = init_tracker.get('game_id', 0)
    game_id_str = str(game_id)
    await asyncio.sleep(10.0 if winner else 2.0)
    async with init_tracker['lock']:
        if init_tracker.get('game_finish_triggered'):
            log.info("Fallback skipped: CrownsReport already handled game_id=%s", game_id_str)
            return
        init_tracker['game_finish_triggered'] = True
    log.warning("CrownsReport not received; winner: %s game_id=%s", winner or "nobody, a draw", game_id_str)
    crowns = {0: (2, 2), 1: (2, 0), 2: (0, 2)}[winner]
    await _fire_game_finish_from_crowns(init_tracker, game_id, game_id_str,
                                        crowns[0], winner == 1, crowns[1], winner == 2, {}, {})


async def _fire_game_finish_from_crowns(init_tracker, game_id, game_id_str,
                                        p1c, p1_won, p2c, p2_won, p1_report, p2_report):
    """Inject GameFinished to both clients and fire the per-player game_finish
    trigger using AUTHORITATIVE crown counts reported by the mod.

    p1c / p2c : final crowns (= rounds won, 0/1/2) for slot P1 / P2.
    p1_won / p2_won : whether that slot won the match; neither in a draw.
    p1_report / p2_report : see _reports().
    Slot P1 maps to service_id_1, slot P2 maps to service_id_2.
    """
    await asyncio.sleep(0.5)  # let the last game action reach both clients first
    for player in init_tracker['players']:
        await player.send(build_game_finished(game_id_str, 0))
    log.info("GameFinished -> both, game_id=%s", game_id_str)
    _loop = asyncio.get_event_loop()
    sid1 = str(init_tracker.get('service_id_1', ''))
    sid2 = str(init_tracker.get('service_id_2', ''))
    # P1 -> service_id_1, P2 -> service_id_2. rounds_won = that player's crowns.
    await _loop.run_in_executor(
        None, trigger_broker_profile_progress, p1c, game_id, sid1, p1_won, p1_report)
    await _loop.run_in_executor(
        None, trigger_broker_profile_progress, p2c, game_id, sid2, p2_won, p2_report)


async def pipe(src, dst, init_tracker: dict):
    """
    Relay src→dst (both Player), intercepting:
      - App-level pings (ff15)     → pong back to src
      - PlayerTimeReq (ff05)       → reply with CurrentTimeRes to src
      - ConfirmReceivedMessages    → forget what src has confirmed (no forwarding)
      - PlayerInitialized (ff02)   → track; when both received, trigger lobby init sequence
      - TargetPlayer msgs for src  → drop (authority applied locally)
      - Everything else            → stamp sender, forward to dst
      After each forwarded/dropped data message, send ConfirmReceivedMessages ACK to src.
    """
    src_player_id = src.slot
    label = "C%d->C%d" % (src.slot, dst.slot)
    msg_count = 0
    try:
        async for msg in src:
            if not isinstance(msg, bytes) or len(msg) < 8:
                continue

            if is_ping(msg):
                await src.send(make_pong(msg))
                continue

            number = struct.unpack_from("<I", msg, 4)[0]
            if number in src.received:
                continue    # repeated after a break, but it had arrived
            src.received.add(number)
            src.last = max(src.last, number)

            if is_join(msg):
                pass    # repeated after a break

            elif is_player_initialized(msg):
                log.info("%s PlayerInitialized intercepted (%d bytes) [%s]",
                         label, len(msg), msg[:16].hex())
                # Parse and store name + params (Deck, PlayerInfo) for this player
                parsed_init = parse_player_initialized(msg)
                if parsed_init:
                    p_name, p_sid, p_params = parsed_init
                    deck_present = "Deck" in p_params
                    info_present = "PlayerInfo" in p_params
                    log.info("%s PlayerInitialized: name=%r serviceId=%d hasDeck=%s hasPlayerInfo=%s params_keys=%s",
                             label, p_name, p_sid, deck_present, info_present, list(p_params.keys()))
                    # GOG matchmaking path never sets Params["Deck"].
                    # The mod's OnStartMatchmaking patch appends each client's deck to
                    # gwent_relay_deck_queue.json in the order they click "Find Game":
                    #   queue[0] → first  client to queue → C1/P1
                    #   queue[1] → second client to queue → C2/P2
                    # This works even on same-machine testing where both clients share
                    # %TEMP% and have the same ServiceId (same GOG account).
                    # Fallback chain: queue → deck_0.json → data.json
                    # ── PlayerInfo queue read ─────────────────────────────────────────
                    # Read the playerinfo queue written by the mod's OnStartMatchmaking
                    # patch.  Stored in init_tracker for _send_lobby_init_sequence.
                    if not info_present:
                        info_json_val = None
                        try:
                            tmp_pi = tempfile.gettempdir()
                            pi_queue_path = os.path.join(tmp_pi, "gwent_relay_playerinfo_queue.json")
                            pi_queue_index = src_player_id - 1
                            if os.path.exists(pi_queue_path):
                                with open(pi_queue_path, "r", encoding="utf-8") as _pif:
                                    pi_queue = json.loads(_pif.read())
                                if isinstance(pi_queue, list) and len(pi_queue) > pi_queue_index:
                                    candidate = pi_queue[pi_queue_index].strip() if pi_queue[pi_queue_index] else ""
                                    if candidate:
                                        info_json_val = candidate
                                        log.info("%s Injected PlayerInfo from queue[%d] (%d bytes)",
                                                 label, pi_queue_index, len(info_json_val))
                        except Exception as _pie:
                            log.warning("%s Could not read playerinfo queue: %s", label, _pie)
                        if info_json_val:
                            p_params = dict(p_params)  # copy before mutating (may already be copied for deck)
                            p_params["PlayerInfo"] = info_json_val

                    if not deck_present:
                        deck_json = None
                        # Fetch from server.py API using player's serviceId
                        deck_json = await asyncio.get_event_loop().run_in_executor(
                            None, fetch_battle_deck_from_server, src.user_id)
                        if deck_json:
                            log.info("%s Fetched Deck from server API for serviceId=%d (%d bytes)",
                                     label, p_sid, len(deck_json))
                        else:
                            # Fallback: try local temp files (same-machine testing)
                            tmp = tempfile.gettempdir()
                            queue_index = src_player_id - 1
                            queue_path = os.path.join(tmp, "gwent_relay_deck_queue.json")
                            try:
                                if os.path.exists(queue_path):
                                    with open(queue_path, "r", encoding="utf-8") as _qf:
                                        queue = json.loads(_qf.read())
                                    if isinstance(queue, list) and len(queue) > queue_index:
                                        candidate = queue[queue_index].strip() if queue[queue_index] else ""
                                        if candidate:
                                            deck_json = candidate
                                            log.info("%s Injected Deck from queue[%d] (%d bytes)", label, queue_index, len(deck_json))
                            except Exception as _e:
                                log.warning("%s Could not read deck queue: %s", label, _e)
                            if not deck_json:
                                deck_json = get_battle_deck_json()
                                if deck_json:
                                    log.info("%s Injected Deck from data.json (last-resort fallback)", label)
                                else:
                                    log.warning("%s No deck available from any source", label)
                        if deck_json:
                            p_params = dict(p_params)  # copy before mutating
                            p_params["Deck"] = deck_json
                    async with init_tracker['lock']:
                        init_tracker[f'name_{src_player_id}'] = p_name
                        init_tracker[f'params_{src_player_id}'] = p_params
                else:
                    log.warning("%s Failed to parse PlayerInitialized params", label)
                    async with init_tracker['lock']:
                        init_tracker[f'params_{src_player_id}'] = {}
                async with init_tracker['lock']:
                    if not init_tracker.get('init_' + label):
                        init_tracker['init_' + label] = True
                        init_tracker['count'] += 1
                    count = init_tracker['count']
                    already_sent = init_tracker.get('lobby_init_sent', False)
                if count >= 2 and not already_sent:
                    async with init_tracker['lock']:
                        if not init_tracker.get('lobby_init_sent', False):
                            init_tracker['lobby_init_sent'] = True
                            do_send = True
                        else:
                            do_send = False
                    if do_send:
                        log.info("Both PlayerInitialized received — starting lobby init sequence")
                        await _send_lobby_init_sequence(init_tracker)

            elif is_time_req(msg):
                # Reply with CurrentTimeRes instead of silently dropping
                send_time = struct.unpack_from("<d", msg, 8)[0]
                now = time.time()
                await src.send(build_current_time_res(send_time, now, now, 0))

            elif is_confirm_received(msg):
                src.confirmed(struct.unpack_from("<I", msg, 8)[0])

            else:
                # Route based on Target and TargetPlayerID fields.
                # Header: [TypeID][CommandID][Target][TargetPlayerID][BundleID x4]
                type_id = msg[0]
                cmd_id = msg[1] if len(msg) > 1 else 0
                target = msg[2] if len(msg) > 2 else 0
                target_player = msg[3] if len(msg) > 3 else 0

                # Decode game action payload for logging
                action_info = ""
                if log.isEnabledFor(logging.DEBUG) and type_id == TYPE_GAME and len(msg) > 8:
                    action_info = " | " + decode_game_action_summary(msg[8:])

                # ── Crown report from the authority client (CommandID=0xF2) ──
                # The authority client (P1/C1) sends the final per-player crowns
                # at game end. This is the AUTHORITATIVE round-count source: we
                # award crowns = rounds actually won (0/1/2) per player, and we
                # do NOT forward this message to the peer.
                if type_id == TYPE_GAME and cmd_id == CMD_RELAY_CROWNS:
                    msg_count += 1
                    log.info("%s CrownsReport received (%d bytes)", label, len(msg))
                    try:
                        # Payload at msg[8:] is [Channel byte][UTF-16LE JSON].
                        payload = msg[8:]
                        if payload:
                            crown_json = payload[1:].decode('utf-16-le', errors='replace')
                            crowns = json.loads(crown_json)
                            p1c = int(crowns.get('p1', 0))
                            p2c = int(crowns.get('p2', 0))
                            winner = int(crowns.get('winner', 0))  # 1=P1, 2=P2, 3=both
                            # clamp crowns to the best-of-3 range
                            p1c = max(0, min(2, p1c))
                            p2c = max(0, min(2, p2c))
                            async with init_tracker['lock']:
                                already = init_tracker.get('game_finish_triggered')
                                if not already:
                                    init_tracker['game_finish_triggered'] = True
                                    do_trigger = True
                                else:
                                    do_trigger = False
                            if do_trigger:
                                game_id = init_tracker.get('game_id', 0)
                                game_id_str = str(game_id)
                                p1_won, p2_won = match_winners(winner)
                                log.info("%s CrownsReport: P1=%d(won=%s) P2=%d(won=%s) game_id=%s",
                                         label, p1c, p1_won, p2c, p2_won, game_id_str)
                                # Fire as a background task so this pipe keeps
                                # draining/ACKing while the 0.5s settle delay runs.
                                asyncio.ensure_future(_fire_game_finish_from_crowns(
                                    init_tracker, game_id, game_id_str,
                                    p1c, p1_won, p2c, p2_won,
                                    *_reports(crowns)))
                            else:
                                log.info("%s CrownsReport ignored (game_finish already triggered)", label)
                    except (ValueError, IndexError, UnicodeDecodeError, KeyError) as e:
                        log.warning("%s CrownsReport parse failed: %s", label, e)
                    # Do NOT forward; fall through to send the ACK so the client
                    # does not resend this report.
                elif target == TARGET_TARGET_PLAYER and target_player == src_player_id:
                    # Authority sends this action addressed to itself (P1-targeted from C1).
                    # Already applied locally — drop it.
                    msg_count += 1
                    log.debug("%s DROP self-targeted msg#%d: %d bytes target=%d targetPlayer=%d "
                             "bundleId=%d type=0x%02x cmd=0x%02x%s",
                             label, msg_count, len(msg), target, target_player,
                             number, type_id, cmd_id, action_info)
                else:
                    # Forward to dst, stamping src_player_id
                    msg_count += 1
                    buf = bytearray(msg)
                    buf[3] = src_player_id & 0xff           # stamp sender PlayerID
                    log.debug("%s FWD msg#%d: %d bytes target=%d targetPlayer=%d "
                              "bundleId=%d type=0x%02x cmd=0x%02x%s",
                              label, msg_count, len(msg), target, target_player,
                              number, type_id, cmd_id, action_info)
                    await dst.send(bytes(buf))

                    # Track rounds completed via SwitchGameState(10) to RoundEnd(256).
                    # The authority sends ALL game actions so src_player_id is always 1;
                    # we cannot determine who passed from the pipe direction.
                    # In best-of-3 Gwent the winner always wins exactly 2 rounds.
                    if type_id == TYPE_GAME and len(msg) > 8:
                        try:
                            text2 = msg[9:].decode('utf-16-le', errors='replace')
                            parts2 = text2.split(';')
                            if len(parts2) >= 6 and int(parts2[0]) == 10:  # SwitchGameState
                                to_state = int(parts2[5])
                                if to_state == 256:  # RoundEnd
                                    prev = init_tracker.get('rounds_completed', 0)
                                    init_tracker['rounds_completed'] = prev + 1
                                    log.info("%s SwitchGameState->RoundEnd: rounds_completed=%d",
                                             label, init_tracker['rounds_completed'])
                        except (ValueError, IndexError, UnicodeDecodeError):
                            pass

                    # Detect game end: PassRound (103) where parts[3]==512 (Results flag).
                    # Format: actionId;networkId;triggers;delay  e.g. "103;84;32;512;"
                    #
                    # This is a FALLBACK only. The authoritative round/crown source
                    # is the mod's CrownsReport (CommandID=0xF2), which fires
                    # _fire_game_finish_from_crowns with the real per-player crowns.
                    # This is only a safety net for when that report never arrives.
                    if (type_id == TYPE_GAME and len(msg) > 8
                            and not init_tracker.get('game_finish_triggered')
                            and not init_tracker.get('game_finish_fallback_scheduled')):
                        try:
                            text = msg[9:].decode('utf-16-le', errors='replace')
                            parts = text.split(';')
                            is_game_over = False
                            if len(parts) >= 4 and int(parts[0]) == 103:  # PassRound
                                if int(parts[3]) == 512:  # delay field = Results
                                    is_game_over = True
                            if is_game_over:
                                async with init_tracker['lock']:
                                    if not init_tracker.get('game_finish_fallback_scheduled'):
                                        init_tracker['game_finish_fallback_scheduled'] = True
                                        do_schedule = True
                                    else:
                                        do_schedule = False
                                if do_schedule:
                                    log.info("%s PassRound->Results detected; scheduling fallback "
                                             "(awaiting CrownsReport)", label)
                                    asyncio.ensure_future(_finish_without_report(init_tracker))
                        except (ValueError, IndexError, UnicodeDecodeError):
                            pass

                # Send ConfirmReceivedMessages ACK back to src for every data message.
                # This prevents the client's ShouldResend=true logic from retransmitting
                # unACK'd game actions, which would cause duplicate processing or floods.
                await src.send(build_confirm_received(src.last, 0))
        log.info("%s closed after %d msgs", label, msg_count)
    except Exception as e:
        log.error("%s error: %s: %s", label, type(e).__name__, e)


async def _send_lobby_init_sequence(tracker: dict):
    """
    After both clients have sent PlayerInitialized, simulate server behaviour:
      1. BroadcastEvent(PlayerReady=9)                → sets State = NetworkState.Online
      2. BroadcastEvent(LobbyEnteredByOtherClient=7)  → pops any reconnect logic pause
      3. DeckPush(TypeID=0x42): own deck to self       → mod caches own deck (slot)
      4. DeckPush(TypeID=0x42): opponent deck to self  → mod caches opponent deck (slot)
      5. BroadcastEvent(LobbyInitialized=2)            → fires LobbyInitialized → game starts

    Steps 3-4 are the Problem 2 fix for cross-network multiplayer.  Each client
    receives both decks from the relay just before LobbyInitialized fires, so the
    LobbyInitialized lambda can load game.Settings.P1/P2.Deck from the in-process
    DeckCache without touching %TEMP% files.

    """
    # Grab the deck JSON collected from each player's PlayerInitialized params.
    # These were injected by the relay's pipe() handler: if the client didn't
    # include a Deck param (GOG path), the relay injected it from data.json.
    params1 = tracker.get('params_1', {})
    params2 = tracker.get('params_2', {})
    deck1_json = params1.get('Deck')  # P1's deck JSON (or None)
    deck2_json = params2.get('Deck')  # P2's deck JSON (or None)

    if not deck1_json:
        log.warning("_send_lobby_init_sequence: no deck for P1 — deck push will be skipped for P1")
    if not deck2_json:
        log.warning("_send_lobby_init_sequence: no deck for P2 — deck push will be skipped for P2")

    # Grab the PlayerInfo JSON injected from the playerinfo queue.
    info1_json = params1.get('PlayerInfo')  # P1's RelayPlayerInfo JSON (or None)
    info2_json = params2.get('PlayerInfo')  # P2's RelayPlayerInfo JSON (or None)

    if not info1_json:
        log.warning("_send_lobby_init_sequence: no PlayerInfo for P1 — info push will be skipped for P1")
    if not info2_json:
        log.warning("_send_lobby_init_sequence: no PlayerInfo for P2 — info push will be skipped for P2")

    # ── Re-write %TEMP% fallback files with correct per-player decks ──────────
    # Now that we have both players' decks, overwrite the same-deck stub that
    # was written at SetupPlayers time.  This ensures the file-based fallback
    # path in LobbyInitialized also has the correct decks.
    # (On the relay host these are the canonical files; on remote clients the
    # TypeID=0x42 push fills DeckCache directly without needing these files.)
    write_deck_files_for_dll_fallback(
        p1_deck_json=deck1_json,
        p2_deck_json=deck2_json,
    )

    # ── Send sequence to each client ──────────────────────────────────────────
    decks, infos = {1: deck1_json, 2: deck2_json}, {1: info1_json, 2: info2_json}
    for player in tracker['players']:
        # Sets State = Online
        await player.event(LOBBY_EVENT_PLAYER_READY, 0)
        # Pops any reconnect logic pause on the authority. The real server sent this when
        # the other player joined the lobby.
        await player.event(LOBBY_EVENT_LOBBY_ENTERED_BY_OTHER, 0)
        # Both decks and both PlayerInfos, the player's own ones first.
        for slot in (player.slot, player.other.slot):
            if decks[slot]:
                await player.send(build_deck_push(slot, decks[slot], 0))
        for slot in (player.slot, player.other.slot):
            if infos[slot]:
                await player.send(build_info_push(slot, infos[slot], 0))
        # Triggers the game launch. Last, so that the mod has the decks and infos by then.
        await player.event(LOBBY_EVENT_LOBBY_INITIALIZED, 0)
        log.info("Lobby init sequence -> C%d", player.slot)


async def handler(ws):
    """A new connection: the first or second player of a match, or one who is back. Who
    belongs together is in the key that server.py gave each player."""
    try:
        parsed = parse_player_authenticates(await asyncio.wait_for(recv_join(ws, "new client"), JOIN_SECONDS) or b"")
    except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
        parsed = None
    if not parsed:
        log.warning("A client connected without saying who it is")
        return
    user_id, key = match_key(parsed[2])
    user_id = user_id or parsed[1]
    match = _matches.get(key)
    player = next((p for p in match["players"] if p.user_id == user_id), None) if match else None
    log.info("%d connected for match %s", user_id, key)

    if match and match["full"].is_set():
        if player and not player.gone:
            await player.come_back(ws)
            await ws.wait_closed()
        return
    if not match or player:     # player: reconnected before the other one was there
        match = _matches[key] = {"players": [Player(ws, user_id)], "full": asyncio.Event()}
        waiting = [asyncio.ensure_future(w) for w in (match["full"].wait(), ws.wait_closed())]
        await asyncio.wait(waiting, timeout=PARTNER_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        for w in waiting:
            w.cancel()
        if match["full"].is_set():
            await ws.wait_closed()     # play() runs with the other player's connection
        elif _matches.get(key) is match:
            log.info("Nobody came to match %s", key)
            del _matches[key]
        return
    match["players"].append(Player(ws, user_id))
    match["full"].set()
    try:
        await play(*match["players"])
    finally:
        del _matches[key]


_last_game_id = 0


async def play(player1, player2):
    """A match, from the first message to the players until both have left. Player 1 is the
    authority: their game decides."""
    global _last_game_id
    _last_game_id = max(int(time.time()), _last_game_id + 1)    # server.py wants a time, and matches must differ
    init_tracker = {
        'count': 0,
        'players': (player1, player2),
        'lock': asyncio.Lock(),
        'game_id': _last_game_id,  # numeric match ID sent as GameServiceID via GameFinished
        'service_id_1': player1.user_id,
        'service_id_2': player2.user_id,
    }
    for slot, player, other in ((1, player1, player2), (2, player2, player1)):
        player.slot, player.other, player.tracker = slot, other, init_tracker
    # Deck fallback files are not written here: the mod has already written the chosen deck,
    # see _send_lobby_init_sequence().
    for player in (player1, player2):
        await player.send(build_red_bundle(command_id=CMD_SETUP_PLAYERS, bundle_id=0, payload=build_setup_players_payload(
            player.slot, {1: player1.user_id, 2: player2.user_id}, "")))

    log.info("Relay active: %d <-> %d", player1.user_id, player2.user_id)
    await asyncio.gather(pipe(player1, player2, init_tracker), pipe(player2, player1, init_tracker))
    log.info("Relay session ended")

    # Both clients disconnected. If a clean game end already fired the reward
    # trigger (CrownsReport or PassRound fallback), there is nothing to do.
    # Otherwise the session ended WITHOUT a known result (e.g. both clients
    # vanished mid-match): we deliberately do NOT grant phantom rewards here,
    # because we have no per-player serviceId or crown counts and would otherwise
    # write a bogus 2-crown win to the default data file. Just log it.
    if init_tracker.get('lobby_init_sent') and not init_tracker.get('game_finish_triggered'):
        game_id = init_tracker.get('game_id', 0)
        log.warning("Relay session ended with NO game-finish trigger "
                    "(no CrownsReport, no PassRound->Results) game_id=%d — "
                    "skipping reward grant (unknown result)", game_id)



async def _log_handshake(*args):
    """DIAGNOSTIC (additive, behavior-neutral): log the raw incoming WebSocket
    upgrade request so we can see WHY the websockets library 400s the game's
    handshake under wine (works on Windows, intermittently fails under wine —
    same server/library, so the difference is in the bytes the wine client
    sends). Returns None so the normal handshake proceeds unchanged.

    websockets changed the process_request signature across versions:
      * v10:        (path: str, request_headers: Headers)
      * v11/v12/v13:(connection, request)  where request has .path/.headers
    We accept *args and introspect to stay version-agnostic.
    """
    try:
        path = None
        headers = None
        if len(args) == 2:
            a, b = args
            # New API: (connection, request)
            if hasattr(b, "headers"):
                path = getattr(b, "path", None)
                headers = b.headers
            else:
                # Old API: (path, request_headers)
                path = a
                headers = b
        if headers is not None:
            try:
                hdr_items = headers.raw_items() if hasattr(headers, "raw_items") else list(headers.items())
            except Exception:
                hdr_items = list(headers.items()) if hasattr(headers, "items") else []
            log.info("[HANDSHAKE] path=%r from request", path)
            for k, v in hdr_items:
                log.info("[HANDSHAKE]   %s: %s", k, v)
        else:
            log.info("[HANDSHAKE] (could not introspect request; args=%d)", len(args))
    except Exception as e:
        log.warning("[HANDSHAKE] logging failed: %s", e)
    return None  # proceed with the normal handshake


async def main():
    log.info("Gwent relay+server starting on ws://%s:%d", HOST, PORT)

    # Clear any deck/playerinfo queues left over from a previous run so clients
    # that queue after the relay starts always write fresh entries at indices 0 and 1.
    for _qname in ("gwent_relay_deck_queue.json", "gwent_relay_playerinfo_queue.json"):
        _qp = os.path.join(tempfile.gettempdir(), _qname)
        try:
            if os.path.exists(_qp):
                os.remove(_qp)
                log.info("Cleared stale queue: %s", _qp)
        except Exception as _e:
            log.warning("Could not clear queue %s: %s", _qname, _e)

    deck_json = get_battle_deck_json()
    if deck_json:
        log.info("Deck pre-loaded (%d bytes)", len(deck_json))
    else:
        log.warning("No deck loaded from data.json -- games will have empty decks")
    async with serve(handler, HOST, PORT, ping_interval=None,
                     process_request=_log_handshake):
        log.info("Ready")
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
