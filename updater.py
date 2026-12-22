"""
Self-update of the Windows launcher from this project's GitHub releases.

A release needs two files: GwentBetaLauncher.exe and GwentBetaLauncher.exe.sig,
made with sign_release.py. The launcher only accepts a file signed with the key
whose public half (update_key.pub) was built into it. A build without that file,
such as a modded one, never updates itself.
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

from game_setup import BUNDLE_DIR, download_file

RELEASES_API = ("https://api.github.com/repos/Somnia41205/"
                "Unofficial-Gwent-Beta-0.9.24.3.432-Private-Server/releases/latest")
ASSET = "GwentBetaLauncher.exe"
KEY_FILE = os.path.join(BUNDLE_DIR, "update_key.pub")


def parse_version(text):
    """'v1.2.10' -> (1, 2, 10); None if it isn't a plain version."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    return tuple(map(int, m.groups())) if m else None


def signed_message(version, path):
    """What sign_release.py signs. It names the version, so that an old release
    can't be passed off as a new one."""
    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    return ("%s %s %s" % (ASSET, ".".join(map(str, version)), digest)).encode()


def find_update(current):
    """{"version", "notes", "url", "sig_url", "page"} of a newer release, or None.
    Never raises: no internet just means no update."""
    if not os.path.isfile(KEY_FILE):
        return None
    try:
        with urllib.request.urlopen(RELEASES_API, timeout=5) as r:
            release = json.load(r)
        version = parse_version(release["tag_name"])
        assets = {a["name"]: a["browser_download_url"] for a in release["assets"]}
        if version and version > parse_version(current) and ASSET in assets and ASSET + ".sig" in assets:
            return {"version": version, "notes": release.get("body") or "", "page": release["html_url"],
                    "url": assets[ASSET], "sig_url": assets[ASSET + ".sig"]}
    except Exception:
        pass
    return None


def verify(update, path, signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    with open(KEY_FILE, encoding="ascii") as f:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(f.read()))
    try:
        key.verify(base64.b64decode(signature), signed_message(update["version"], path))
    except (InvalidSignature, ValueError):
        raise RuntimeError("The downloaded update is damaged or not genuine. Nothing was changed.") from None


def install(update, exe, progress=None):
    """Download, check and put the new version in place of exe (this program).
    Starts it, and goes back to the old one if it does not come up.
    Returns True if this process should now quit."""
    new, old, started = exe + ".new", exe + ".old", exe + ".started"
    try:
        download_file(update["url"], new, progress)
        with urllib.request.urlopen(update["sig_url"], timeout=30) as r:
            verify(update, new, r.read(4096))
        for leftover in (old, started):
            if os.path.exists(leftover):
                os.remove(leftover)
        os.rename(exe, old)          # allowed while it runs
        try:
            os.rename(new, exe)
        except OSError:
            os.rename(old, exe)
            raise
    finally:
        if os.path.exists(new):
            os.remove(new)

    # A one-file program must not inherit the unpacked files of its parent.
    child = subprocess.Popen([exe, "--updated"], env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
    for _ in range(300):
        if os.path.exists(started):
            return True
        if child.poll() is not None:
            break
        time.sleep(0.1)
    child.kill()
    child.wait()
    os.replace(old, exe)
    raise RuntimeError("The new version did not start, so the old one was kept.")


def confirm_started(exe):
    """Called by the new version once its window is up."""
    open(exe + ".started", "w").close()


def remove_old(exe):
    """Delete what an update left behind; the old version may still be closing."""
    for path in (exe + ".old", exe + ".started"):
        for _ in range(50):
            try:
                if os.path.exists(path):
                    os.remove(path)
                break
            except OSError:
                time.sleep(0.2)
