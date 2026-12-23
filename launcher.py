#!/usr/bin/env python3
"""
Gwent Beta Private Server - launcher for Windows

  - First run: find Gwent, install MelonLoader and the mod, create an account or
    sign in to one.
  - Every launch: make sure the mod is current, save the login for the mod, start
    the game.

The mod connects the game to the server by itself (DirectConnect.cs), so the
launcher does not touch the network settings, certificates or services of the PC.
Everything it does change is in game_setup.py. Only that part may need
administrator rights, and it asks for them when it does.
"""

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog
import urllib.error
import urllib.request
import webbrowser

import game_setup
import updater
from game_setup import validate_gwent_install

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
VERSION = "1.1.0"
SERVER_PORT = 8448      # DIRECT_PORT in server.py
ONLINE_REFRESH_MS = 15000


def _resolve_server_host():
    """Server host/IP, resolved at runtime so it is never hardcoded in source.

    Resolution order (first hit wins):
      1. GWENT_SERVER_HOST environment variable.
      2. A bundled `server_host.txt` (added at build time from your private
         server.txt; see build_launcher.bat / build_launcher_linux.sh).
      3. `127.0.0.1` (localhost fallback for local testing).
    """
    env = os.environ.get("GWENT_SERVER_HOST", "").strip()
    if env:
        return env
    bundle = getattr(sys, "_MEIPASS",
                     os.path.dirname(os.path.abspath(sys.argv[0])))
    for cand in (os.path.join(bundle, "server_host.txt"),
                 os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])),
                              "server_host.txt")):
        try:
            with open(cand, "r", encoding="utf-8") as f:
                host = f.read().strip().splitlines()[0].strip()
            if host and not host.startswith("#"):
                return host
        except Exception:
            pass
    return "127.0.0.1"


SERVER_IP = _resolve_server_host()


def _appdata_data_dir():
    r"""Per-user data dir: %USERPROFILE%\AppData\LocalLow\CDProjektRED\Gwent\Gwent Beta Launcher.

    LocalLow has no dedicated environment variable, so derive it from
    USERPROFILE (falling back to the parent of LOCALAPPDATA, then a temp dir).
    Keeping launcher state out of the exe folder means the exe can run in place
    from anywhere with no install-location prompt.
    """
    base = os.environ.get("USERPROFILE")
    if not base:
        local = os.environ.get("LOCALAPPDATA")
        base = os.path.dirname(local) if local else os.path.expanduser("~")
    return os.path.join(base, "AppData", "LocalLow", "CDProjektRED",
                        "Gwent", "Gwent Beta Launcher")


DATA_DIR = _appdata_data_dir()
CONFIG_FILE = os.path.join(DATA_DIR, "gwent_launcher.json")
# Read by the mod (DirectConnect.cs)
LOGIN_FILE = os.path.join(os.path.dirname(DATA_DIR), "Gwent Beta Restoration", "login.json")

GWENT_SEARCH_PATHS = [
    r"C:\Program Files (x86)\GOG Galaxy\Games\Gwent The Witcher Card Game",
    r"C:\Program Files\GOG Galaxy\Games\Gwent The Witcher Card Game",
    r"C:\GOG Games\Gwent The Witcher Card Game",
    r"D:\GOG Games\Gwent The Witcher Card Game",
    r"D:\Games\Gwent The Witcher Card Game",
    r"E:\GOG Games\Gwent The Witcher Card Game",
    r"C:\Program Files (x86)\Gwent The Witcher Card Game",
    r"D:\Program Files (x86)\GOG Galaxy\Games\Gwent The Witcher Card Game",
]

# ---------------------------------------------------------------------------
# Theme colors
# ---------------------------------------------------------------------------
BG_DARK = "#1a1a2e"
BG_CARD = "#16213e"
BG_INPUT = "#0f3460"
FG_TEXT = "#e0e0e0"
FG_DIM = "#8888aa"
FG_TITLE = "#e8d5a3"  # Gold
ACCENT = "#c9a84c"
ACCENT_HOVER = "#dfc06a"
BTN_BG = "#c9a84c"
BTN_FG = "#1a1a2e"
ERROR_FG = "#ff6b6b"
SUCCESS_FG = "#51cf66"
PROGRESS_BG = "#0f3460"
PROGRESS_FG = "#c9a84c"


# ---------------------------------------------------------------------------
# Utility functions (no GUI)
# ---------------------------------------------------------------------------
def load_config():
    try:
        with open(CONFIG_FILE, "r") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def find_gwent():
    return next((path for path in GWENT_SEARCH_PATHS if validate_gwent_install(path)), None)


