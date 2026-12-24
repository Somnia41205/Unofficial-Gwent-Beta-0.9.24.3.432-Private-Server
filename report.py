"""
"Copy report": what somebody who helps a player needs to know, as text to paste into a message.
The sign-in code, the user ID and the name of the Windows user are left out.
"""

import glob
import os
import platform
import re
import time

import game_setup

LINES, LONGEST = 40, 300        # of each log, and of a line


def make(cfg, version, launcher_log, server_log, server_state):
    gwent = cfg.get("gwent_path", "")
    parts = ["Gwent launcher %s on %s" % (version, _system()),
             "Server: %s, %s" % (cfg.get("server_ip"), server_state),
             "Player: %s" % cfg.get("username"),
             "Game: " + (gwent or "not chosen")]
    if gwent:
        parts += _game(gwent)
    locallow = os.path.dirname(os.path.dirname(launcher_log))
    for title, path in (("Launcher", launcher_log), ("Mod", os.path.join(gwent, "MelonLoader", "Latest.log")),
                        ("Game", os.path.join(locallow, "output_log.txt")), ("Crash", _newest_crash(locallow)),
                        ("Own server", server_log)):
        if path and os.path.isfile(path):
            parts.append("\n--- %s, %s" % (title, _age(path)))
            parts += _first(path) if title == "Crash" else _last(path)
    return _private("\n".join(parts), cfg)


def _system():
    if game_setup.in_wine():
        import ctypes
        version = ctypes.windll.ntdll.wine_get_version
        version.restype = ctypes.c_char_p
        return "Wine " + version().decode()
    return "Windows " + platform.version()


def _game(gwent):
    def size(*path):
        path = os.path.join(gwent, *path)
        return "%s %s" % (os.path.basename(path), os.path.getsize(path) if os.path.isfile(path) else "missing")

    def files(folder):
        path = os.path.join(gwent, folder)
        return "%s: %s" % (folder, ", ".join(sorted(os.listdir(path))) if os.path.isdir(path) else "missing")
    steps, admin = game_setup.todo(gwent)
    return ["  " + size("Gwent.exe") + ", " + size("Gwent_Data", "Managed", "Assembly-CSharp.dll"),
            "  " + files("Mods"), "  " + files("Plugins"),
            "  Still to do: %s%s" % ("; ".join(steps) or "nothing", " (as administrator)" if admin else "")]


def _age(path):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))


def _newest_crash(locallow):
    return max(glob.glob(os.path.join(locallow, "Crashes", "*", "error.log")), key=os.path.getmtime, default=None)


def _lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = [line.rstrip()[:LONGEST] for line in f]
    # Unity writes this after every single message.
    return [line for line in lines if line and not line.startswith("(Filename:")]


def _first(path):
    return _lines(path)[:8]


def _last(path):
    """The end, and what went wrong before it."""
    lines = _lines(path)
    wrong = [line for line in lines[:-LINES] if re.search(r"exception|error|crash", line, re.I)][-15:]
    return wrong + ["..."] * bool(wrong) + lines[-LINES:]


def _private(text, cfg):
    for value, name in ((cfg.get("code"), "<code>"), (cfg.get("user_id"), "<ID>")):
        if value:
            text = text.replace(str(value), name)
    home = os.environ.get("USERPROFILE", "")
    if home:
        for path in (home, home.replace("\\", "/"), home.replace("\\", "\\\\")):
            text = re.sub(re.escape(path), "<home>", text, flags=re.I)
    return text
