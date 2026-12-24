#!/usr/bin/env python3
"""
Gwent open beta launcher for Windows, and for Linux in Proton or Wine.

  - First start: find Gwent, create an account or sign in to one.
  - "Play": bring the mod up to date, save the login for it, start the game.
  - "Host": run a private server on this PC (host.py).
  - The launcher updates itself (updater.py), unless the player doesn't want that.

The mod connects the game to the server by itself (DirectConnect.cs), so nothing here touches
the network settings, certificates or services of the PC. Everything that is changed is in
game_setup.py and, for hosting, one firewall rule in host.py. Only those may need administrator
rights, and they ask for them when they do.

A page is a method page_<name>. To add one, write it and add it to PAGES.
"""

import ctypes
import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
import traceback
import urllib.error
import urllib.request
import webbrowser

import game_setup
import host
import report
import tray
import ui
import updater
from game_setup import validate_gwent_install

VERSION = "2.0.1"
SERVER_PORT = 8448      # DIRECT_PORT in server.py
THIS_PC = host.THIS_PC
TITLE = "Gwent Open Beta"
WIDTH, HEIGHT = 600, 440
LEFT, COLUMN, RIGHT = 24, 124, WIDTH - 24       # where labels and controls begin, and where the page ends
BOTTOM = HEIGHT - 72                            # above it is the page, below it what is going on
PAGES = (("play", "Play"), ("host", "Host"), ("settings", "Settings"))
ONLINE_REFRESH, IN_BACKGROUND = 15, 30          # seconds
UPDATE_CHECK = 1800         # seconds, while the launcher stays open
QUIET = 600                 # seconds before the same player is announced again
MODES = {"quick": "casual", "ranked": "ranked", "pro_ladder": "ranked", "arena": "arena"}


def _community_server():
    """The address built into this launcher (see release.py), or "" if there is none."""
    address = os.environ.get("GWENT_SERVER_HOST", "")
    if not address:
        try:
            with open(os.path.join(game_setup.BUNDLE_DIR, "server_host.txt"), encoding="utf-8") as f:
                address = f.readline()
        except OSError:
            pass
    address = address.strip()
    return "" if address.startswith("#") or address == THIS_PC else address


COMMUNITY = _community_server()

# LocalLow has no environment variable of its own. The launcher keeps nothing next to itself,
# so it can be started from anywhere.
DATA_DIR = os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"), "AppData", "LocalLow",
                        "CDProjektRED", "Gwent", "Gwent Beta Launcher")
CONFIG_FILE = os.path.join(DATA_DIR, "gwent_launcher.json")
LOG_FILE = os.path.join(DATA_DIR, "launcher.log")
# Read by the mod (DirectConnect.cs)
LOGIN_FILE = os.path.join(os.path.dirname(DATA_DIR), "Gwent Beta Restoration", "login.json")

GWENT_FOLDERS = [drive + ":" + folder + "Gwent The Witcher Card Game" for drive in "CDEFG" for folder in (
    "\\Program Files (x86)\\GOG Galaxy\\Games\\", "\\Program Files\\GOG Galaxy\\Games\\", "\\GOG Galaxy\\Games\\",
    "\\GOG Games\\", "\\Games\\", "\\Program Files (x86)\\", "\\Program Files\\", "\\")]


