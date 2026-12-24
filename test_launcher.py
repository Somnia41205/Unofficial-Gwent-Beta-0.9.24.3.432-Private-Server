"""Tests for the Windows launcher: python test_launcher.py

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
import server  # noqa: E402
import sign_release  # noqa: E402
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
            game_setup.main_elevated(self.game, result)
        with open(result) as f:
            self.assertEqual(json.load(f), {"error": None})
        self.assertEqual(game_setup.todo(self.game), ([], False))

    def test_elevated_part_reports_errors(self):
        result = os.path.join(folder(), "r.json")
        game_setup.main_elevated(self.game, result)
        with open(result) as f:
            self.assertEqual(json.load(f), {"error": None})
        game_setup.main_elevated(folder(), result)
        with open(result) as f:
            self.assertIn("Not a Gwent folder", json.load(f)["error"])


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = server.ThreadedHTTPServer(("127.0.0.1", 0), server.DirectHandler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        launcher.SERVER_PORT = s.server_address[1]

    def test_account_and_visibility(self):
        uid, name = launcher.register_user("127.0.0.1", "Newcomer", False)
        self.assertEqual(name, "Newcomer")
        self.assertEqual(launcher.login_user("127.0.0.1", "newcomer", str(uid)), (uid, "Newcomer"))
        with self.assertRaisesRegex(launcher.ServerError, "do not match"):
            launcher.login_user("127.0.0.1", "Newcomer", "1")
        with self.assertRaisesRegex(launcher.ServerError, "already taken"):
            launcher.register_user("127.0.0.1", "newcomer", False)
        server._last_seen[uid] = time.time()
        player, = launcher.ask_server("127.0.0.1", "/online")["players"]
        self.assertEqual((player["name"], player["status"]), ("Newcomer", "menus"))
        me = {"username": "Newcomer", "id": uid}
        self.assertEqual(launcher.ask_server("127.0.0.1", "/online/visibility", me), {"visible": True})
        launcher.ask_server("127.0.0.1", "/online/visibility", dict(me, visible=False))
        self.assertEqual(launcher.ask_server("127.0.0.1", "/online/visibility", me), {"visible": False})
        self.assertEqual(launcher.ask_server("127.0.0.1", "/online"), {"players": []})

    def test_server_not_there(self):
        with mock.patch.object(launcher, "SERVER_PORT", 1), self.assertRaisesRegex(launcher.ServerError, "No answer"):
            launcher.ask_server("127.0.0.1", "/online")

    def test_online_text(self):
        self.assertEqual(launcher.describe_online([])[0], "Nobody is in the game right now")
        title, lines = launcher.describe_online([{"name": "A", "status": "playing"}, {"name": "B", "status": "searching:quick"}])
        self.assertEqual(title, "2 players online, 1 looking for a match")
        self.assertEqual(lines, ["A \u2013 playing", "B \u2013 looking for a match (casual)"])

    def test_login_for_the_mod(self):
        launcher.write_login({"server_ip": "h", "username": "N", "user_id": 5})
        self.assertTrue(launcher.LOGIN_FILE.startswith(_tmp.name))
        with open(launcher.LOGIN_FILE) as f:
            self.assertEqual(json.load(f), {"server": "h", "username": "N", "user_id": "5"})
        launcher.write_login({"server_ip": "h", "username": "N", "user_id": 5, "ai_opponents": "never"})
        with open(launcher.LOGIN_FILE) as f:
            self.assertEqual(json.load(f)["ai_opponents"], "never")


class Update(unittest.TestCase):
    def setUp(self):
        self.web, self.keys, self.app = folder(), folder(), folder()
        self.exe = put(self.app, "GwentBetaLauncher.exe", data=b"old program")
        handler = type("H", (http.server.SimpleHTTPRequestHandler,), {
            "__init__": lambda s, *a: http.server.SimpleHTTPRequestHandler.__init__(s, *a, directory=self.web),
            "log_message": lambda *a: None})
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.url = "http://127.0.0.1:%d/" % s.server_address[1]
        self.private, public = os.path.join(self.keys, "private.pem"), os.path.join(self.keys, "update_key.pub")
        sign_release.new_key(self.private, public)
        for name, value in (("KEY_FILE", public), ("RELEASES_API", self.url + "latest")):
            p = mock.patch.object(updater, name, value)
            p.start()
            self.addCleanup(p.stop)

    def release(self, tag="v1.2.0", signed_as=None, program=b"new program"):
        path = put(self.web, updater.ASSET, data=program)
        sign_release.sign(self.private, signed_as or tag, path)
        put(self.web, "latest", data=json.dumps({"tag_name": tag, "html_url": "page", "body": "notes", "assets": [
            {"name": n, "browser_download_url": self.url + n} for n in (updater.ASSET, updater.ASSET + ".sig")]}).encode())

    def install(self, came_up):
        class Child:
            def poll(self): return None if came_up else 1
            def kill(self): pass
            def wait(self): pass

        def popen(cmd, env):
            self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            if came_up:
                updater.confirm_started(cmd[0])
            return Child()
        with mock.patch.object(updater.subprocess, "Popen", popen):
            return updater.install(updater.find_update("1.1.0"), self.exe)

    def program(self):
        with open(self.exe, "rb") as f:
            return f.read()

    def test_only_newer_versions(self):
        self.release()
        self.assertEqual(updater.find_update("1.1.9")["version"], (1, 2, 0))
        self.assertIsNone(updater.find_update("1.2.0"))
        self.assertIsNone(updater.find_update("1.10.0"))
        with mock.patch.object(updater, "RELEASES_API", self.url + "missing"):
            self.assertIsNone(updater.find_update("1.0.0"))

    def test_build_without_key_never_updates(self):
        self.release()
        with mock.patch.object(updater, "KEY_FILE", "nowhere"):
            self.assertIsNone(updater.find_update("1.0.0"))

    def test_update_and_tidy_up(self):
        self.release()
        self.assertTrue(self.install(came_up=True))
        self.assertEqual(self.program(), b"new program")
        updater.remove_old(self.exe)
        self.assertEqual(os.listdir(self.app), ["GwentBetaLauncher.exe"])

    def test_goes_back_if_it_does_not_start(self):
        self.release()
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            self.install(came_up=False)
        self.assertEqual((self.program(), os.listdir(self.app)), (b"old program", ["GwentBetaLauncher.exe"]))

    def test_refuses_anything_not_signed_for_this_version(self):
        def refused():
            with self.assertRaisesRegex(RuntimeError, "not genuine"):
                self.install(came_up=True)
            self.assertEqual((self.program(), os.listdir(self.app)), (b"old program", ["GwentBetaLauncher.exe"]))
        self.release()
        put(self.web, updater.ASSET, data=b"tampered")
        refused()
        self.release(signed_as="1.0.0")     # an old release passed off as a new one
        refused()
        self.release()
        put(self.web, updater.ASSET + ".sig", data=b"nonsense")
        refused()


if __name__ == "__main__":
    unittest.main()