# What the mod does when nobody else is searching (AiMatch.cs)
AI_CHOICES = {
    "offer": "Offer an AI opponent",
    "always": "Always play against the AI",
    "never": "Only play against people",
}


def write_login(cfg):
    os.makedirs(os.path.dirname(LOGIN_FILE), exist_ok=True)
    with open(LOGIN_FILE, "w", encoding="utf-8") as f:
        json.dump({"server": cfg["server_ip"], "username": cfg["username"],
                   "user_id": str(cfg["user_id"]),
                   "ai_opponents": cfg.get("ai_opponents", "offer")}, f, indent=2)


class ServerError(Exception):
    """A message for the player."""


def ask_server(host, path, body=None):
    """GET, or POST a JSON body. Returns the JSON answer or raises ServerError."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"http://{host}:{SERVER_PORT}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            message = json.loads(e.read())["error"]
        except Exception:
            message = f"The server answered with error {e.code}."
        raise ServerError(message) from None
    except (OSError, ValueError):
        raise ServerError("No answer from the server. It is offline, the address is wrong, or it "
                          "is too old for this launcher.") from None


def register_user(host, username, full_collection):
    data = ask_server(host, "/register", {"username": username, "full_collection": full_collection})
    return data["id"], data["username"]


def login_user(host, username, user_id):
    data = ask_server(host, "/login", {"username": username, "id": user_id})
    return data["id"], data["username"]


def describe_online(players):
    """The lines of the online panel."""
    if not players:
        return "Nobody is in the game right now", []
    queues = {"quick": "casual", "ranked": "ranked", "pro_ladder": "ranked", "arena": "arena"}
    lines, searching = [], 0
    for p in players:
        kind, _, queue = p["status"].partition(":")
        searching += kind == "searching"
        text = {"menus": "in the menus", "playing": "playing"}.get(kind) or (
            "looking for a match (%s)" % queues.get(queue, queue))
        lines.append("%s \u2013 %s" % (p["name"], text))
    title = "1 player online" if len(players) == 1 else "%d players online" % len(players)
    if searching:
        title += ", %d looking for a match" % searching
    return title, lines


# ---------------------------------------------------------------------------
# GUI Application
# ---------------------------------------------------------------------------
class GwentLauncher(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Gwent Beta - Private Server")
        self.configure(bg=BG_DARK)
        self.resizable(False, False)

        # Window size and centering
        w, h = 520, 560
        sx = (self.winfo_screenwidth() - w) // 2
        sy = (self.winfo_screenheight() - h) // 2
        self.geometry(f"{w}x{h}+{sx}+{sy}")

        self.cfg = load_config()
        self.update_info = None
        self._calls = queue.Queue()
        self._run_calls()

        # Configure ttk styles
        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self.style.configure("Gold.TButton",
                             background=BTN_BG, foreground=BTN_FG,
                             font=("Segoe UI", 13, "bold"),
                             padding=(40, 12))
        self.style.map("Gold.TButton",
                       background=[("active", ACCENT_HOVER), ("disabled", "#555555")],
                       foreground=[("disabled", "#888888")])
        self.style.configure("Gold.Horizontal.TProgressbar",
                             troughcolor=PROGRESS_BG, background=PROGRESS_FG,
                             thickness=18)

        if "user_id" in self.cfg and self.cfg.get("gwent_path"):
            self.show_main_screen()
        else:
            self.show_setup_screen()
        self.after(200, lambda: threading.Thread(target=self._look_for_update, daemon=True).start())

    def in_window(self, function, *args):
        """Call function(*args) in the window's thread. For background threads,
        which must not touch the window themselves."""
        self._calls.put((function, args))

    def _run_calls(self):
        self.after(50, self._run_calls)
        while not self._calls.empty():
            function, args = self._calls.get()
            function(*args)

    def in_background(self, work, done):
        """Run work() in a thread, then done(result, error) in the window.
        error is a message for the player, or None."""
        def _thread():
            result = error = None
            try:
                result = work()
            except Exception as e:
                error = str(e) or repr(e)
            self.in_window(done, result, error)
        threading.Thread(target=_thread, daemon=True).start()

    # ── Setup Screen ──────────────────────────────────────────────────────

    def show_setup_screen(self):
        self._clear()
        self.geometry("540x740")

        frame = tk.Frame(self, bg=BG_DARK)
        frame.pack(fill="both", expand=True, padx=30, pady=20)

        # Title
        tk.Label(frame, text="GWENT", font=("Segoe UI", 28, "bold"),
                 fg=FG_TITLE, bg=BG_DARK).pack(pady=(5, 0))
        tk.Label(frame, text="Private Server Setup", font=("Segoe UI", 12),
                 fg=FG_DIM, bg=BG_DARK).pack(pady=(0, 20))

        # --- Gwent path ---
        path_frame = tk.Frame(frame, bg=BG_DARK)
        path_frame.pack(fill="x", pady=(0, 12))
        tk.Label(path_frame, text="Gwent Installation", font=("Segoe UI", 9),
                 fg=FG_DIM, bg=BG_DARK).pack(anchor="w")

        path_row = tk.Frame(path_frame, bg=BG_DARK)
        path_row.pack(fill="x", pady=(2, 0))

        self.path_var = tk.StringVar(value=find_gwent() or "")
        self.path_entry = tk.Entry(path_row, textvariable=self.path_var,
                                   font=("Segoe UI", 10), bg=BG_INPUT,
                                   fg=FG_TEXT, insertbackground=FG_TEXT,
                                   relief="flat", bd=0)
        self.path_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))

        browse_btn = tk.Button(path_row, text="Browse", font=("Segoe UI", 9),
                               bg=BG_CARD, fg=FG_TEXT, relief="flat",
                               activebackground=BG_INPUT, activeforeground=FG_TEXT,
                               command=self.browse_gwent)
        browse_btn.pack(side="right", ipady=3, ipadx=8)

        self.path_status = tk.Label(path_frame, text="", font=("Segoe UI", 8),
                                    fg=FG_DIM, bg=BG_DARK, anchor="w")
        self.path_status.pack(anchor="w", pady=(2, 0))

        # Auto-detect status
        if self.path_var.get():
            self.path_status.config(text="Found existing installation", fg=SUCCESS_FG)
        else:
            self.path_status.config(
                text="Not found - click Browse and select your Gwent install folder", fg=FG_DIM)

        # --- Server address: which server to connect to (user-supplied) ---
        server_frame = tk.Frame(frame, bg=BG_DARK)
        server_frame.pack(fill="x", pady=(0, 12))
        tk.Label(server_frame, text="Server Address", font=("Segoe UI", 9),
                 fg=FG_DIM, bg=BG_DARK).pack(anchor="w")

        # "Host on this PC" - when ticked, the user is running GwentServerHost
        # on this same machine, so the address is just localhost. Saves them
        # needing to know/enter any IP.
        # Default the host checkbox ON only when there is no real server to point
        # at: i.e. no saved server_ip AND no community server baked into the build.
        _has_baked_server = (SERVER_IP not in ("", "127.0.0.1"))
        _saved = self.cfg.get("server_ip", "")
        self.host_here_var = tk.BooleanVar(
            value=(_saved in ("", "127.0.0.1") and not _has_baked_server))
        tk.Checkbutton(server_frame,
                       text="I'm hosting the server on this PC",
                       variable=self.host_here_var, command=self._toggle_host_here,
                       font=("Segoe UI", 9), fg=FG_TEXT, bg=BG_DARK,
                       activebackground=BG_DARK, activeforeground=FG_TEXT,
                       selectcolor=BG_INPUT, anchor="w").pack(anchor="w", pady=(2, 4))

        self.server_var = tk.StringVar(
            value=self.cfg.get("server_ip", "") or (SERVER_IP if SERVER_IP != "127.0.0.1" else ""))
        self.server_entry = tk.Entry(server_frame, textvariable=self.server_var,
                                     font=("Segoe UI", 10), bg=BG_INPUT, disabledbackground=BG_CARD,
                                     fg=FG_TEXT, insertbackground=FG_TEXT,
                                     relief="flat", bd=0)
        self.server_entry.pack(fill="x", ipady=6, pady=(2, 0))
        self.server_hint = tk.Label(server_frame,
                 text="Host or IP of the server you're joining (ask whoever runs it).",
                 font=("Segoe UI", 8), fg=FG_DIM, bg=BG_DARK, anchor="w")
        self.server_hint.pack(anchor="w", pady=(2, 0))
        self._toggle_host_here()  # apply initial state

        # --- Auth mode: create a new account vs sign in to an existing one ---
        self.auth_mode_var = tk.StringVar(value="create")
        mode_row = tk.Frame(frame, bg=BG_DARK)
        mode_row.pack(fill="x", pady=(0, 4))
        tk.Radiobutton(
            mode_row, text="Create account", variable=self.auth_mode_var,
            value="create", command=self._update_auth_mode,
            font=("Segoe UI", 10), fg=FG_TEXT, bg=BG_DARK,
            selectcolor=BG_INPUT, activebackground=BG_DARK,
            activeforeground=FG_TEXT, highlightthickness=0
        ).pack(side="left", padx=(0, 16))
        tk.Radiobutton(
            mode_row, text="Sign in", variable=self.auth_mode_var,
            value="signin", command=self._update_auth_mode,
            font=("Segoe UI", 10), fg=FG_TEXT, bg=BG_DARK,
            selectcolor=BG_INPUT, activebackground=BG_DARK,
            activeforeground=FG_TEXT, highlightthickness=0
        ).pack(side="left")

        # --- Username ---
        tk.Label(frame, text="Username", font=("Segoe UI", 9),
                 fg=FG_DIM, bg=BG_DARK).pack(anchor="w", pady=(0, 2))
        self.username_var = tk.StringVar()
        name_entry = tk.Entry(frame, textvariable=self.username_var,
                              font=("Segoe UI", 12), bg=BG_INPUT,
                              fg=FG_TEXT, insertbackground=FG_TEXT,
                              relief="flat", bd=0)
        name_entry.pack(fill="x", ipady=8, pady=(0, 12))
        name_entry.focus_set()

        # --- User ID (Sign in only; hidden in Create mode) ---
        # Acts as a shared secret so opponents who see your username in-match
        # can't sign in as you. Shown by _update_auth_mode in sign-in mode.
        self.userid_var = tk.StringVar()
        self.userid_frame = tk.Frame(frame, bg=BG_DARK)
        tk.Label(self.userid_frame, text="User ID", font=("Segoe UI", 9),
                 fg=FG_DIM, bg=BG_DARK).pack(anchor="w", pady=(0, 2))
        tk.Entry(self.userid_frame, textvariable=self.userid_var,
                 font=("Segoe UI", 12), bg=BG_INPUT, fg=FG_TEXT,
                 insertbackground=FG_TEXT, relief="flat", bd=0).pack(
            fill="x", ipady=8)
        tk.Label(self.userid_frame,
                 text="The numeric ID shown on your account screen.",
                 font=("Segoe UI", 8), fg=FG_DIM, bg=BG_DARK).pack(
            anchor="w", pady=(2, 8))
        # Hidden by default (Create mode).

        # --- Full collection toggle (new-account only) ---
        self.full_collection_var = tk.BooleanVar(value=True)
        check_frame = tk.Frame(frame, bg=BG_DARK)
        check_frame.pack(fill="x", pady=(0, 8))

        self.collection_cb = tk.Checkbutton(
            check_frame,
            text="Start with full collection, max currencies & starter decks",
            variable=self.full_collection_var,
            font=("Segoe UI", 10), fg=FG_TEXT, bg=BG_DARK,
            selectcolor=BG_INPUT, activebackground=BG_DARK,
            activeforeground=FG_TEXT, highlightthickness=0
        )
        self.collection_cb.pack(anchor="w")

        tk.Label(check_frame,
                 text="Uncheck to start from scratch with no cards or decks",
                 font=("Segoe UI", 8), fg=FG_DIM, bg=BG_DARK).pack(anchor="w", padx=(24, 0))
        # New-account-only options live in this frame; hidden in sign-in mode.
        self.new_account_frame = check_frame

        # --- Progress area ---
        self.progress_frame = tk.Frame(frame, bg=BG_DARK)
        self.progress_frame.pack(fill="x", pady=(8, 0))

        self.status_label = tk.Label(self.progress_frame, text="", wraplength=470, justify="left",
                                     font=("Segoe UI", 9), fg=FG_DIM, bg=BG_DARK)
        self.status_label.pack(anchor="w")

        self.progress_bar = ttk.Progressbar(self.progress_frame,
                                            style="Gold.Horizontal.TProgressbar",
                                            mode="determinate", length=460)
        self.progress_bar.pack(fill="x", pady=(4, 0))
        self.progress_bar.pack_forget()  # Hidden until needed

        # --- Install button ---
        self.install_btn = ttk.Button(frame, text="Install & Play",
                                      style="Gold.TButton",
                                      command=self.start_install)
        self.install_btn.pack(pady=(18, 0), ipadx=20, ipady=4)

        # Apply initial auth-mode layout (Create by default).
        self._update_auth_mode()

    def _toggle_host_here(self):
        if self.host_here_var.get():
            self.server_var.set("127.0.0.1")
            self.server_entry.config(state="disabled")
            self.server_hint.config(
                text="Hosting locally: the launcher will use this PC's server.")
        else:
            if self.server_var.get().strip() == "127.0.0.1":
                self.server_var.set("")
            self.server_entry.config(state="normal")
            self.server_hint.config(
                text="Host or IP of the server you're joining (ask whoever runs it).")

    def _update_auth_mode(self, *args):
        """Toggle new-account-only options and button label by auth mode."""
        signin = self.auth_mode_var.get() == "signin"
        try:
            if signin:
                self.new_account_frame.pack_forget()
                # Show the User ID field just before the progress UI.
                self.userid_frame.pack(fill="x", before=self.progress_frame)
                self.install_btn.config(text="Sign In & Play")
            else:
                self.userid_frame.pack_forget()
                # Re-pack the new-account options just before the progress UI.
                self.new_account_frame.pack(fill="x", pady=(0, 8),
                                            before=self.progress_frame)
                self.install_btn.config(text="Install & Play")
        except Exception:
            pass

    def browse_gwent(self):
        path = filedialog.askdirectory(title="Select Gwent installation folder")
        if path:
            if validate_gwent_install(path):
                self.path_var.set(path)
                self.path_status.config(text="Valid Gwent installation", fg=SUCCESS_FG)
            else:
                self.path_status.config(
                    text="No Gwent.exe found in that folder", fg=ERROR_FG)

    def set_status(self, text, color=FG_DIM):
        self.status_label.config(text=text, fg=color)
        self.update_idletasks()

    def show_progress(self):
        self.progress_bar.pack(fill="x", pady=(4, 0))
        self.progress_bar["value"] = 0
        self.update_idletasks()

    def update_progress(self, downloaded, total):
        if total > 0:
            pct = downloaded * 100 / total
            mb_done = downloaded / (1024 * 1024)
            mb_total = total / (1024 * 1024)
            self.progress_bar["value"] = pct
            self.status_label.config(text=f"Downloading... {mb_done:.0f} / {mb_total:.0f} MB")
        else:
            mb_done = downloaded / (1024 * 1024)
            self.status_label.config(text=f"Downloading... {mb_done:.0f} MB")
        self.update_idletasks()

    def start_install(self):
        username = self.username_var.get().strip()
        host = self.server_var.get().strip()
        gwent = self.path_var.get().strip()
        signin = self.auth_mode_var.get() == "signin"
        user_id = self.userid_var.get().strip()
        if not username:
            return self.set_status("Please enter a username.", ERROR_FG)
        if signin and not user_id.isdigit():
            return self.set_status("Please enter your User ID (a number) to sign in.", ERROR_FG)
        if not host:
            return self.set_status("Please enter the server address to connect to.", ERROR_FG)
        if not validate_gwent_install(gwent):
            return self.set_status("Click Browse and select your own Gwent 0.9.24.3 folder (the one "
                                   "with Gwent.exe). This launcher does not download the game.", ERROR_FG)
        full_collection = self.full_collection_var.get()

        def work():
            self.prepare_game(gwent, lambda text: self.in_window(self.set_status, text),
                              lambda done, total: self.in_window(self.update_progress, done, total))
            self.in_window(self.set_status, "Contacting the server...")
            if signin:
                return login_user(host, username, user_id)
            return register_user(host, username, full_collection)

        def done(account, error):
            if error:
                self.set_status(error, ERROR_FG)
                self.install_btn.state(["!disabled"])
                self.collection_cb.config(state="normal")
                return
            self.cfg.update(gwent_path=gwent, server_ip=host, user_id=account[0], username=account[1])
            save_config(self.cfg)
            self.show_main_screen()

        self.install_btn.state(["disabled"])
        self.collection_cb.config(state="disabled")
        self.show_progress()
        self.in_background(work, done)

    def prepare_game(self, gwent, status, progress=None):
        """Bring the game folder up to date. Asks for administrator rights only
        if something has to be changed that needs them. Runs in a thread."""
        steps, admin = game_setup.todo(gwent)
        if not steps:
            return
        if admin:
            status("Windows will ask for permission: " + "; ".join(steps) + ".")
            game_setup.run_as_admin(gwent)
        else:
            game_setup.run(gwent, status, progress)

    # ── Main Screen ───────────────────────────────────────────────────────

    def show_main_screen(self):
        self._clear()
        self.geometry("420x600")

        frame = tk.Frame(self, bg=BG_DARK)
        frame.pack(fill="both", expand=True, padx=30, pady=20)

        # Title
        tk.Label(frame, text="GWENT", font=("Segoe UI", 32, "bold"),
                 fg=FG_TITLE, bg=BG_DARK).pack(pady=(10, 0))
        tk.Label(frame, text="The Witcher Card Game", font=("Segoe UI", 11),
                 fg=FG_DIM, bg=BG_DARK).pack(pady=(0, 5))

        # Subtitle
        tk.Label(frame, text="0.9.24 Open Beta - Private Server",
                 font=("Segoe UI", 9), fg=FG_DIM, bg=BG_DARK).pack(pady=(0, 15))

        # User info card
        username = self.cfg.get("username", "Player")
        info_frame = tk.Frame(frame, bg=BG_CARD, bd=0, highlightthickness=1,
                              highlightbackground="#2a2a4a")
        info_frame.pack(fill="x", pady=(0, 12), ipady=6, ipadx=15)

        info_top = tk.Frame(info_frame, bg=BG_CARD)
        info_top.pack(fill="x", padx=15, pady=(8, 2))

        self.welcome_label = tk.Label(info_top, text=f"Welcome, {username}",
                 font=("Segoe UI", 12), fg=FG_TEXT, bg=BG_CARD)
        self.welcome_label.pack(side="left")

        sign_out_btn = tk.Button(info_top, text="Sign Out", font=("Segoe UI", 8),
                                 bg=BG_INPUT, fg=FG_DIM, relief="flat",
                                 activebackground=BG_DARK, activeforeground=FG_TEXT,
                                 cursor="hand2", command=self.sign_out)
        sign_out_btn.pack(side="right")

        change_name_btn = tk.Button(info_top, text="Change", font=("Segoe UI", 8),
                                     bg=BG_INPUT, fg=FG_DIM, relief="flat",
                                     activebackground=BG_DARK, activeforeground=FG_TEXT,
                                     cursor="hand2", command=self.show_change_username)
        change_name_btn.pack(side="right", padx=(0, 6))

        # User ID row -- needed to sign in on another device. Show + Copy.
        uid_row = tk.Frame(info_frame, bg=BG_CARD)
        uid_row.pack(fill="x", padx=15, pady=(0, 8))
        _uid = self.cfg.get("user_id", "")
        tk.Label(uid_row, text=f"User ID: {_uid}",
                 font=("Segoe UI", 9), fg=FG_DIM, bg=BG_CARD).pack(side="left")
        tk.Button(uid_row, text="Copy", font=("Segoe UI", 8),
                  bg=BG_INPUT, fg=FG_DIM, relief="flat",
                  activebackground=BG_DARK, activeforeground=FG_TEXT,
                  cursor="hand2", command=self._copy_user_id).pack(side="right")

        # Launch status
        self.launch_status = tk.Label(frame, text="", font=("Segoe UI", 9),
                                      fg=FG_DIM, bg=BG_DARK)
        self.launch_status.pack(pady=(0, 8))

        # Play button - large and prominent
        self.play_btn = tk.Button(frame, text="P L A Y", font=("Segoe UI", 14, "bold"),
                                  bg=BTN_BG, fg=BTN_FG, activebackground=ACCENT_HOVER,
                                  activeforeground=BTN_FG, relief="flat", cursor="hand2",
                                  padx=50, pady=10, command=self.start_game)
        self.play_btn.pack(pady=(0, 10))

        # Who is online
        self.online_title = tk.Label(frame, text="", font=("Segoe UI", 10), fg=FG_TEXT, bg=BG_DARK)
        self.online_title.pack(pady=(6, 0))
        self.online_list = tk.Label(frame, text="", font=("Segoe UI", 9), fg=FG_DIM, bg=BG_DARK,
                                    justify="left")
        self.online_list.pack()
        ai_row = tk.Frame(frame, bg=BG_DARK)
        ai_row.pack(side="bottom", pady=(0, 6))
        tk.Label(ai_row, text="If nobody is searching:", font=("Segoe UI", 9), fg=FG_DIM,
                 bg=BG_DARK).pack(side="left", padx=(0, 6))
        self.ai_var = tk.StringVar(value=AI_CHOICES[self.cfg.get("ai_opponents", "offer")])
        ai_menu = tk.OptionMenu(ai_row, self.ai_var, *AI_CHOICES.values(), command=self.change_ai)
        ai_menu.config(font=("Segoe UI", 9), bg=BG_INPUT, fg=FG_TEXT, activebackground=BG_CARD,
                       activeforeground=FG_TEXT, relief="flat", highlightthickness=0)
        ai_menu["menu"].config(font=("Segoe UI", 9), bg=BG_INPUT, fg=FG_TEXT)
        ai_menu.pack(side="left")
        self.visible_var = tk.BooleanVar(value=self.cfg.get("show_online", True))
        tk.Checkbutton(frame, text="Show others when I'm online", variable=self.visible_var,
                       command=self.change_visibility, font=("Segoe UI", 8), fg=FG_DIM, bg=BG_DARK,
                       selectcolor=BG_INPUT, activebackground=BG_DARK, activeforeground=FG_TEXT,
                       highlightthickness=0).pack(side="bottom")
        tk.Label(frame, text="Launcher " + VERSION, font=("Segoe UI", 8), fg=FG_DIM,
                 bg=BG_DARK).pack(side="bottom")
        self.after(200, self.refresh_online)   # not before the window runs
        self.show_update()

    def refresh_online(self):
        host, title, names = self.cfg.get("server_ip", SERVER_IP), self.online_title, self.online_list
        if not title.winfo_exists():
            return

        def done(answer, error):
            if not title.winfo_exists():   # another screen is open by now
                return
            if error:
                title.config(text="Can't reach the server", fg=ERROR_FG)
                names.config(text="")
            else:
                heading, lines = describe_online(answer["players"])
                title.config(text=heading, fg=FG_TEXT)
                names.config(text="\n".join(lines[:6] + (["..."] if len(lines) > 6 else [])))
            title.after(ONLINE_REFRESH_MS, self.refresh_online)

        self.in_background(lambda: ask_server(host, "/online"), done)

    def change_ai(self, text):
        """Takes effect the next time the game starts."""
        self.cfg["ai_opponents"] = next(k for k, v in AI_CHOICES.items() if v == text)
        save_config(self.cfg)

    def change_visibility(self):
        visible = self.visible_var.get()
        body = {"username": self.cfg["username"], "id": self.cfg["user_id"], "visible": visible}

        def done(_answer, error):
            if error:
                self.launch_status.config(text=error, fg=ERROR_FG, wraplength=350)
                self.visible_var.set(not visible)
            else:
                self.cfg["show_online"] = visible
                save_config(self.cfg)

        self.in_background(lambda: ask_server(self.cfg["server_ip"], "/online/visibility", body), done)

    def _copy_user_id(self):
        """Copy the current user_id to the clipboard."""
        try:
            self.clipboard_clear()
            self.clipboard_append(str(self.cfg.get("user_id", "")))
            try:
                self.launch_status.config(text="User ID copied to clipboard.",
                                          fg=SUCCESS_FG)
            except Exception:
                pass
        except Exception:
            pass

    def sign_out(self):
        """Forget the account and return to the sign-in screen. Keeps the game
        folder and the server."""
        for k in ("user_id", "username"):
            self.cfg.pop(k, None)
        save_config(self.cfg)
        if os.path.exists(LOGIN_FILE):
            os.remove(LOGIN_FILE)
        self.show_setup_screen()

    # ── Username Change ───────────────────────────────────────────────────

    def show_change_username(self):
        """Show a dialog to change the username."""
        dialog = tk.Toplevel(self)
        dialog.title("Change Username")
        dialog.configure(bg=BG_DARK)
        dialog.resizable(False, False)
        w, h = 350, 200
        sx = self.winfo_x() + (self.winfo_width() - w) // 2
        sy = self.winfo_y() + (self.winfo_height() - h) // 2
        dialog.geometry(f"{w}x{h}+{sx}+{sy}")
        dialog.transient(self)
        dialog.grab_set()
        dialog.focus_force()

        tk.Label(dialog, text="New Username", font=("Segoe UI", 10),
                 fg=FG_DIM, bg=BG_DARK).pack(anchor="w", padx=20, pady=(15, 2))

        name_var = tk.StringVar(value=self.cfg.get("username", ""))
        name_entry = tk.Entry(dialog, textvariable=name_var, font=("Segoe UI", 12),
                              bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT,
                              relief="flat", bd=0)
        name_entry.pack(fill="x", padx=20, ipady=6)
        name_entry.select_range(0, tk.END)
        name_entry.focus_set()

        status_label = tk.Label(dialog, text="", font=("Segoe UI", 9),
                                fg=FG_DIM, bg=BG_DARK)
        status_label.pack(pady=(5, 0))

        save_btn = tk.Button(dialog, text="Save", font=("Segoe UI", 10, "bold"),
                  bg=BTN_BG, fg=BTN_FG, relief="flat", cursor="hand2",
                  activebackground=ACCENT_HOVER, padx=20, pady=4)
        save_btn.pack(pady=(10, 0))

        def do_change():
            new_name = name_var.get().strip()
            if not new_name:
                status_label.config(text="Username cannot be empty.", fg=ERROR_FG)
                return
            if new_name == self.cfg.get("username"):
                dialog.destroy()
                return

            save_btn.config(state="disabled")
            status_label.config(text="Saving...", fg=FG_DIM)
            dialog.update_idletasks()

            def _do():
                user_id = self.cfg.get("user_id")
                try:
                    result = ask_server(self.cfg["server_ip"], "/change_username",
                                        {"user_id": user_id, "new_username": new_name})["username"]
                    success = True
                except ServerError as e:
                    success, result = False, str(e)
                def _apply():
                    if success:
                        self.cfg["username"] = result
                        save_config(self.cfg)
                        self.welcome_label.config(text=f"Welcome, {result}")
                        dialog.destroy()
                    else:
                        status_label.config(text=result, fg=ERROR_FG)
                        save_btn.config(state="normal")
                self.in_window(_apply)

            threading.Thread(target=_do, daemon=True).start()

        save_btn.config(command=do_change)
        name_entry.bind("<Return>", lambda e: do_change())

    # ── Launcher Update ───────────────────────────────────────────────────

    def _look_for_update(self):
        exe = sys.executable
        if getattr(sys, "frozen", False):
            updater.remove_old(exe)
        self.update_info = updater.find_update(VERSION)
        if self.update_info:
            self.in_window(self.show_update)

    def show_update(self):
        """Offer a found update on the main screen."""
        if not self.update_info or "user_id" not in self.cfg or getattr(self, "update_bar", None) is not None:
            return
        version = ".".join(map(str, self.update_info["version"]))
        self.update_bar = bar = tk.Frame(self, bg=BG_CARD)
        bar.place(relx=0, rely=0, relwidth=1)
        tk.Label(bar, text=f"Version {version} is available", font=("Segoe UI", 9), fg=ACCENT,
                 bg=BG_CARD).pack(side="left", padx=10, pady=4)
        for text, command in (("Later", self.hide_update), ("Update", self.install_update),
                              ("What's new", lambda: webbrowser.open(self.update_info["page"]))):
            tk.Button(bar, text=text, font=("Segoe UI", 8), bg=BG_INPUT, fg=FG_TEXT, relief="flat",
                      cursor="hand2", command=command).pack(side="right", padx=(0, 6), pady=4)

    def hide_update(self):
        self.update_bar.destroy()

    def install_update(self):
        if not game_setup.is_writable(os.path.dirname(sys.executable)):
            webbrowser.open(self.update_info["page"])   # can't replace itself here
            return
        self.hide_update()
        self.play_btn.config(state="disabled", bg="#555555")
        self.launch_status.config(text="Downloading the update...", fg=FG_DIM)

        def done(quit_now, error):
            if quit_now:
                self.destroy()
                return
            self.launch_status.config(text=error, fg=ERROR_FG, wraplength=350)
            self.play_btn.config(state="normal", bg=BTN_BG)

        self.in_background(lambda: updater.install(self.update_info, sys.executable), done)

    # ── Playing ───────────────────────────────────────────────────────────

    def start_game(self):
        gwent = self.cfg.get("gwent_path", "")
        if not validate_gwent_install(gwent):
            self.launch_status.config(text="Gwent.exe was not found. Sign out and select the folder again.",
                                      fg=ERROR_FG, wraplength=350)
            return
        self.play_btn.config(state="disabled", bg="#555555")
        self.launch_status.config(text="Starting...", fg=FG_DIM, wraplength=350)

        def status(text):
            self.in_window(lambda: self.launch_status.config(text=text))

        def work():
            self.prepare_game(gwent, status)
            write_login(self.cfg)
            game = subprocess.Popen([os.path.join(gwent, "Gwent.exe")], cwd=gwent)
            status("Gwent is running")
            self.in_window(self.iconify)
            game.wait()

        def done(_result, error):
            self.deiconify()
            self.launch_status.config(text=error or "Gwent closed", fg=ERROR_FG if error else FG_DIM)
            self.play_btn.config(state="normal", bg=BTN_BG)

        self.in_background(work, done)

    # ── Helpers ───────────────────────────────────────────────────────────

    def _clear(self):
        for widget in self.winfo_children():
            widget.destroy()
        self.update_bar = None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--setup":
        game_setup.main_elevated(sys.argv[2], sys.argv[3])
        return
    app = GwentLauncher()
    if "--updated" in sys.argv:
        app.after(500, updater.confirm_started, sys.executable)
    app.mainloop()


if __name__ == "__main__":
    main()
