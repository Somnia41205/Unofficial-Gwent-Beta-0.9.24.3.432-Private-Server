"""
The launcher's self-update.

Every release on GitHub has a file update.json, made and signed by release.py: which version this
is and where the program can be found. A launcher only accepts one that was signed with a key built
into it (update_keys.txt). A build without that file, such as a modded one, never updates itself.

Installed launchers read update.json, so this can't change any more:

    {"signed": "<text>", "signatures": ["<ed25519 signature of the text, base64>", ...]}
    the text is JSON: {"version": "2.0.1", "files": {"GwentBetaLauncher.exe": {"url", "size", "sha256"}}}

New entries can be added; launchers ignore what they don't know.
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from game_setup import BUNDLE_DIR, download_file, open_url

RELEASES = "https://github.com/Somnia41205/Unofficial-Gwent-Beta-0.9.24.3.432-Private-Server/releases"
MANIFEST = "update.json"
PROGRAM = "GwentBetaLauncher.exe"
KEYS_FILE = os.path.join(BUNDLE_DIR, "update_keys.txt")


def parse_version(text):
    """'2.0.10' -> (2, 0, 10)"""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not m:
        raise ValueError("not a version: " + text)
    return tuple(map(int, m.groups()))


def built_in_keys():
    """The public keys, one per line: the usual one and a spare one."""
    try:
        with open(KEYS_FILE, encoding="ascii") as f:
            return [base64.b64decode(line) for line in f if line.strip()]
    except OSError:
        return []


def read_manifest(data):
    """{"version": (2, 0, 1), "url", "size", "sha256"} from the bytes of an update.json.
    Raises if it isn't genuine."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    outer = json.loads(data)
    text = outer["signed"].encode()
    for key in built_in_keys():
        for signature in outer["signatures"]:
            try:
                Ed25519PublicKey.from_public_bytes(key).verify(base64.b64decode(signature), text)
            except (InvalidSignature, ValueError):
                continue
            signed = json.loads(text)
            return {"version": parse_version(signed["version"]), **signed["files"][PROGRAM]}
    raise ValueError("not signed with a known key")


def find_update(current, server=None):
    """The newest version if it is newer than current, otherwise None, also without internet.
    server ("host:port") is asked as well: should the project have to leave GitHub one day, that
    is how installed launchers learn where it went."""
    if not built_in_keys():
        return None
    found = []
    for url in (f"{RELEASES}/latest/download/{MANIFEST}", server and f"http://{server}/{MANIFEST}"):
        try:
            with open_url(url, timeout=8) as r:
                found.append(read_manifest(r.read(100_000)))
        except Exception:
            pass    # not there, or not genuine
    newest = max(found, key=lambda u: u["version"], default=None)
    return newest if newest and newest["version"] > parse_version(current) else None


def _patiently(function, *args):
    """A virus scanner may still be looking at a new file."""
    for attempt in range(40):
        try:
            return function(*args)
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.25)


def install(update, exe, progress=None, hidden=False):
    """Download the update, check it and put it in place of exe (this program). Starts it, without its
    window if hidden, and goes back to the old one if it does not come up. When this returns, this
    process should quit."""
    new, old, started = exe + ".new", exe + ".old", exe + ".started"
    try:
        download_file(update["url"], new, progress)
        with open(new, "rb") as f:
            data = f.read()
        if len(data) != update["size"] or hashlib.sha256(data).hexdigest() != update["sha256"]:
            raise RuntimeError("The downloaded update is damaged. Nothing was changed.")
        for leftover in (old, started):
            if os.path.exists(leftover):
                _patiently(os.remove, leftover)
        os.rename(exe, old)          # allowed while it runs
        try:
            _patiently(os.rename, new, exe)
        except OSError:
            os.rename(old, exe)
            raise
    finally:
        if os.path.exists(new):
            _patiently(os.remove, new)

    if not _comes_up([exe, "--updated"] + ["--hidden"] * hidden, started):
        _patiently(os.replace, old, exe)
        raise RuntimeError("The new version did not start, so the old one was kept.")


def _comes_up(command, started):
    """Start the new version and wait until it says so in the file started. These arguments are fixed:
    installed launchers start every later version with them."""
    try:
        # A one-file program must not inherit the unpacked files of its parent.
        child = subprocess.Popen(command, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
    except OSError:     # not a program, or a virus scanner doesn't let it
        return False
    for _ in range(600):
        if os.path.exists(started):
            return True
        if child.poll() is not None:
            break
        time.sleep(0.1)
    child.kill()
    child.wait()
    return False


def confirm_started(exe=sys.executable):
    """Called by the new version once its window is up."""
    open(exe + ".started", "w").close()


def remove_old(exe=sys.executable):
    """Delete what an update left behind; the old version may still be closing."""
    for path in (exe + ".old", exe + ".started"):
        if os.path.exists(path):
            try:
                _patiently(os.remove, path)
            except OSError:
                pass