# ---------------------------------------------------------------------------
# Settings, accounts and server (no window)
# ---------------------------------------------------------------------------
def load_config():
    """{"gwent_path", "server_ip", "username", "user_id", "code", "accounts": {server: [account, ...]},
     "auto_update", "tell_searching", "background"}
    server_ip, username and user_id are what launchers up to v1.0.3 use: the server and the account in
    use. That account is also the first one in "accounts" of its server."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    if "user_id" in cfg and "server_ip" in cfg:
        use_account(cfg, {k: cfg[k] for k in ("username", "user_id", "code") if k in cfg})
    return cfg


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def accounts(cfg):
    """The accounts on the server in use that this launcher knows, the last one used first."""
    return cfg.get("accounts", {}).get(cfg.get("server_ip"), [])


def use_account(cfg, account):
    """account: {"username", "user_id", "code"}; older servers have no codes."""
    cfg.pop("code", None)
    cfg.update(account)
    others = [a for a in accounts(cfg) if a["user_id"] != account["user_id"]]
    cfg.setdefault("accounts", {})[cfg["server_ip"]] = [account, *others]


def use_server(cfg, server):
    """Switch to a server and the account there. False if there is none yet."""
    cfg["server_ip"] = server
    for key in ("user_id", "username", "code"):
        cfg.pop(key, None)
    if accounts(cfg):
        use_account(cfg, accounts(cfg)[0])
    return "user_id" in cfg


def server_name(server):
    return {COMMUNITY: "the community server", THIS_PC: "your own server"}.get(server, server)


def server_data(cfg):
    """Where the server of this PC keeps its accounts. The older GwentServerHost.exe had them in a
    folder "data" next to itself; they are used if this launcher is put there."""
    older = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "data")
    if os.path.isfile(os.path.join(older, "gwent.db")):
        return older
    return os.path.join(os.path.dirname(DATA_DIR), "Gwent Beta Server")


def shorten(path):
    drive, folder = os.path.splitdrive(path)[0], os.path.basename(path)
    return path if len(path) <= 68 else os.path.join(drive + os.sep, "...", folder)


def find_gwent():
    return next((path for path in GWENT_FOLDERS if validate_gwent_install(path)), None)


def write_login(cfg):
    login = {"server": cfg["server_ip"], "username": cfg["username"], "user_id": str(cfg["user_id"])}
    for key in ("code", "ai_opponents"):    # the second was chosen in an older launcher; now it is a setting in the game
        if key in cfg:
            login[key] = cfg[key]
    os.makedirs(os.path.dirname(LOGIN_FILE), exist_ok=True)
    with open(LOGIN_FILE, "w", encoding="utf-8") as f:
        json.dump(login, f, indent=2)


def log(text):
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 200_000:
        os.replace(LOG_FILE, LOG_FILE + ".old")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")


class ServerError(Exception):
    """A message for the player. refused: it is the server's answer, not a missing one. busy: it has too
    much to do right now."""
    refused = busy = False


def ask_server(server, path, body=None):
    """GET, or POST a JSON body. Returns the JSON answer or raises ServerError. What the server
    writes into "error" is shown to the player as it is."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"http://{server}:{SERVER_PORT}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            message = json.loads(e.read())["error"]
        except Exception:
            message = f"The server answered with error {e.code}"
        error = ServerError(message[:1].upper() + message[1:])
        error.busy = e.code == 503
        error.refused = not error.busy
        raise error from None
    except (OSError, ValueError):
        raise ServerError("No answer from the server. It's offline, or your connection has a problem. "
                          "If others can play, restart your router.") from None


def _account(answer):
    return {"username": answer["username"], "user_id": answer["id"], **({"code": answer["code"]} if "code" in answer else {})}


def register_user(server, username, full_collection):
    return _account(ask_server(server, "/register", {"username": username, "full_collection": full_collection}))


def login_user(server, secret):
    """secret: the sign-in code, or the user ID if the account was only used with launchers up to v1.0.3."""
    secret = str(secret)
    return _account(ask_server(server, "/login", {"id" if secret.isdigit() else "code": secret, "launcher": VERSION}))


def describe_online(players, searching=(), count=0):
    """The title of the list of players and (name, what they do) for each. searching also has those
    who don't want to be seen, without a name. count: how many there are, if players has only some."""
    unseen = [{"name": "Someone", "status": "searching:" + p["type"]} for p in searching if not p["name"]]
    players, count = players + unseen, max(count, len(players)) + len(unseen)
    if not players:
        return "Nobody is playing right now.", []
    lines = []
    for p in players:
        kind, _, mode = p["status"].partition(":")
        lines.append((p["name"], {"menus": "in the menus", "playing": "playing"}.get(kind)
                      or "looking for a match (%s)" % MODES.get(mode, mode)))
    return "1 player online" if count == 1 else "%d players online" % count, lines


