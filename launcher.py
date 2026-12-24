#!/usr/bin/env python3
"""
Gwent open beta launcher for Windows, and for Linux in Proton or Wine.

  - First start: find Gwent, create an account or sign in to one.
  - "Play": bring the mod up to date, save the login for it, start the game.
  - "Host": run a private server on this PC (host.py).
  - The launcher updates itself (updater.py).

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
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog
import urllib.error
import urllib.request
import webbrowser

import game_setup
import host
import ui
import updater
from game_setup import validate_gwent_install

VERSION = "2.0.0"
SERVER_PORT = 8448      # DIRECT_PORT in server.py
THIS_PC = host.THIS_PC
PROJECT = updater.RELEASES.rsplit("/", 1)[0]
WIDTH, HEIGHT = 1060, 680
PAGES = (("play", "Play", "play"), ("host", "Host", "host"), ("settings", "Settings", "settings"))
ONLINE_REFRESH = 15         # seconds
UPDATE_CHECK = 1800         # seconds, while the launcher stays open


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
# Read by the mod (DirectConnect.cs)
LOGIN_FILE = os.path.join(os.path.dirname(DATA_DIR), "Gwent Beta Restoration", "login.json")

GWENT_FOLDERS = [drive + ":" + folder + "Gwent The Witcher Card Game" for drive in "CDEFG" for folder in (
    "\\Program Files (x86)\\GOG Galaxy\\Games\\", "\\Program Files\\GOG Galaxy\\Games\\", "\\GOG Galaxy\\Games\\",
    "\\GOG Games\\", "\\Games\\", "\\Program Files (x86)\\", "\\Program Files\\", "\\")]


# ---------------------------------------------------------------------------
# Settings, account and server (no window)
# ---------------------------------------------------------------------------
def load_config():
    """{"gwent_path", "server_ip", "username", "user_id", "accounts": {server: {"username", "user_id"}}}
    The first four are what launchers up to v1.0.3 use: the server in use and the account there."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    if "user_id" in cfg and "server_ip" in cfg:
        remember_account(cfg, cfg["user_id"], cfg["username"])
    return cfg


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def remember_account(cfg, user_id, username):
    cfg.update(user_id=user_id, username=username)
    cfg.setdefault("accounts", {})[cfg["server_ip"]] = {"username": username, "user_id": user_id}


def use_server(cfg, server):
    """Switch to a server and the account there. False if there is none yet."""
    cfg["server_ip"] = server
    for key in ("user_id", "username"):
        cfg.pop(key, None)
    cfg.update(cfg.get("accounts", {}).get(server, {}))
    return "user_id" in cfg


def server_name(server):
    return {COMMUNITY: "Community server", THIS_PC: "My server on this PC"}.get(server, server)


def server_data(cfg):
    """Where the server of this PC keeps its accounts. The older GwentServerHost.exe had them in a
    folder "data" next to itself; they are used if this launcher is put there."""
    older = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "data")
    if os.path.isfile(os.path.join(older, "gwent.db")):
        return older
    return os.path.join(os.path.dirname(DATA_DIR), "Gwent Beta Server")


def find_gwent():
    return next((path for path in GWENT_FOLDERS if validate_gwent_install(path)), None)


def write_login(cfg):
    login = {"server": cfg["server_ip"], "username": cfg["username"], "user_id": str(cfg["user_id"])}
    if "ai_opponents" in cfg:   # chosen in an older launcher; now it is a setting in the game
        login["ai_opponents"] = cfg["ai_opponents"]
    os.makedirs(os.path.dirname(LOGIN_FILE), exist_ok=True)
    with open(LOGIN_FILE, "w", encoding="utf-8") as f:
        json.dump(login, f, indent=2)


class ServerError(Exception):
    """A message for the player. refused: it is the server's answer, not a missing one."""
    refused = False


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
        error.refused = True
        raise error from None
    except (OSError, ValueError):
        raise ServerError("No answer from the server. It may be offline, or too old for this launcher.") from None


def register_user(server, username, full_collection):
    data = ask_server(server, "/register", {"username": username, "full_collection": full_collection})
    return data["id"], data["username"]


