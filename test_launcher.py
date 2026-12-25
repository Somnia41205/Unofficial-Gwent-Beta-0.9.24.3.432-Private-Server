"""Tests for the launcher: python test_launcher.py

Uses temporary folders, local web servers and made-up accounts. Changes nothing
else on the PC, asks for no permission and opens no visible window.
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.update(GWENT_DATA_DIR=os.path.join(_tmp.name, "server"), GWENT_USE_SQLITE="1",
                  USERPROFILE=os.path.join(_tmp.name, "user"))
os.makedirs(os.environ["GWENT_DATA_DIR"])
sys.path[:0] = [HERE, os.path.join(HERE, "deploy")]
sys.dont_write_bytecode = True

import game_setup  # noqa: E402
import launcher  # noqa: E402
import local_trust  # noqa: E402
import release  # noqa: E402
import server  # noqa: E402
import tray  # noqa: E402
import updater  # noqa: E402


def folder():
    return tempfile.mkdtemp(dir=_tmp.name)


def put(*path, data=b"x"):
    path = os.path.join(*path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class Setup(unittest.TestCase):
    def setUp(self):
        self.game, bundle, old = folder(), folder(), folder()
        put(self.game, "Gwent.exe")
        put(self.game, "Gwent_Data", "Managed", "Assembly-CSharp.dll")
        put(self.game, "version.dll")
        put(self.game, "MelonLoader", "MelonLoader.dll")
        for name in game_setup.GAME_FILES:
            put(bundle, name, data=name.encode())
        self.old = os.path.join(old, "GwentBetaRestoration")
        self.commands = []
        for target, name, value in (
                (game_setup, "BUNDLE_DIR", bundle),
                (game_setup, "SERVICE_EXE", os.path.join(old, "GalaxyCommunication.exe")),
                (game_setup, "SERVICE_BACKUP", os.path.join(old, "GalaxyCommunication.exe.gog_backup")),
                (game_setup, "RUNONCE_KEY", r"SOFTWARE\GwentBetaTestKeyThatDoesNotExist"),
                (local_trust, "SHARED_DIR", self.old),
                (game_setup, "_old_certs", lambda: []),
                (game_setup, "vcredist_missing", lambda: False)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        real = game_setup._run

        def run(*cmd):
            self.commands.append(cmd[:2])
            if cmd[0] == "icacls":
                return real(*cmd)
        p = mock.patch.object(game_setup, "_run", run)
        p.start()
        self.addCleanup(p.stop)

    def test_installs_only_what_is_outdated(self):
        self.assertEqual(game_setup.todo(self.game), (["install the mod"], False))
        game_setup.run(self.game)
        with open(os.path.join(self.game, "Mods", "GwentBetaRestorationMod.dll"), "rb") as f:
            self.assertEqual(f.read(), b"GwentBetaRestorationMod.dll")
        self.assertEqual(game_setup.todo(self.game), ([], False))
        put(self.game, "Mods", "GwentBetaRestorationMod.dll", data=b"older")
        self.assertEqual(game_setup.todo(self.game), (["install the mod"], False))

    def test_everything_to_install_is_built_in(self):
        here = os.path.dirname(os.path.abspath(game_setup.__file__))
        with open(os.path.join(here, "GwentBetaLauncher.spec"), encoding="utf-8") as f:
            spec = f.read()
        for name in game_setup.GAME_FILES:
            source = name if os.path.dirname(name) else "GwentBetaRestorationMod/" + name
            self.assertTrue(os.path.isfile(os.path.join(here, source)), source)
            self.assertIn("('%s'" % (os.path.dirname(name) or source), spec)

    def test_read_only_game_folder(self):
        game_setup.run(self.game)
        path = os.path.join(self.game, "MelonLoader")
        me = subprocess.run("whoami", capture_output=True, text=True).stdout.strip()
        subprocess.run(["icacls", path, "/deny", me + ":(WD,AD)", "/Q"], capture_output=True)
        started = time.time()
        steps, admin = game_setup.todo(self.game)
        self.assertLess(time.time() - started, 2)      # a retry loop here would freeze the launcher
        self.assertEqual((steps, admin), (["let the game save its settings"], True))
        subprocess.run(["icacls", path, "/remove:d", me, "/Q"], capture_output=True)
        game_setup._allow_saving(self.game)
        self.assertIn("(OI)(CI)(M)", subprocess.run(["icacls", path], capture_output=True, text=True).stdout)

    def test_gog_service_is_put_back(self):
        put(game_setup.SERVICE_EXE, data=b"stand-in")
        put(game_setup.SERVICE_BACKUP, data=b"original")
        self.assertEqual(game_setup.leftovers(), ["GOG Galaxy service"])
        game_setup._clean_up()
        with open(game_setup.SERVICE_EXE, "rb") as f:
            self.assertEqual(f.read(), b"original")
        self.assertNotIn(("sc", "delete"), self.commands)
        self.assertEqual(game_setup.leftovers(), [])

    def test_service_of_the_old_launcher_is_removed(self):
        with mock.patch.object(game_setup, "STAND_IN_SHA256", game_setup._sha256(put(game_setup.SERVICE_EXE, data=b"stand-in"))):
            self.assertEqual(game_setup.leftovers(), ["GOG Galaxy service"])
            game_setup._clean_up()
        self.assertIn(("sc", "delete"), self.commands)
        self.assertFalse(os.path.exists(game_setup.SERVICE_EXE))

    def test_real_gog_service_is_left_alone(self):
        put(game_setup.SERVICE_EXE, data=b"GOG's own")
        self.assertEqual(game_setup.leftovers(), [])

    def test_locked_recovery_folder(self):
        for name in ("recover.ps1", "host.crt"):
            path = put(self.old, name)
            # exactly what older versions did: nobody has any access afterwards
            subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", "*S-1-5-32-545:(OI)(CI)RX", "/T", "/Q"],
                           capture_output=True)
            with self.assertRaises(OSError):
                open(path).read()
        self.assertEqual(game_setup.leftovers(), ["network settings"])
        with mock.patch.object(game_setup, "_powershell") as ps:
            game_setup._restore_network()
        self.assertIn("127.0.0.1", ps.call_args[0][0])
        with mock.patch.object(game_setup, "_powershell"):
            game_setup._clean_up()
        self.assertFalse(os.path.exists(self.old))
        self.assertEqual(game_setup.leftovers(), [])

    def test_unknown_files_are_kept_and_not_asked_about_again(self):
        put(self.old, "host.crt")
        put(self.old, "notes.txt")
        self.assertEqual(game_setup.leftovers(), ["a certificate file"])
        game_setup._clean_up()
        self.assertEqual((os.listdir(self.old), game_setup.leftovers()), (["notes.txt"], []))

    def test_permission_is_asked_for_only_once(self):
        """The elevated process must fix what the normal one complained about,
        although every folder looks writable to an administrator."""
        paths = [os.path.join(self.game, f) for f in game_setup.WRITABLE_FOLDERS]
        me = subprocess.run("whoami", capture_output=True, text=True).stdout.strip()
        for path in paths:
            os.makedirs(path, exist_ok=True)
            # like Program Files: this user can only change permissions, not write
            subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", me + ":(RX,WDAC)", "/Q"], capture_output=True)
        game_setup.run(self.game)
        self.assertEqual(game_setup.todo(self.game), (["let the game save its settings"], True))
        result = os.path.join(folder(), "r.json")
        with mock.patch.object(game_setup, "is_writable", lambda f: True):
            game_setup.report_to(result, game_setup.set_up, self.game)
        with open(result) as f:
            self.assertEqual(json.load(f), {"error": None})
        self.assertEqual(game_setup.todo(self.game), ([], False))

    def test_elevated_part_reports_errors(self):
        result = os.path.join(folder(), "r.json")
        game_setup.report_to(result, game_setup.set_up, self.game)
        with open(result) as f:
            self.assertEqual(json.load(f), {"error": None})
        game_setup.report_to(result, game_setup.set_up, folder())
        with open(result) as f:
            self.assertIn("Not a Gwent folder", json.load(f)["error"])

    def test_wine_is_told_to_load_melonloader(self):
        import winreg
        game_setup.run(self.game)
        key = r"Software\GwentBetaTest-%d" % os.getpid()
        with mock.patch.object(game_setup, "in_wine", lambda: True), mock.patch.object(game_setup, "WINE_KEY", key):
            self.assertEqual(game_setup.todo(self.game), (["prepare Wine for MelonLoader"], False))
            try:
                game_setup.run(self.game)
                self.assertEqual(game_setup.todo(self.game), ([], False))
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                    self.assertEqual(winreg.QueryValueEx(k, "version")[0], "native,builtin")
            finally:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        self.assertFalse(game_setup.in_wine())


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = server.ThreadedHTTPServer(("127.0.0.1", 0), server.DirectHandler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        launcher.SERVER_PORT = s.server_address[1]

    def test_account_and_visibility(self):
        account = launcher.register_user("127.0.0.1", "Newcomer", False)
        uid, code = account["user_id"], account["code"]
        self.assertEqual((account["username"], len(code)), ("Newcomer", 16))
        self.assertEqual(launcher.login_user("127.0.0.1", code), account)
        self.assertEqual(launcher.login_user("127.0.0.1", uid), account)        # an older launcher on this PC knows only that
        with self.assertRaisesRegex(launcher.ServerError, "no account with this sign-in code"):
            launcher.login_user("127.0.0.1", "WRONG")
        with self.assertRaisesRegex(launcher.ServerError, "^Username already taken"):
            launcher.register_user("127.0.0.1", "newcomer", False)
        server._last_seen[uid] = time.time()
        player, = launcher.ask_server("127.0.0.1", "/online")["players"]
        self.assertEqual((player["name"], player["status"]), ("Newcomer", "menus"))
        me = {"username": "Newcomer", "id": uid, "code": code}
        self.assertEqual(launcher.ask_server("127.0.0.1", "/online/visibility", me), {"visible": True})
        launcher.ask_server("127.0.0.1", "/online/visibility", dict(me, visible=False))
        self.assertEqual(launcher.ask_server("127.0.0.1", "/online/visibility", me), {"visible": False})
        server.online_players.forget()      # it is worked out only every 2 seconds
        self.assertEqual(launcher.ask_server("127.0.0.1", "/online"), {"players": [], "count": 0, "searching": []})

    def test_server_not_there(self):
        with mock.patch.object(launcher, "SERVER_PORT", 1), self.assertRaisesRegex(launcher.ServerError, "No answer"):
            launcher.ask_server("127.0.0.1", "/online")

    def test_online_text(self):
        self.assertEqual(launcher.describe_online([]), ("Nobody is playing right now.", []))
        title, lines = launcher.describe_online([{"name": "A", "status": "playing"}, {"name": "B", "status": "searching:quick"}])
        self.assertEqual(title, "2 players online")
        self.assertEqual(lines, [("A", "playing"), ("B", "looking for a match (casual)")])
        # B is in both lists, somebody else doesn't want to be seen
        title, lines = launcher.describe_online([{"name": "B", "status": "searching:quick"}],
                                                [{"name": "B", "type": "quick"}, {"name": "", "type": "ranked"}])
        self.assertEqual((title, lines[1:]), ("2 players online", [("Someone", "looking for a match (ranked)")]))
        self.assertEqual(launcher.describe_online([{"name": "A", "status": "menus"}], count=900)[0], "900 players online")

    def test_every_server_has_its_own_account(self):
        # as launchers up to v1.0.3 saved it
        launcher.save_config({"gwent_path": "g", "server_ip": "first", "username": "N", "user_id": 5})
        cfg = launcher.load_config()
        self.assertFalse(launcher.use_server(cfg, "second"))
        self.assertNotIn("user_id", cfg)
        launcher.use_account(cfg, {"username": "M", "user_id": 6, "code": "C6"})
        launcher.use_account(cfg, {"username": "O", "user_id": 7, "code": "C7"})
        self.assertTrue(launcher.use_server(cfg, "first"))
        self.assertEqual((cfg["username"], cfg["user_id"], cfg.get("code"), cfg["server_ip"]), ("N", 5, None, "first"))
        launcher.save_config(cfg)
        cfg = launcher.load_config()
        self.assertTrue(launcher.use_server(cfg, "second"))
        self.assertEqual((cfg["username"], cfg["user_id"], cfg["code"], cfg["gwent_path"]), ("O", 7, "C7", "g"))
        launcher.use_account(cfg, {"username": "M2", "user_id": 6, "code": "C6"})       # renamed
        self.assertEqual([a["username"] for a in launcher.accounts(cfg)], ["M2", "O"])

    def test_login_for_the_mod(self):
        cfg = {"server_ip": "h", "username": "N", "user_id": 5}
        login = {"server": "h", "username": "N", "user_id": "5"}
        self.assertTrue(launcher.LOGIN_FILE.startswith(_tmp.name))
        for more in ({}, {"code": "C", "ai_opponents": "never"}):
            launcher.write_login({**cfg, **more})
            with open(launcher.LOGIN_FILE) as f:
                self.assertEqual(json.load(f), {**login, **more})


class Tray(unittest.TestCase):
    def test_the_launcher_runs_only_once(self):
        """Without an icon: that would be seen."""
        import ctypes
        from ctypes import wintypes
        name, opened = os.path.join(_tmp.name, "config"), []
        self.assertFalse(tray.bring_forward(name))
        first = tray.Tray(name, launcher.ui.resource("launcher.ico"), "Test", lambda: opened.append(1), None)
        try:
            self.assertTrue(first.window and first.icon.icon)
            self.assertFalse(tray.bring_forward("another user's"))
            self.assertTrue(tray.bring_forward(name))
            message = wintypes.MSG()
            while tray.user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                tray.user32.DispatchMessageW(ctypes.byref(message))
            self.assertEqual(opened, [1])
        finally:
            first.close()
        self.assertFalse(tray.bring_forward(name))


class Update(unittest.TestCase):
    def setUp(self):
        self.web, self.app = folder(), folder()
        self.exe = put(self.app, "GwentBetaLauncher.exe", data=b"old program")
        handler = type("H", (http.server.SimpleHTTPRequestHandler,), {
            "__init__": lambda s, *a: http.server.SimpleHTTPRequestHandler.__init__(s, *a, directory=self.web),
            "log_message": lambda *a: None})
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.address = "127.0.0.1:%d" % s.server_address[1]
        self.keys, public = os.path.join(folder(), "keys"), os.path.join(folder(), "update_keys.txt")
        release.new_keys(self.keys, public)
        for name, value in (("KEYS_FILE", public), ("RELEASES", f"http://{self.address}/releases")):
            p = mock.patch.object(updater, name, value)
            p.start()
            self.addCleanup(p.stop)

    def release(self, version="2.1.0", key=release.MAIN_KEY, place="releases/latest/download", program=b"new program"):
        path = put(self.web, "program.exe", data=program)
        put(self.web, place, updater.MANIFEST, data=release.manifest(
            version, path, f"http://{self.address}/program.exe", os.path.join(self.keys, key)).encode())

    def find(self, current="2.0.0"):
        found = updater.find_update(current, self.address)
        return found and ".".join(map(str, found["version"]))

    def install(self, came_up=True, hidden=False):
        class Child:
            def poll(self): return None if came_up else 1
            def kill(self): pass
            def wait(self): pass

        def popen(cmd, env):
            self.assertEqual(cmd, [self.exe, "--updated"] + ["--hidden"] * hidden)
            self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            if came_up:
                updater.confirm_started(cmd[0])
            return Child()
        with mock.patch.object(updater.subprocess, "Popen", popen):
            updater.install(updater.find_update("2.0.0"), self.exe, hidden=hidden)

    def program(self):
        with open(self.exe, "rb") as f:
            return f.read()

    def test_only_newer_versions(self):
        self.assertIsNone(self.find())      # nothing there yet
        self.release()
        self.assertEqual(self.find("2.0.9"), "2.1.0")
        self.assertIsNone(self.find("2.1.0"))
        self.assertIsNone(self.find("2.10.0"))

    def test_the_game_server_knows_it_too(self):
        self.release("2.2.0", place="")
        self.assertEqual(self.find(), "2.2.0")      # GitHub has nothing
        self.release("2.1.0")
        self.assertEqual(self.find(), "2.2.0")      # GitHub is behind
        self.release("2.3.0")
        self.assertEqual(self.find(), "2.3.0")

    def test_build_without_keys_never_updates(self):
        self.release()
        with mock.patch.object(updater, "KEYS_FILE", "nowhere"):
            self.assertIsNone(self.find())

    def test_the_spare_key_works(self):
        self.release(key=release.SPARE_KEY)
        self.assertEqual(self.find(), "2.1.0")

    def test_new_entries_are_ignored(self):
        """What a later release.py might add must not stop the launchers that are out there."""
        self.release()
        path = os.path.join(self.web, "releases", "latest", "download", updater.MANIFEST)
        with open(path) as f:
            outer = json.load(f)
        text = json.loads(outer["signed"])
        text["mods"] = {"x": 1}
        text["files"]["other.zip"] = {"url": "u"}
        from cryptography.hazmat.primitives import serialization
        with open(os.path.join(self.keys, release.MAIN_KEY), "rb") as f:
            key = serialization.load_pem_private_key(f.read(), None)
        text = json.dumps(text)
        signature = release.base64.b64encode(key.sign(text.encode())).decode()
        put(path, data=json.dumps({"signed": text, "signatures": ["bm90IG9uZQ==", signature], "more": []}).encode())
        self.assertEqual(self.find(), "2.1.0")

    def test_update_and_tidy_up(self):
        self.release()
        self.install(hidden=True)
        self.assertEqual(self.program(), b"new program")
        updater.remove_old(self.exe)
        self.assertEqual(os.listdir(self.app), ["GwentBetaLauncher.exe"])

    def test_goes_back_if_it_does_not_start(self):
        self.release()
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            self.install(came_up=False)
        self.assertEqual((self.program(), os.listdir(self.app)), (b"old program", ["GwentBetaLauncher.exe"]))
        # Windows doesn't even start it, this time for real: it isn't a program
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            updater.install(updater.find_update("2.0.0"), self.exe)
        self.assertEqual((self.program(), os.listdir(self.app)), (b"old program", ["GwentBetaLauncher.exe"]))

    def test_refuses_what_is_not_genuine(self):
        self.release()
        put(self.web, "program.exe", data=b"tampered!!!")
        with self.assertRaisesRegex(RuntimeError, "damaged"):
            self.install()
        self.assertEqual((self.program(), os.listdir(self.app)), (b"old program", ["GwentBetaLauncher.exe"]))
        path = os.path.join(self.web, "releases", "latest", "download", updater.MANIFEST)
        with open(path) as f:
            text = f.read()
        put(path, data=text.replace("2.1.0", "9.9.9").encode())
        self.assertIsNone(self.find())
        real, public = self.keys, os.path.join(folder(), "k")       # somebody else's keys
        self.keys = os.path.join(folder(), "keys")
        release.new_keys(self.keys, public)
        with mock.patch.object(updater, "KEYS_FILE", public):
            self.release()
        self.assertIsNone(self.find())


class Window(unittest.TestCase):
    """Every page, operated like a player does, without showing the window."""
    windows = []        # Python must not clean one up in another thread

    def setUp(self):
        s = server.ThreadedHTTPServer(("127.0.0.1", 0), server.DirectHandler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.game = folder()
        put(self.game, "Gwent.exe")
        put(self.game, "Gwent_Data", "Managed", "Assembly-CSharp.dll")
        for name in (launcher.CONFIG_FILE, launcher.LOG_FILE):
            if os.path.exists(name):
                os.remove(name)
        self.errors = []
        for target, name, value in (
                (launcher, "SERVER_PORT", s.server_address[1]), (launcher, "COMMUNITY", "127.0.0.1"),
                (launcher, "THIS_PC", "this pc"), (launcher, "find_gwent", lambda: self.game),
                (launcher.Launcher, "deiconify", lambda w: None), (launcher.Launcher, "prepare_game", lambda w, g: None),
                (launcher.host, "firewall_open", lambda: False), (launcher.tray, "Tray", mock.MagicMock()),
                (launcher.host.Server, "answers", staticmethod(lambda: False)),     # a real one may be running on this PC
                (launcher.Launcher, "report_callback_exception", lambda w, *error: self.errors.append(error))):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.app = launcher.Launcher()
        self.windows.append(self.app)
        self.addCleanup(self.app.destroy)
        self.addCleanup(lambda: self.assertEqual(self.errors, []))

    def until(self, condition):
        deadline = time.time() + 15
        while not condition():
            self.assertLess(time.time(), deadline, "waited in vain: " + repr(self.app.status))
            self.app.update()
            time.sleep(0.01)

    def control(self, kind, text=None):
        """The first control of this kind, or the button or link with this text."""
        return next(c for c in self.app.canvas.controls if isinstance(c, kind) and (
            text is None or self.app.canvas.itemcget(c.label, "text") == text))

    def button(self, text):
        return self.control(launcher.ui.Button, text)

    def link(self, text):
        return self.control(launcher.ui.Link, text)

    def field(self):
        return next(c for c in self.app.canvas.controls if isinstance(c, launcher.ui.Field) and c.enabled)

    def choice(self, value):
        """The one that has this value to choose."""
        return next(c for c in self.app.canvas.controls if isinstance(c, launcher.ui.Choice) and value in c.values)

    def texts(self):
        c = self.app.canvas
        return "\n".join(c.itemcget(i, "text") for i in c.find_all() if c.type(i) == "text" and c.itemcget(i, "state") != "hidden")

    def with_account(self, page, name="Somebody"):
        account = launcher.register_user("127.0.0.1", name, False)
        self.app.cfg.update(gwent_path=self.game, server_ip="127.0.0.1")
        launcher.use_account(self.app.cfg, account)
        launcher.save_config(self.app.cfg)
        self.app.show(page)
        return account

    def test_from_the_first_start_to_playing(self):
        self.assertEqual(self.app.page, "setup")
        self.button("Install").press()
        self.assertEqual((self.app.status[0], self.app.trouble), ("Enter a name.", False))
        name = [c for c in self.app.canvas.controls if isinstance(c, launcher.ui.Field)][-1]
        name.set("Window player")
        self.button("Install").press()
        self.until(lambda: self.app.page == "play")
        self.assertIn("Window player on the community server", self.texts())
        self.until(lambda: "Nobody is playing right now." in self.texts())
        uid, code = self.app.cfg["user_id"], self.app.cfg["code"]

        started = []

        class Game:
            def __init__(self, cmd, cwd): started.append(cmd)
            def wait(self): return 0
        with mock.patch.object(launcher.subprocess, "Popen", Game), mock.patch.object(self.app, "iconify"):
            self.button("Play").press()
            self.assertFalse(self.button("Playing").enabled)    # not twice
            self.until(lambda: self.app.busy is None)
        self.assertEqual(started, [[os.path.join(self.game, "Gwent.exe")]])
        with open(launcher.LOGIN_FILE) as f:
            self.assertEqual(json.load(f), {"server": "127.0.0.1", "username": "Window player", "user_id": str(uid), "code": code})

        self.app.show("settings")
        self.field().set("New name")
        self.button("Change").press()
        self.until(lambda: self.app.status[0] == "Your name is now New name.")
        self.control(launcher.ui.Check).press()
        self.until(lambda: launcher.ask_server("127.0.0.1", "/online/visibility", self.app.me()) == {"visible": False})
        self.app.show("settings")
        check = self.control(launcher.ui.Check)
        self.until(lambda: not check.value)        # the server remembers it

    def test_another_account_and_back(self):
        first = self.with_account("settings", "First one")
        self.link("Copy sign-in code").press()
        self.until(lambda: self.app.status[0].startswith("Copied."))
        self.assertEqual(self.app.clipboard_get(), first["code"])

        self.link("Use another account").press()
        self.assertEqual(self.choice("new").values, ["new", "old"])     # not the one in use
        self.field().set("Second one")
        self.button("Continue").press()
        self.until(lambda: self.app.page == "play")
        self.assertEqual(self.app.cfg["username"], "Second one")

        self.app.show("setup")
        self.assertEqual(self.choice("new").value, first["user_id"])    # nothing has to be remembered
        self.choice("new").set("old")
        self.field().set("nonsense")
        self.button("Continue").press()
        self.until(lambda: "no account with this sign-in code" in self.app.status[0])
        self.assertTrue(self.link("Copy report").enabled)
        self.field().set(" %s " % first["code"].lower())
        self.button("Continue").press()
        self.until(lambda: self.app.page == "play")
        self.assertEqual((self.app.cfg["username"], [a["username"] for a in launcher.accounts(self.app.cfg)]),
                         ("First one", ["First one", "Second one"]))

    def test_another_server_and_back(self):
        self.with_account("settings", "Traveller")
        servers = self.choice("this pc")
        self.assertEqual(servers.value, "127.0.0.1")
        servers.set("")
        address = [c for c in self.app.canvas.controls if isinstance(c, launcher.ui.Field)][-1]
        address.set("elsewhere.example")
        self.button("Use").press()
        self.assertEqual(self.app.page, "setup")            # no account there yet
        self.assertIn("Account on elsewhere.example", self.texts())
        self.link("Back").press()
        self.assertEqual((self.app.page, self.app.cfg["server_ip"], self.app.cfg["username"]), ("play", "127.0.0.1", "Traveller"))

    def test_in_line_when_the_server_is_too_busy(self):
        account = self.with_account("play", "Patient")
        busy = launcher.ServerError("Very many players")
        busy.busy = True
        answers = [busy, busy, account]
        with mock.patch.object(launcher, "login_user", side_effect=answers) as login, mock.patch.object(launcher.random, "uniform", lambda a, b: .3), \
                mock.patch.object(launcher, "start_game", return_value=mock.Mock(wait=lambda: 0)) as start, mock.patch.object(self.app, "iconify"):
            self.button("Play").press()
            self.until(lambda: "You're in line" in self.app.status[0])
            self.until(lambda: start.called and self.app.busy is None)
        self.assertEqual(login.call_count, 3)

    def test_an_account_the_server_does_not_know(self):
        self.app.cfg.update(gwent_path=self.game, server_ip="127.0.0.1")
        launcher.use_account(self.app.cfg, {"username": "Nobody", "user_id": 1})
        self.app.show("play")
        with mock.patch.object(launcher.subprocess, "Popen") as popen:
            self.button("Play").press()
            self.until(lambda: self.app.busy is None)
        popen.assert_not_called()
        self.assertEqual(self.app.status, ("Username and user ID do not match", launcher.ui.RED))
        self.assertEqual((self.app.page, self.choice("old").value), ("setup", "old"))

    def test_report(self):
        account = self.with_account("settings", "Reporter")
        put(self.game, "MelonLoader", "Latest.log", data=b"first line\n(Filename: noise)\nSystem.Exception: boom\n" + b"later\n" * 60 +
            ("%s %s %s\\x" % (account["code"], account["user_id"], os.environ["USERPROFILE"])).encode())
        self.app.fail("Something broke.")
        self.link("Copy report").press()
        self.until(lambda: self.app.status[0].startswith("Report copied."))
        text = self.app.clipboard_get()
        for part in ("Gwent launcher " + launcher.VERSION, "Server: 127.0.0.1, answers", "Player: Reporter", "Something broke.",
                     "System.Exception: boom", "<code> <ID> <home>\\x", "Still to do: "):
            self.assertIn(part, text)
        for secret in (account["code"], str(account["user_id"]), os.environ["USERPROFILE"], "first line", "noise"):
            self.assertNotIn(secret, text)

    def test_somebody_looks_for_a_match(self):
        self.with_account("play", "Listener")
        told = self.app.tray.tell
        self.app.tell_searching([{"name": "Listener", "type": "quick"}])        # that's me
        told.assert_not_called()
        for _ in range(2):      # not again while they go on
            self.app.tell_searching([{"name": "Ola", "type": "ranked"}, {"name": "", "type": "quick"}])
        told.assert_called_once_with("Ola is looking for a match (ranked).\nSomeone is looking for a match (casual).")
        self.app.cfg["tell_searching"] = False
        self.app.tell_searching([{"name": "Berta", "type": "ranked"}])
        self.assertEqual(told.call_count, 1)

    def test_closing_the_window(self):
        self.with_account("settings", "Closer")
        self.control(launcher.ui.Check, "Keep running in the background when I close this window").press()
        self.assertTrue(launcher.load_config()["background"])
        with mock.patch.object(self.app, "destroy") as destroy:
            self.app.close()
            destroy.assert_not_called()
            self.app.tray.show.return_value = False     # no place for the icon: nobody could open it again
            self.app.close()
            destroy.assert_called_once()

    def test_updates_only_if_wanted(self):
        self.with_account("settings", "Updater")
        with mock.patch.object(launcher.updater, "install", side_effect=RuntimeError("no luck")) as install, \
                mock.patch.object(launcher.game_setup, "is_writable", lambda f: True):
            self.control(launcher.ui.Check, "Install updates automatically (recommended)").press()
            self.app.newer = {"version": (9, 0, 0)}
            self.app.install_update()
            install.assert_not_called()
            self.app.show("play")
            self.link("Install version 9.0.0").press()          # asked for
            self.until(lambda: self.app.status[0] == "no luck")
            self.app.show("settings")
            self.app.failed = None
            self.control(launcher.ui.Check, "Install updates automatically (recommended)").press()
            self.until(lambda: install.call_count == 2)         # at once
            self.until(lambda: self.app.busy is None)
            self.app.install_update()                           # not again after it failed
            self.assertEqual(install.call_count, 2)

    def test_hosting(self):
        self.with_account("host", "Hostess")
        self.until(lambda: "Windows may still block friends." in self.texts())
        self.assertIn("Your server is off.", self.texts())
        self.control(launcher.ui.Check).press()
        self.choice("always").set("always")
        data = launcher.server_data(self.app.cfg)
        self.assertTrue(data.startswith(_tmp.name))
        self.assertEqual(launcher.host.load_settings(data), {"ranked_ai": False, "holiday": "always"})
        with mock.patch.object(self.app.server, "start", side_effect=RuntimeError("Another program uses port 7777.")):
            self.button("Start").press()
            self.until(lambda: "port 7777" in self.texts())
        with mock.patch.object(launcher.host.Server, "answers", staticmethod(lambda: True)), mock.patch.object(self.app.server, "start") as start:
            self.button("Start").press()
            self.until(lambda: "already running a server" in self.texts())
            start.assert_not_called()

    def test_keyboard(self):
        canvas = self.app.canvas
        seen = []
        for _ in canvas.controls:
            canvas._next(1)
            seen.append(canvas.current)
        self.assertEqual(set(seen), {c for c in canvas.controls if c.enabled})


if __name__ == "__main__":
    unittest.main()