def start_game(gwent):
    """The finished program unpacks its libraries into a folder of its own, and Windows hands that
    folder down to everything it starts. The game must find its own libraries instead."""
    kernel32 = ctypes.windll.kernel32
    kernel32.SetDllDirectoryW(None)
    try:
        return subprocess.Popen([os.path.join(gwent, "Gwent.exe")], cwd=gwent)
    finally:
        if hasattr(sys, "_MEIPASS"):
            kernel32.SetDllDirectoryW(sys._MEIPASS)


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------
class Launcher(tk.Tk):
    def __init__(self, hidden=False):
        super().__init__()
        self.withdraw()
        self.title(TITLE)
        self.iconbitmap(default=ui.resource("launcher.ico"))
        self.resizable(False, False)
        self.canvas = c = ui.Canvas(self, WIDTH, HEIGHT)
        c.pack()
        self.geometry("+%d+%d" % ((self.winfo_screenwidth() - c.px(WIDTH)) // 2,
                                  max(0, (self.winfo_screenheight() - c.px(HEIGHT)) // 2 - 40)))
        self.cfg = load_config()
        self.server = host.Server()     # of this PC
        self.page = None
        self.busy = None                # what is going on: "setup", "game", "update" or None
        self.status = ("", ui.DIM)
        self.trouble = False            # the status is an error, not just a hint
        self.progress = None
        self.online = None              # the last answer of the server: {"players", "searching"}, or an error text
        self.announced = {}             # who was looking for a match, and when that was last seen
        self.newer = None               # a newer version, if there is one
        self.failed = None              # the version that could not be installed
        self._calls = queue.Queue()
        self._run_calls()
        self.tray = tray.Tray(CONFIG_FILE, ui.resource("launcher.ico"), TITLE, lambda: self.in_window(self.come_forward),
                              lambda: self.in_window(self.quit_launcher))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.show("play" if "user_id" in self.cfg and self.cfg.get("gwent_path") else "setup")
        ui.dark_title_bar(self)
        if not hidden:
            self.deiconify()
        elif not (self.cfg.get("background") and self.tray.show()):
            self.iconify()
        self.after(100, self.look_for_update)
        self.after(200, self.refresh_online)

    # ---- work in the background
    def in_window(self, function, *args):
        """Call function(*args) in the window's thread. For background threads, which must not
        touch the window themselves."""
        self._calls.put((function, args))

    def _run_calls(self):
        self.after(50, self._run_calls)
        while not self._calls.empty():
            function, args = self._calls.get()
            function(*args)

    def in_background(self, work, done):
        """Run work() in a thread, then done(result, error) in the window. error is a message for
        the player, or None."""
        def thread():
            result = error = None
            try:
                result = work()
            except Exception as e:
                error = str(e) or repr(e)
                if not isinstance(e, ServerError):
                    log(traceback.format_exc())
            self.in_window(done, result, error)
        threading.Thread(target=thread, daemon=True).start()

    def begin(self, what, text):
        """Something is going on; its buttons can't be used until say() is called with busy=None."""
        self.busy = what
        self.say(text, busy=what)

    def say(self, text, color=ui.DIM, part=None, busy=False):
        """Show what is going on, below the page."""
        if text and text != self.status[0]:
            log(text)
        self.status, self.progress, self.trouble = (text, color), part, False
        if busy is not False:
            self.busy = busy
        self.draw_status()

    def fail(self, error, busy=False):
        """Something went wrong. The player can copy a report about it."""
        self.say(error, ui.RED, busy=busy)
        self.trouble = True
        self.draw_status()

    def say_from_thread(self, text):
        self.in_window(self.say, text)

    def show_download(self, done, total):
        self.in_window(self.say, self.status[0], ui.DIM, done / total if total else None)

    def report_callback_exception(self, *error):
        """tkinter would print it, but the finished program has nowhere to print to."""
        log("".join(traceback.format_exception(*error)))

    # ---- pages
    def show(self, page, *more):
        self.page = page
        c = self.canvas
        c.new_page()
        x = LEFT
        for name, text in PAGES if page != "setup" else ():
            x = ui.Tab(c, x, 10, text, name == page, lambda n=name: self.show(n)).right + 22
        newer = ui.Link(c, RIGHT, 26, "", lambda: self.install_update(asked=True), anchor="e")
        c.line(44)
        c.line(BOTTOM)
        bar = ui.Progress(c, BOTTOM)
        status = c.text(LEFT, 0, "", anchor="w", width=380 if page in ("play", "setup") else RIGHT - LEFT)
        copy = ui.Link(c, LEFT, HEIGHT - 26, "Copy report", self.copy_report)
        self.draw_online = lambda: None
        self.idle_text = ""
        draw_page = getattr(self, "page_" + page)(*more)

        def draw_status():
            text, color = self.status
            c.itemconfig(status, text=text or self.idle_text, fill=color)
            c.coords(status, c.px(LEFT), c.px((BOTTOM + HEIGHT) / 2 - (10 if self.trouble else 0)))
            copy.show(self.trouble)
            bar.set(self.progress)
            newer.set_text("Install version " + self.newer_version() if self.newer and self.busy != "update" else "")
            draw_page()
        self.draw_status = draw_status
        draw_status()
        self.draw_online()

    def page_play(self):
        c = self.canvas
        self.idle_text = "%s on %s" % (self.cfg["username"], server_name(self.cfg["server_ip"]))
        title = c.text(LEFT, 60, "", width=RIGHT - LEFT)
        rows = (BOTTOM - 100) // 24

        def draw_online():
            c.delete("players")
            if not isinstance(self.online, dict):
                return c.itemconfig(title, text=self.online or "", fill=ui.DIM)
            count = self.online.get("count", 0)
            heading, lines = describe_online(self.online["players"], self.online.get("searching", ()), count)
            c.itemconfig(title, text=heading, fill=ui.DIM)
            if len(lines) > rows:
                lines = lines[:rows - 1] + [("and %d more" % (max(count, len(lines)) - rows + 1), "")]
            for i, (name, doing) in enumerate(lines):
                c.text(LEFT, 90 + 24 * i, name, tag="players")
                c.text(LEFT + 200, 90 + 24 * i, doing, ui.TEXT if doing.startswith("looking") else ui.DIM, tag="players")
        self.draw_online = draw_online

        button = ui.Button(c, RIGHT - 130, BOTTOM + 15, 130, 42, "Play", self.play, main=True)

        def draw():
            button.enable(self.busy is None)
            button.set_text({None: "Play", "game": "Playing", "update": "Updating"}.get(self.busy, "Wait"))
        return draw

    def server_choice(self, y, use=None):
        """The controls to choose a server. Returns a function that tells its address, or calls
        use(address) as soon as one is chosen."""
        c, now = self.canvas, self.cfg.get("server_ip", COMMUNITY or THIS_PC)
        c.text(LEFT, y + 10, "Server", ui.DIM, anchor="w")
        options = [(COMMUNITY, "Community")] * bool(COMMUNITY) + [(THIS_PC, "This PC"), ("", "Other")]
        known = now in dict(options)

        def chosen(value):
            for control in other:
                control.show(not value)
            if use and value and value != now:
                use(value)
        choice = ui.Choice(c, COLUMN, y, options, now if known else "", chosen)
        x, end = choice.right + 14, RIGHT - 58 * bool(use)
        address = ui.Field(c, x, y - 5, end - x, "" if known else now, lambda: use and address.get() and use(address.get()))
        other = [address] + ([ui.Button(c, RIGHT - 50, y - 5, 50, 30, "Use", address.press)] if use else [])
        chosen(choice.value)
        return lambda: choice.value or address.get()

    def page_setup(self, selected=None):
        """The first start, or another account."""
        c, first = self.canvas, not (self.cfg.get("accounts") and self.cfg.get("gwent_path"))
        c.text(LEFT, 26, "Setup" if first else "Account on " + server_name(self.cfg["server_ip"]),
               size=14, anchor="w")
        y = 66
        if first:
            c.text(LEFT, y + 15, "Game folder", ui.DIM, anchor="w")
            path = ui.Field(c, COLUMN, y, RIGHT - 88 - COLUMN, self.cfg.get("gwent_path") or find_gwent() or "")
            ui.Button(c, RIGHT - 80, y, 80, 30, "Browse", lambda: self.ask_folder(path.set))
            c.text(COLUMN, y + 36, "The one with Gwent.exe, version 0.9.24.3. The game itself is not included.", ui.DIM, 12)
            chosen = self.server_choice(y + 76)
            y += 120

        c.text(LEFT, y + 10, "Account", ui.DIM, anchor="w")
        known = {a["user_id"]: a for a in accounts(self.cfg)[:4] if first or a["user_id"] != self.cfg.get("user_id")}
        options = [(user_id, a["username"]) for user_id, a in known.items()] + [("new", "New"), ("old", "I have one")]
        kind = ui.Choice(c, COLUMN, y, options, selected or options[0][0], lambda value: draw_kind())
        label = c.text(LEFT, y + 47, "", ui.DIM, anchor="w")
        field = ui.Field(c, COLUMN, y + 32, 240, "", lambda: go())
        everything = ui.Check(c, COLUMN, y + 74, "Start with all cards, ready-made decks and plenty of ore", True)
        note = c.text(COLUMN, y + 68, "It is in the settings of your other launcher. Older ones show a user ID instead.", ui.DIM, 12)

        def draw_kind():
            c.itemconfig(label, text={"new": "Name", "old": "Sign-in code"}.get(kind.value, ""))
            field.show(kind.value in ("new", "old"))
            everything.show(kind.value == "new")
            c.itemconfig(note, state="normal" if kind.value == "old" else "hidden")
        draw_kind()

        def go():
            if self.busy:
                return
            gwent = path.get() if first else self.cfg["gwent_path"]
            server = chosen() if first else self.cfg["server_ip"]
            if not validate_gwent_install(gwent):
                return self.say("Choose the folder of your own Gwent 0.9.24.3, the one with Gwent.exe.", ui.RED)
            if not server:
                return self.say("Enter the address of the server.", ui.RED)
            if kind.value in ("new", "old") and not field.get():
                return self.say("Enter a name." if kind.value == "new" else "Enter your sign-in code.", ui.RED)
            name = secret = field.get()
            if kind.value == "new":
                return self.sign_in(gwent, server, lambda: register_user(server, name, everything.value))
            if kind.value in known:
                secret = known[kind.value].get("code", kind.value)
            self.sign_in(gwent, server, lambda: login_user(server, secret))
        button = ui.Button(c, RIGHT - 130, BOTTOM + 15, 130, 42, "Install" if first else "Continue", go, main=True)
        if not first:
            ui.Link(c, RIGHT, 26, "Back", self.back_from_setup, anchor="e")
        return lambda: button.enable(self.busy is None)

    def page_host(self):
        c, data, running = self.canvas, server_data(self.cfg), self.server.running
        c.text(LEFT, 60, "Your server is running." if running else "Your server is off.", size=15)
        c.text(LEFT, 84, "Friends can join while the launcher is running.", ui.DIM)
        button = ui.Button(c, RIGHT - 90, 62, 90, 32, "Stop" if running else "Start", self.stop_server if running else self.start_server)

        address = host.network_address()
        c.text(LEFT, 128, "Address", ui.DIM)
        shown = c.text(COLUMN, 128, address)
        ui.Link(c, c.right_of(shown) + 12, 128, "Copy", lambda: self.copy(address, "Address copied."))
        c.text(COLUMN, 150, "Friends in your home network enter it under Settings, Server, Other. For friends elsewhere, forward "
                            "the TCP ports 7777, 8445, 8447 and 8448 in your router to this PC and give them your public address.",
               ui.DIM, 12, width=RIGHT - COLUMN)
        c.text(LEFT, 210, "Firewall", ui.DIM)
        note = c.text(COLUMN, 210, "")
        firewall = ui.Link(c, COLUMN, 210, "", self.open_firewall)

        settings = host.load_settings(data)
        c.text(LEFT, 258, "AI matches", ui.DIM, anchor="w")
        ui.Check(c, COLUMN, 248, "count for the rank", settings.get("ranked_ai", True), lambda v: host.save_setting(data, "ranked_ai", v))
        c.text(LEFT, 290, "Midwinter Hunt", ui.DIM, anchor="w")
        ui.Choice(c, COLUMN, 280, [("season", "In winter"), ("always", "All year"), ("off", "Never")],
                  settings.get("holiday", "season"), lambda v: host.save_setting(data, "holiday", v))
        folder = ui.Link(c, LEFT, 330, "Open server folder", lambda: (os.makedirs(data, exist_ok=True), os.startfile(data)))
        if running and self.cfg.get("server_ip") != THIS_PC:
            ui.Link(c, folder.right + 22, 330, "Play on this server", lambda: self.switch_server(THIS_PC))

        def draw_firewall(is_open, _error):
            if firewall in c.controls:      # still on this page
                c.itemconfig(note, text={True: "Friends can connect.", False: "Windows may still block friends.",
                                         None: "If Linux blocks friends, open the ports above."}[is_open])
                if is_open is False:
                    c.coords(firewall.label, c.px(c.right_of(note) + 12), c.px(210))
                    firewall.set_text("Let them in")
        self.in_background(host.firewall_open, draw_firewall)
        return lambda: button.enable(self.busy in (None, "game"))

    def page_settings(self):
        c, cfg = self.canvas, self.cfg
        c.text(LEFT, 75, "Name", ui.DIM, anchor="w")
        name = ui.Field(c, COLUMN, 60, 200, cfg["username"], lambda: self.rename(name.get()))
        ui.Button(c, COLUMN + 208, 60, 80, 30, "Change", lambda: self.rename(name.get()))
        self.server_choice(106, self.switch_server)
        c.text(LEFT, 152, "Game folder", ui.DIM, anchor="w")
        c.text(COLUMN, 152, shorten(cfg.get("gwent_path", "")), anchor="w")
        other = ui.Link(c, COLUMN, 166, "Change", lambda: self.ask_folder(self.change_folder))
        repair = ui.Link(c, other.right + 16, 166, "Check and repair", self.repair)

        visible = ui.Check(c, LEFT, 204, "Show others when I'm online", True, self.change_visibility)
        for i, (key, default, text) in enumerate((
                ("tell_searching", True, "Tell me when someone is looking for a match"),
                ("background", False, "Keep running in the background when I close this window"),
                ("auto_update", True, "Install updates automatically (recommended)"))):
            ui.Check(c, LEFT, 230 + 26 * i, text, cfg.get(key, default), lambda v, k=key: self.change_setting(k, v))

        x = LEFT
        for text, command in (("Copy sign-in code", self.copy_code), ("Use another account", lambda: self.show("setup")),
                              ("Copy report", self.copy_report), ("Version " + VERSION, lambda: webbrowser.open(updater.RELEASES))):
            x = ui.Link(c, x, 332, text, command).right + 22

        # The game's settings have the same switch, so ask the server.
        self.in_background(lambda: ask_server(cfg["server_ip"], "/online/visibility", self.me())["visible"],
                           lambda v, error: error or visible in c.controls and visible.set(v))
        return lambda: repair.enable(self.busy is None)

    # ---- account and server
    def me(self, **more):
        return {"username": self.cfg["username"], "id": self.cfg["user_id"], "code": self.cfg.get("code"), **more}

    def in_line(self, get_account):
        """Runs get_account(), again and again while the server is too busy. Runs in a thread."""
        for _ in range(100):
            try:
                return get_account()
            except ServerError as e:
                if not e.busy:
                    raise
            self.say_from_thread("Very many players want to play right now. You're in line, this can take a few minutes...")
            time.sleep(random.uniform(10, 25))
        return get_account()

    def sign_in(self, gwent, server, get_account):
        def work():
            self.prepare_game(gwent)
            if server == THIS_PC:
                self.start_own_server(gwent)
            self.say_from_thread("Contacting the server...")
            return self.in_line(get_account)

        def done(account, error):
            if error:
                return self.fail(error, busy=None)
            self.cfg.update(gwent_path=gwent, server_ip=server)
            use_account(self.cfg, account)
            save_config(self.cfg)
            self.online = None
            self.say("", busy=None)
            self.show("play")
            self.refresh_online(again=False)
        self.begin("setup", "Getting ready...")
        self.in_background(work, done)

    def switch_server(self, server):
        known = use_server(self.cfg, server)
        if known:
            save_config(self.cfg)
        self.online = None
        self.say("" if known else "You have no account on this server yet.")
        self.show("play" if known else "setup")
        self.refresh_online(again=False)

    def back_from_setup(self):
        self.cfg = load_config()
        self.say("")
        self.show("play")

    def rename(self, name):
        if not name or name == self.cfg["username"]:
            return

        def done(answer, error):
            if error:
                return self.fail(error)
            use_account(self.cfg, dict(accounts(self.cfg)[0], username=answer["username"]))
            save_config(self.cfg)
            self.show("settings")
            self.say("Your name is now %s." % answer["username"])
        self.in_background(lambda: ask_server(self.cfg["server_ip"], "/change_username",
                                              {"user_id": self.cfg["user_id"], "code": self.cfg.get("code"), "new_username": name}), done)

    def change_visibility(self, visible):
        self.in_background(lambda: ask_server(self.cfg["server_ip"], "/online/visibility", self.me(visible=visible)),
                           lambda _answer, error: error and self.fail(error))

    def change_setting(self, key, value):
        self.cfg[key] = value
        save_config(self.cfg)
        if key == "auto_update":
            self.install_update()

    def copy(self, text, message):
        self.clipboard_clear()
        self.clipboard_append(str(text))
        self.say(message)

    def copy_code(self):
        """An account from an older launcher gets its code when it signs in here for the first time."""
        def done(account, error):
            if error:
                return self.fail(error)
            use_account(self.cfg, account)
            save_config(self.cfg)
            self.copy(account.get("code", account["user_id"]), "Copied. You only need it to sign in on another PC. Keep it to yourself.")
        self.in_background(self.sign_in_again, done)

    def sign_in_again(self):
        """Runs in a thread."""
        return login_user(self.cfg["server_ip"], self.cfg.get("code", self.cfg["user_id"]))

    def copy_report(self):
        cfg = dict(self.cfg)

        def work():
            try:
                ask_server(cfg["server_ip"], "/online")
                state = "answers"
            except (ServerError, KeyError) as e:
                state = "doesn't answer: %r" % e
            return report.make(cfg, VERSION, LOG_FILE, os.path.join(server_data(cfg), "server.log"), state)
        self.in_background(work, lambda text, error: self.copy(text or error, "Report copied. Paste it into a message to whoever helps you."))

    # ---- who is online
    def refresh_online(self, again=True):
        """Ask the server in use who is online, for the list and to tell the player about matches."""
        hidden = self.state() != "normal"
        if again:
            self.after((IN_BACKGROUND if hidden else ONLINE_REFRESH) * 1000, self.refresh_online)
        if "user_id" not in self.cfg or hidden and (self.busy == "game" or not self.cfg.get("tell_searching", True)):
            return
        server = self.cfg["server_ip"]

        def done(answer, error):
            if self.cfg.get("server_ip") == server:
                self.online = error or answer
                self.draw_online()
                if answer:
                    self.tell_searching(answer.get("searching", []))
        self.in_background(lambda: ask_server(server, "/online?first=20"), done)

    def tell_searching(self, searching):
        now, news = time.monotonic(), []
        for player in searching:
            who = player["name"], player["type"]
            if now - self.announced.get(who, -QUIET) >= QUIET and player["name"] != self.cfg.get("username"):
                news.append("%s is looking for a match (%s)." % (player["name"] or "Someone", MODES.get(player["type"], player["type"])))
            self.announced[who] = now
        if news and self.cfg.get("tell_searching", True) and self.busy != "game" and self.focus_displayof() is None:
            self.tray.tell("\n".join(news))
            if self.state() != "withdrawn":
                self.after(30_000, self.hide_icon)

    def hide_icon(self):
        """It is only needed for a message, or to get the window back."""
        if self.state() != "withdrawn":
            self.tray.hide()

    # ---- the game
    def prepare_game(self, gwent):
        """Bring the game folder up to date. Asks for administrator rights only if something has to
        be changed that needs them. Runs in a thread."""
        steps, admin = game_setup.todo(gwent)
        if not steps:
            return
        if admin:
            self.say_from_thread("Windows will ask for permission: " + "; ".join(steps) + ".")
            game_setup.run_as_admin("--setup", gwent)
        else:
            game_setup.run(gwent, self.say_from_thread, self.show_download)

    def play(self):
        gwent = self.cfg.get("gwent_path", "")
        if not validate_gwent_install(gwent):
            return self.fail("Gwent.exe was not found. Choose its folder in the settings.")

        def work():
            self.prepare_game(gwent)
            if self.cfg["server_ip"] == THIS_PC:
                self.start_own_server(gwent)
            self.say_from_thread("Contacting the server...")
            try:
                use_account(self.cfg, self.in_line(self.sign_in_again))
            except ServerError as e:
                if e.refused:
                    return str(e)
                raise
            save_config(self.cfg)
            write_login(self.cfg)
            game = start_game(gwent)
            self.say_from_thread("Gwent is running.")
            self.in_window(self.iconify)
            log("Gwent ended with code %d" % game.wait())

        def done(refused, error):
            self.come_forward()
            if refused:     # the player may have the right code
                self.show("setup", "old")
            if refused or error:
                return self.fail(refused or error, busy=None)
            self.say("", busy=None)
            self.install_update()
        self.begin("game", "Getting ready...")
        self.in_background(work, done)

    def ask_folder(self, chosen):
        # On Linux it would start at the root of all files. Newer versions of Wine rename HOME.
        home = game_setup.in_wine() and (os.environ.get("WINE_HOST_HOME") or os.environ.get("HOME"))
        folder = filedialog.askdirectory(title="Folder with Gwent.exe", initialdir="Z:" + home if home else None)
        if folder:
            chosen(os.path.normpath(folder))

    def change_folder(self, folder):
        if not validate_gwent_install(folder):
            return self.say("There is no Gwent.exe in this folder.", ui.RED)
        self.cfg["gwent_path"] = folder
        save_config(self.cfg)
        self.show("settings")

    def repair(self):
        def done(_result, error):
            self.fail(error, busy=None) if error else self.say("Everything is in place.", busy=None)
        self.begin("setup", "Checking...")
        self.in_background(lambda: self.prepare_game(self.cfg["gwent_path"]), done)

    # ---- hosting
    def start_own_server(self, gwent):
        """Runs in a thread."""
        if not self.server.running and not self.server.answers():
            self.say_from_thread("Starting your server...")
            self.server.start(gwent, server_data(self.cfg))
            self.in_window(self.watch_server)

    def start_server(self):
        before, self.busy = self.busy, "setup"

        def work():
            if self.server.answers():       # to play on it is fine, but this page can't control it
                raise RuntimeError("Another program is already running a server on this PC, maybe the older host program. "
                                   "Close it first.")
            self.start_own_server(self.cfg["gwent_path"])

        def done(_result, error):
            self.fail(error, busy=before) if error else self.say("", busy=before)
            if self.page == "host":
                self.show("host")
        self.say("Starting your server...")
        self.in_background(work, done)

    def stop_server(self):
        self.server.stop()
        self.say("")
        self.show(self.page)

    def watch_server(self):
        part = self.server.ended()
        if part:
            self.server.stop()
            self.fail(f"Your server stopped by itself ({part}).")
            if self.page == "host":
                self.show("host")
        elif self.server.running:
            self.after(2000, self.watch_server)

    def may_stop_server(self):
        return not self.server.running or messagebox.askokcancel(TITLE, "This stops your server.", parent=self)

    def open_firewall(self):
        def done(_result, error):
            self.fail(error) if error else self.say("")
            if self.page == "host":
                self.show("host")
        self.in_background(lambda: game_setup.run_as_admin("--firewall"), done)

    # ---- updates of the launcher
    def look_for_update(self):
        self.after(UPDATE_CHECK * 1000, self.look_for_update)
        if not getattr(sys, "frozen", False):
            return

        def work():
            updater.remove_old()
            return updater.find_update(VERSION, "%s:%d" % (COMMUNITY, SERVER_PORT) if COMMUNITY else None)

        def done(update, _error):
            self.newer = update
            self.draw_status()
            self.install_update()
        self.in_background(work, done)

    def newer_version(self):
        return ".".join(map(str, self.newer["version"]))

    def install_update(self, asked=False):
        """When the player asks for it. Otherwise only if they didn't turn that off, and as soon as
        nothing would be interrupted by it."""
        if not self.newer or self.busy:
            return
        if asked and not self.may_stop_server():
            return
        if not asked and (self.server.running or self.newer["version"] == self.failed or not self.cfg.get("auto_update", True)):
            return
        if not game_setup.is_writable(os.path.dirname(sys.executable)):
            return self.say(f"Version {self.newer_version()} is out, but this folder is protected. Move the launcher to another "
                            "folder, or download it again.", ui.RED)

        def done(_result, error):
            if not error:
                return self.quit_launcher(sure=True)    # the new version is running
            self.failed = self.newer["version"]         # not again by itself before the next start
            self.fail(error, busy=None)
        hidden = self.state() != "normal"
        self.begin("update", f"Installing version {self.newer_version()} of the launcher...")
        self.in_background(lambda: updater.install(self.newer, sys.executable, self.show_download, hidden), done)

    # ---- the window comes and goes
    def come_forward(self):
        self.deiconify()
        self.lift()
        self.focus_force()
        self.tray.hide()

    def close(self):
        if self.cfg.get("background") and self.tray.show():
            return self.withdraw()
        self.quit_launcher()

    def quit_launcher(self, sure=False):
        if sure or self.may_stop_server():
            self.server.stop()
            self.tray.close()
            self.destroy()


def main():
    args = sys.argv[1:]
    if args[:1] == ["--role"]:
        host.run_role(args[1], args[2])
    elif args[:1] == ["--setup"]:
        game_setup.report_to(args[2], game_setup.set_up, args[1])
    elif args[:1] == ["--firewall"]:
        game_setup.report_to(args[1], host.open_firewall)
    elif "--updated" in args or not tray.bring_forward(CONFIG_FILE):     # the version before may still be closing
        ui.sharp_on_scaled_screens()
        log("Launcher %s started %s" % (VERSION, " ".join(args)))
        app = Launcher(hidden="--hidden" in args)
        if "--updated" in args:
            app.say("Updated to version %s." % VERSION)
            app.after(500, updater.confirm_started)
        app.mainloop()


if __name__ == "__main__":
    main()