def login_user(server, username, user_id):
    data = ask_server(server, "/login", {"username": username, "id": user_id, "launcher": VERSION})
    return data["id"], data["username"]


def describe_online(players):
    """The title of the list of players and (name, what they do) for each."""
    if not players:
        return "Nobody is playing right now", []
    queues = {"quick": "casual", "ranked": "ranked", "pro_ladder": "ranked", "arena": "Arena"}
    lines = []
    for p in players:
        kind, _, queue_ = p["status"].partition(":")
        lines.append((p["name"], {"menus": "in the menus", "playing": "playing"}.get(kind)
                      or "looking for a match (%s)" % queues.get(queue_, queue_)))
    return "1 player online" if len(players) == 1 else "%d players online" % len(players), lines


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


def whats_new():
    try:
        with open(os.path.join(game_setup.BUNDLE_DIR, "whats_new.txt"), encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------
class PageButton(ui.Control):
    """An entry of the bar on the left."""

    def __init__(self, canvas, y, text, icon, active, command):
        super().__init__(canvas, 14, y, 172, 42)
        self.active, self.icon, self.command = active, icon, command
        self.back = canvas.image(14, y, "", tag=self.tag)
        self.sign = canvas.image(41, y + 21, "", anchor="center", tag=self.tag)
        self.label = canvas.text(64, y + 20, text, 15, anchor="w", tag=self.tag)
        self.listen()
        self.draw()

    def draw(self):
        c = self.canvas
        fill, opacity = ("#4a3824", .95) if self.active else ("#2a2119", .9 if self.over else 0)
        c.itemconfig(self.back, image=c.shape(172, 42, 8, fill, "#ffffff" if self.marked else None, opacity))
        c.itemconfig(self.sign, image=c.icon(self.icon, 19, ui.GOLD if self.active or self.over else ui.DIM))
        c.itemconfig(self.label, fill=ui.TEXT if self.active or self.over else ui.DIM)

    def press(self):
        self.command()


class Launcher(tk.Tk):
    def __init__(self):
        super().__init__()
        self.withdraw()
        self.title("Gwent Open Beta")
        self.iconbitmap(default=ui.resource("launcher.ico"))
        self.resizable(False, False)
        self.canvas = c = ui.Canvas(self, WIDTH, HEIGHT, ui.resource("background.jpg"))
        c.pack()
        self.geometry("+%d+%d" % ((self.winfo_screenwidth() - c.px(WIDTH)) // 2,
                                  max(0, (self.winfo_screenheight() - c.px(HEIGHT)) // 2 - 40)))
        self.cfg = load_config()
        self.server = host.Server()     # of this PC
        self.page = None
        self.busy = None                # what is going on: "setup", "game", "update" or None
        self.status = ("", ui.DIM)
        self.progress = None
        self.players = None             # the last answer of the server: a list, or an error text
        self.newer = None               # a newer version, if there is one
        self.failed = None              # the version that could not be installed
        self._calls = queue.Queue()
        self._run_calls()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.show("play" if "user_id" in self.cfg and self.cfg.get("gwent_path") else "setup")
        ui.dark_title_bar(self)
        self.deiconify()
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
            self.in_window(done, result, error)
        threading.Thread(target=thread, daemon=True).start()

    def begin(self, what, text):
        """Something is going on; its buttons can't be used until say() is called with busy=None."""
        self.busy = what
        self.say(text, busy=what)

    def say(self, text, color=ui.DIM, part=None, busy=False):
        """Show what is going on, on the page that has a place for it."""
        self.status, self.progress = (text, color), part
        if busy is not False:
            self.busy = busy
        self.draw_status()

    def say_from_thread(self, text):
        self.in_window(self.say, text)

    def show_download(self, done, total):
        self.in_window(self.say, self.status[0], ui.DIM, done / total if total else None)

    # ---- pages
    def show(self, page):
        self.page = page
        self.draw_status = lambda: None
        self.draw_online = lambda: None
        self.canvas.new_page(dim=page in ("host", "settings"))
        if page != "setup":
            self.sidebar()
        getattr(self, "page_" + page)()
        self.draw_status()
        self.draw_online()

    def sidebar(self):
        c = self.canvas
        c.image(0, 0, c.shape(200, HEIGHT, 0, "#0f0c0a", None, .78))
        c.image(100, 74, c.file(ui.resource("emblem.png"), 84), anchor="center")
        c.text(100, 138, "GWENT", 27, ui.GOLD, bold=True, title=True, anchor="center")
        c.text(100, 162, "OPEN BETA 0.9.24", 10, ui.DIM, anchor="center")
        for i, (name, text, icon) in enumerate(PAGES):
            PageButton(c, 196 + 48 * i, text, icon, name == self.page, lambda n=name: self.show(n))
        c.text(24, HEIGHT - 62, self.cfg.get("username", ""), 14, bold=True, width=164)
        c.text(24, HEIGHT - 40, server_name(self.cfg.get("server_ip", "")), 11, ui.DIM, width=164)

    def page_play(self):
        c = self.canvas
        c.text(232, 34, "Welcome back, " + self.cfg["username"], 29, title=True)
        dot = c.image(241, 88, "", anchor="center")
        line = c.text(254, 79, "", 13, ui.DIM)
        news = whats_new()
        if news:
            c.panel(232, 124, 330, 58 + 25 * len(news))
            c.text(252, 140, "New in version " + VERSION, 15, ui.GOLD, bold=True)
            for i, text in enumerate(news):
                c.image(258, 180 + 25 * i, c.icon("dot", 5, ui.GOLD), anchor="center")
                c.text(270, 170 + 25 * i, text, 12.5, width=285)
        draw_list = self.player_list(792, 34, 236, 500)

        c.panel(232, 554, 796, 92, .88)
        status = c.text(256, 600, "", 13.5, anchor="w", width=480)
        bar = ui.Progress(c, 256, 626, 480)
        button = ui.Button(c, 788, 570, 220, 60, "PLAY", self.play, "gold", 21)

        def draw_online():
            draw_list()
            ok = isinstance(self.players, list)
            c.itemconfig(dot, image=c.icon("dot", 9, ui.GREEN if ok else ui.RED if self.players else ui.DIM))
            c.itemconfig(line, text=server_name(self.cfg["server_ip"]) + (
                "" if ok else ", connecting..." if self.players is None else " doesn't answer"))
        self.draw_online = draw_online

        def draw_status():
            text, color = self.status
            c.itemconfig(status, text=text or "Ready to play.", fill=color)
            bar.set(self.progress)
            button.enable(self.busy is None)
            button.set_text({None: "PLAY", "game": "PLAYING", "update": "UPDATING"}.get(self.busy, "WAIT"))
        self.draw_status = draw_status

    def player_list(self, x, y, w, h):
        """A panel with the players on the server in use. Returns the function that fills it."""
        c = self.canvas
        c.panel(x, y, w, h)
        title = c.text(x + 20, y + 16, "", 15, ui.GOLD, bold=True, width=w - 40)
        rows = (h - 60) // 42

        def draw():
            c.delete("players")
            if not isinstance(self.players, list):
                c.itemconfig(title, text="Players online")
                c.text(x + 20, y + 52, self.players or "", 12.5, ui.DIM, width=w - 40, tag="players")
                return
            heading, lines = describe_online(self.players)
            c.itemconfig(title, text=heading)
            if len(lines) > rows:
                lines = lines[:rows - 1] + [("and %d more" % (len(lines) - rows + 1), "")]
            for i, (name, doing) in enumerate(lines):
                top = y + 52 + 42 * i
                color = ui.GOLD if doing.startswith("looking") else ui.GREEN if doing == "playing" else ui.DIM
                if doing:
                    c.image(x + 25, top + 9, c.icon("dot", 8, color), anchor="center", tag="players")
                c.text(x + 38, top, name, 13.5, tag="players")
                c.text(x + 38, top + 19, doing, 11.5, ui.DIM, tag="players")
        return draw

    def server_choice(self, x, y, w, command):
        """The controls to choose a server. Returns the function that tells its address."""
        c, now = self.canvas, self.cfg.get("server_ip", COMMUNITY or THIS_PC)
        options = [(COMMUNITY, "Community")] * bool(COMMUNITY) + [(THIS_PC, "This PC"), ("", "Other")]
        known = now in dict(options)
        address = ui.Field(c, x, y + 42, w, "" if known else now, "Address, from the person who runs the server", command)
        about = c.text(x, y + 50, "", 12.5, ui.DIM, width=w)

        def draw(value):
            address.show(not value)
            c.itemconfig(about, text={COMMUNITY: "The public server, where most players are.",
                                      THIS_PC: "The launcher starts a server here. Friends can join it."}.get(value) if value else "")
        choice = ui.Choice(c, x, y, w, options, now if known else "", draw)
        draw(choice.value)
        return lambda: choice.value or address.get()

    def page_setup(self):
        """First start, or an account for another server."""
        c, cfg = self.canvas, self.cfg
        c.panel(44, 34, 500, 612, .90)
        c.image(98, 86, c.file(ui.resource("emblem.png"), 60), anchor="center")
        c.text(140, 52, "Welcome to Gwent", 27, title=True)
        c.text(141, 90, "The open beta of 2018, online again", 13, ui.DIM)

        c.text(74, 134, "Your game", 12, ui.DIM)
        path = ui.Field(c, 74, 154, 336, cfg.get("gwent_path") or find_gwent() or "", "Folder with Gwent.exe")
        found = c.text(74, 195, "", 11.5)

        def check_path():
            good = validate_gwent_install(path.get())
            c.itemconfig(found, text="Found" if good else "Choose the folder of your Gwent 0.9.24.3. The launcher doesn't download it.",
                         fill=ui.GREEN if good else ui.DIM)

        def browse():
            folder = filedialog.askdirectory(title="Folder with Gwent.exe")
            if folder:
                path.set(os.path.normpath(folder))
                check_path()
        ui.Button(c, 420, 154, 94, 36, "Browse", browse, size=13)
        check_path()

        c.text(74, 222, "Server", 12, ui.DIM)
        chosen = self.server_choice(74, 242, 440, lambda: go())

        kind = ui.Choice(c, 74, 344, 440, [(True, "New account"), (False, "I have an account")], True, lambda v: draw_account(v))
        c.text(74, 388, "Player name", 12, ui.DIM)
        name = ui.Field(c, 74, 407, 440, "", "", lambda: go())
        id_label = c.text(74, 451, "User ID (in the settings of your other launcher)", 12, ui.DIM)
        user_id = ui.Field(c, 74, 470, 440, "", "", lambda: go())
        everything = ui.Toggle(c, 74, 458, "Start with all cards, ready-made decks and plenty of ore. "
                                           "Without it you begin from scratch.", True, width=380)

        def draw_account(new):
            user_id.show(not new)
            c.itemconfig(id_label, state="hidden" if new else "normal")
            everything.show(new)
        draw_account(True)

        status = c.text(74, 516, "", 12.5, width=440)
        bar = ui.Progress(c, 74, 566, 440)

        def go():
            if self.busy:
                return
            if not validate_gwent_install(path.get()):
                return self.say("Choose the folder of your own Gwent 0.9.24.3, the one with Gwent.exe.", ui.RED)
            if not chosen():
                return self.say("Enter the address of the server.", ui.RED)
            if not name.get():
                return self.say("Enter a player name.", ui.RED)
            if not kind.value and not user_id.get().isdigit():
                return self.say("Enter your user ID. It is a number.", ui.RED)
            self.sign_in(path.get(), chosen(), name.get(), None if kind.value else user_id.get(), everything.value)
        button = ui.Button(c, 74, 582, 440 if not cfg.get("accounts") else 330, 46, "Install and play", go, "gold", 16)
        if cfg.get("accounts"):
            ui.Button(c, 414, 582, 100, 46, "Back", self.back_from_setup)

        def draw_status():
            c.itemconfig(status, text=self.status[0], fill=self.status[1])
            bar.set(self.progress)
            button.enable(self.busy is None)
        self.draw_status = draw_status
        (name if path.get() else path).entry.focus_set()

    def page_host(self):
        c, data = self.canvas, server_data(self.cfg)
        c.text(232, 34, "Host a server", 29, title=True)
        c.text(233, 78, "Play with friends on your own PC. The server runs as long as this window is open.", 13, ui.DIM)
        running = self.server.running
        c.panel(232, 118, 500, 280)
        c.image(261, 154, c.icon("dot", 13, ui.GREEN if running else ui.DIM), anchor="center")
        c.text(278, 141, "Your server is running" if running else "Your server is off", 18, bold=True)
        button = ui.Button(c, 548, 135, 160, 40, "Stop" if running else "Start", self.stop_server if running else self.start_server,
                           "red" if running else "gold", 15)
        status = c.text(252, 196, "", 12.5, anchor="w", width=460)
        c.text(252, 222, "Address for friends in your home network", 12, ui.DIM)
        address = host.network_address()
        shown = c.text(252, 239, address, 23, ui.GOLD, title=True)
        ui.Link(c, c.bbox(shown)[2] / c.scale_by + 12, 248, "Copy", lambda: self.copy(address, "Address copied."))
        c.text(252, 276, "They choose \"Other\" as their server and enter it. For friends elsewhere, forward the TCP ports "
                         "7777, 8445, 8447 and 8448 in your router to this PC and give them your public address.", 12.5, width=460)
        firewall = ui.Button(c, 252, 344, 180, 36, "Let friends connect", self.open_firewall, size=13)
        firewall.show(False)
        note = c.text(252, 361, "", 12.5, ui.DIM, anchor="w", width=280)

        draw_list = self.player_list(752, 118, 276, 280)
        c.panel(232, 418, 796, 134)
        c.text(252, 432, "Rules on your server", 15, ui.GOLD, bold=True)
        settings = host.load_settings(data)
        ui.Toggle(c, 252, 462, "Ranked matches against the AI count for the rank", settings.get("ranked_ai", True),
                  lambda v: host.save_setting(data, "ranked_ai", v))
        c.text(252, 511, "Midwinter Hunt", 13)
        ui.Choice(c, 372, 504, 330, [("season", "In winter"), ("always", "All year"), ("off", "Never")],
                  settings.get("holiday", "season"), lambda v: host.save_setting(data, "holiday", v))
        ui.Link(c, 233, 568, "Open the server's folder", lambda: (os.makedirs(data, exist_ok=True), os.startfile(data)))
        if running and self.cfg.get("server_ip") != THIS_PC:
            ui.Link(c, 420, 568, "Play on this server", lambda: self.switch_server(THIS_PC))

        def draw_firewall(is_open, _error):
            if firewall in c.controls:      # still on this page
                firewall.show(not is_open)
                c.itemconfig(note, text="Windows Firewall lets friends in." if is_open else "Windows Firewall may still block them.")
                c.coords(note, c.px(252 if is_open else 446), c.px(361))
        self.in_background(host.firewall_open, draw_firewall)

        def draw_status():
            c.itemconfig(status, text=self.status[0], fill=self.status[1])
            button.enable(self.busy in (None, "game"))
        self.draw_status = draw_status

        def draw_online():      # of this PC's server, which may not be the one in use
            draw_list()
        self.draw_online = draw_online
        self.players = None if running else "Players on your server will be listed here."
        self.refresh_online(again=False)

    def page_settings(self):
        c, cfg = self.canvas, self.cfg
        c.text(232, 34, "Settings", 29, title=True)

        c.panel(232, 96, 388, 262)
        c.text(252, 110, "Your account", 15, ui.GOLD, bold=True)
        c.text(252, 142, "Player name", 12, ui.DIM)
        name = ui.Field(c, 252, 162, 236, cfg["username"], "Player name", lambda: self.rename(name.get()))
        ui.Button(c, 498, 162, 102, 36, "Change", lambda: self.rename(name.get()), size=13)
        c.text(252, 210, "User ID", 12, ui.DIM)
        c.text(252, 227, str(cfg["user_id"]), 15)
        ui.Link(c, 440, 228, "Copy", lambda: self.copy(cfg["user_id"], "User ID copied."))
        c.text(252, 252, "It works like a password. You need it to sign in on another PC.", 11.5, ui.DIM, width=350)
        visible = ui.Toggle(c, 252, 284, "Show others when I'm online", True, self.change_visibility)
        ui.Link(c, 252, 324, "Sign out", self.sign_out)

        c.panel(640, 96, 388, 262)
        c.text(660, 110, "Server", 15, ui.GOLD, bold=True)
        def use():
            if chosen():
                self.switch_server(chosen())
        chosen = self.server_choice(660, 142, 348, use)
        ui.Button(c, 660, 236, 348, 40, "Use this server", use, size=13)
        c.text(660, 290, "Every server has its own accounts. The launcher remembers yours.", 11.5, ui.DIM, width=348)

        c.panel(232, 378, 796, 156)
        c.text(252, 392, "Your game", 15, ui.GOLD, bold=True)
        c.text(252, 424, cfg.get("gwent_path", ""), 13, width=560)
        ui.Button(c, 252, 474, 150, 38, "Other folder", self.choose_folder, size=13)
        repair = ui.Button(c, 412, 474, 150, 38, "Check and repair", self.repair, size=13)
        status = c.text(582, 493, "", 12.5, anchor="w", width=426)

        c.text(233, 556, "Launcher " + VERSION, 12, ui.DIM)
        ui.Link(c, 340, 555, "Project page", lambda: webbrowser.open(PROJECT))
        ui.Link(c, 440, 555, "All versions", lambda: webbrowser.open(updater.RELEASES))

        def draw_status():
            c.itemconfig(status, text=self.status[0], fill=self.status[1])
            repair.enable(self.busy is None)
        self.draw_status = draw_status
        # The game's settings have the same switch, so ask the server.
        self.in_background(lambda: ask_server(cfg["server_ip"], "/online/visibility", self.me())["visible"],
                           lambda v, error: error or self.page == "settings" and visible in c.controls and visible.set(v))

    # ---- account and server
    def me(self, **more):
        return {"username": self.cfg["username"], "id": self.cfg["user_id"], **more}

    def sign_in(self, gwent, server, name, user_id, everything):
        def work():
            self.prepare_game(gwent)
            if server == THIS_PC:
                self.start_own_server(gwent)
            self.say_from_thread("Contacting the server...")
            return login_user(server, name, user_id) if user_id else register_user(server, name, everything)

        def done(account, error):
            if error:
                return self.say(error, ui.RED, busy=None)
            self.cfg.update(gwent_path=gwent, server_ip=server)
            remember_account(self.cfg, *account)
            save_config(self.cfg)
            self.players = None
            self.say("", busy=None)
            self.show("play")
            self.refresh_online(again=False)
        self.begin("setup", "Getting ready...")
        self.in_background(work, done)

    def switch_server(self, server):
        known = use_server(self.cfg, server)
        if known:
            save_config(self.cfg)
        self.players = None
        self.say("" if known else "You have no account on this server yet.")
        self.show("play" if known else "setup")
        self.refresh_online(again=False)

    def back_from_setup(self):
        self.cfg = load_config()
        if "user_id" not in self.cfg:       # signed out
            use_server(self.cfg, next(iter(self.cfg["accounts"])))
        self.say("")
        self.show("play")

    def sign_out(self):
        """Forget the account. Keeps the game folder."""
        self.cfg.get("accounts", {}).pop(self.cfg["server_ip"], None)
        for key in ("user_id", "username"):
            self.cfg.pop(key, None)
        save_config(self.cfg)
        if os.path.exists(LOGIN_FILE):
            os.remove(LOGIN_FILE)
        self.say("")
        self.show("setup")

    def rename(self, name):
        if not name or name == self.cfg["username"]:
            return

        def done(answer, error):
            if not error:
                remember_account(self.cfg, self.cfg["user_id"], answer["username"])
                save_config(self.cfg)
                self.show("settings")
            self.say(error or "Your name is now %s." % answer["username"], ui.RED if error else ui.GREEN)
        self.in_background(lambda: ask_server(self.cfg["server_ip"], "/change_username",
                                              {"user_id": self.cfg["user_id"], "new_username": name}), done)

    def change_visibility(self, visible):
        self.in_background(lambda: ask_server(self.cfg["server_ip"], "/online/visibility", self.me(visible=visible)),
                           lambda _answer, error: error and self.say(error, ui.RED))

    def copy(self, text, message):
        self.clipboard_clear()
        self.clipboard_append(str(text))
        self.say(message, ui.GREEN)

    def refresh_online(self, again=True):
        """Ask who is online: on this PC's server on the page "Host", otherwise on the one in use."""
        page = self.page
        server = THIS_PC if page == "host" else self.cfg.get("server_ip")
        if again:
            self.after(ONLINE_REFRESH * 1000, self.refresh_online)
        if page not in ("play", "host") or page == "host" and not self.server.running or self.state() == "iconic":
            return

        def done(answer, error):
            if self.page == page:
                self.players = error or answer["players"]
                self.draw_online()
        self.in_background(lambda: ask_server(server, "/online"), done)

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
            return self.say("Gwent.exe was not found. Choose its folder in the settings.", ui.RED)

        def work():
            self.prepare_game(gwent)
            if self.cfg["server_ip"] == THIS_PC:
                self.start_own_server(gwent)
            self.say_from_thread("Contacting the server...")
            try:
                login_user(self.cfg["server_ip"], self.cfg["username"], self.cfg["user_id"])
            except ServerError as e:
                if e.refused:
                    raise ServerError(f"{e}. Sign out in the settings to use another account.") from None
                raise
            write_login(self.cfg)
            game = start_game(gwent)
            self.say_from_thread("Gwent is running.")
            self.in_window(self.iconify)
            game.wait()

        def done(_result, error):
            self.deiconify()
            self.say(error or "", ui.RED if error else ui.DIM, busy=None)
            self.install_update()
        self.begin("game", "Getting ready...")
        self.in_background(work, done)

    def choose_folder(self):
        folder = filedialog.askdirectory(title="Folder with Gwent.exe")
        if folder and validate_gwent_install(folder):
            self.cfg["gwent_path"] = os.path.normpath(folder)
            save_config(self.cfg)
            self.show("settings")
        elif folder:
            self.say("There is no Gwent.exe in this folder.", ui.RED)

    def repair(self):
        def done(_result, error):
            self.say(error or "Everything is in place.", ui.RED if error else ui.GREEN, busy=None)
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

        def done(_result, error):
            self.say(error or "", ui.RED if error else ui.DIM, busy=before)
            if self.page == "host":
                self.show("host")
        self.say("Starting your server...")
        self.in_background(lambda: self.start_own_server(self.cfg["gwent_path"]), done)

    def stop_server(self):
        self.server.stop()
        self.say("")
        self.show(self.page)

    def watch_server(self):
        part = self.server.ended()
        if part:
            self.server.stop()
            self.say(f"Your server stopped by itself ({part}). The reason is in {self.server.log}", ui.RED)
            if self.page == "host":
                self.show("host")
        elif self.server.running:
            self.after(2000, self.watch_server)

    def open_firewall(self):
        def done(_result, error):
            self.say(error or "", ui.RED)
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
            self.install_update()
        self.in_background(work, done)

    def install_update(self):
        """As soon as nothing would be interrupted by it."""
        if not self.newer or self.newer["version"] == self.failed or self.busy or self.server.running:
            return
        version = ".".join(map(str, self.newer["version"]))
        if not game_setup.is_writable(os.path.dirname(sys.executable)):
            self.say(f"Version {version} is out, but this folder is protected. Get it from the project page (Settings), "
                     "or move the launcher to another folder.", ui.GOLD)
            return

        def done(_result, error):
            if not error:
                return self.destroy()       # the new version is running
            self.failed = self.newer["version"]     # not again before the next start
            self.say(error, ui.RED, busy=None)
        self.begin("update", f"Installing version {version} of the launcher...")
        self.in_background(lambda: updater.install(self.newer, sys.executable, self.show_download), done)

    def close(self):
        if self.server.running:
            from tkinter import messagebox
            if not messagebox.askokcancel("Gwent Open Beta", "Your server stops when you close the launcher.", parent=self):
                return
            self.server.stop()
        self.destroy()


def main():
    args = sys.argv[1:]
    if args[:1] == ["--role"]:
        host.run_role(args[1], args[2])
    elif args[:1] == ["--setup"]:
        game_setup.report_to(args[2], game_setup.set_up, args[1])
    elif args[:1] == ["--firewall"]:
        game_setup.report_to(args[1], host.open_firewall)
    else:
        ui.sharp_on_scaled_screens()
        app = Launcher()
        if "--updated" in args:
            app.after(500, updater.confirm_started)
        app.mainloop()


if __name__ == "__main__":
    main()
