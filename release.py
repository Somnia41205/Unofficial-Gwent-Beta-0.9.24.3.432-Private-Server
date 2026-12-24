"""
Makes a release of the launcher:

    python release.py              tests, builds and signs it; the result is in dist/release
    python release.py --new-keys   once, before the first release

The version is VERSION in launcher.py, the text for the release on GitHub is its part of CHANGELOG.md.

An installed launcher accepts an update only if it is signed with one of the two private keys that
--new-keys makes in the folder "Gwent release keys" in your user folder. Their public halves are in
update_keys.txt and are built into every launcher. Never share the private keys: whoever has one can
send every player a program. Never lose both: installed launchers could not be updated any more.
That's why there is a spare one; keep a copy of it somewhere else.
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import updater

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS = os.path.join(os.path.expanduser("~"), "Gwent release keys")
MAIN_KEY, SPARE_KEY = "release key.pem", "spare key.pem"


def new_keys(folder, public_file):
    if os.path.exists(folder) or os.path.exists(public_file):
        sys.exit("There are keys already. Launchers with those would refuse updates signed with new ones.")
    os.makedirs(folder)
    lines = []
    for name in (MAIN_KEY, SPARE_KEY):
        key = Ed25519PrivateKey.generate()
        with open(os.path.join(folder, name), "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        lines.append(base64.b64encode(key.public_key().public_bytes_raw()).decode() + "\n")
    with open(public_file, "w", encoding="ascii", newline="\n") as f:
        f.writelines(lines)


def manifest(version, program, url, key_file):
    """The contents of update.json for this program."""
    with open(program, "rb") as f:
        data = f.read()
    with open(key_file, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), None)
    text = json.dumps({"version": version, "files": {updater.PROGRAM: {
        "url": url, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}}})
    result = json.dumps({"signed": text, "signatures": [base64.b64encode(key.sign(text.encode())).decode()]}, indent=1)
    updater.read_manifest(result)       # would the launchers accept it?
    return result


def write_server_address():
    """server_host.txt is built into the launcher. It is GWENT_SERVER_HOST, or a copy of server.txt."""
    address, target = os.environ.get("GWENT_SERVER_HOST"), os.path.join(HERE, "server_host.txt")
    if address:
        with open(target, "w", encoding="utf-8") as f:
            f.write(address + "\n")
    else:
        shutil.copy(os.path.join(HERE, "server.txt"), target)


def build(folder):
    write_server_address()
    subprocess.run([sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--distpath", folder,
                    "--workpath", os.path.join(HERE, "build"), "GwentBetaLauncher.spec"], cwd=HERE, check=True)
    return os.path.join(folder, updater.PROGRAM)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--new-keys", action="store_true")
    parser.add_argument("--build-only", action="store_true", help="just the program, without tests and signature")
    args = parser.parse_args()
    if args.new_keys:
        new_keys(KEYS, updater.KEYS_FILE)
        sys.exit(f"Made: {KEYS}\nCopy \"{SPARE_KEY}\" to another place now, for example a USB stick.\n"
                 f"Commit {updater.KEYS_FILE}.")

    folder = os.path.join(HERE, "dist", "release")
    if args.build_only:
        sys.exit("Made: " + build(folder))
    import launcher
    key = next((k for k in (os.path.join(KEYS, n) for n in (MAIN_KEY, SPARE_KEY)) if os.path.exists(k)), None)
    if not key or not updater.built_in_keys():
        sys.exit("Make the keys first: python release.py --new-keys")
    if updater.find_update("0.0.0") and not updater.find_update("0.0.0")["version"] < updater.parse_version(launcher.VERSION):
        sys.exit(f"{launcher.VERSION} is not newer than the published version. Change VERSION in launcher.py.")
    tests = [subprocess.Popen([sys.executable, "-B", t], cwd=HERE) for t in ("test_launcher.py", "deploy/test_server.py")]
    if any([t.wait() for t in tests]):
        sys.exit("A test failed, so nothing was built.")
    shutil.rmtree(folder, ignore_errors=True)
    program = build(folder)
    with open(os.path.join(folder, updater.MANIFEST), "w", encoding="utf-8") as f:
        f.write(manifest(launcher.VERSION, program, f"{updater.RELEASES}/download/v{launcher.VERSION}/{updater.PROGRAM}", key))
    # The server needs a copy, see updater.find_update() and release_is_out() in server.py.
    shutil.copy(os.path.join(folder, updater.MANIFEST), os.path.join(HERE, "deploy", "static"))
    print(f"\nReady in {folder}. On GitHub: draft a new release with the tag v{launcher.VERSION}, add both files,\n"
          "paste its part of CHANGELOG.md, publish. Launchers install it the next time they are started.\n"
          "Then copy deploy/static/update.json to the server, see \"After a release\" in docs/SERVER_SETUP.md.")


if __name__ == "__main__":
    main()
