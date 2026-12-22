"""
Signs a launcher release, so that installed launchers accept it as an update.

    python sign_release.py --new-key <private key file>    once; keep that file safe and private
    python sign_release.py <private key file> <version> dist/GwentBetaLauncher.exe

The first call writes update_key.pub, which has to be committed and is built into
every launcher. The second writes GwentBetaLauncher.exe.sig; upload both files to
a GitHub release tagged v<version>. If the private key is lost, installed launchers
can't update any more. If it is stolen, someone else can update them.
"""

import base64
import os
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import updater


def new_key(private_path, public_path):
    if os.path.exists(private_path) or os.path.exists(public_path):
        sys.exit("A key already exists. Launchers with the old key would refuse updates signed with a new one.")
    key = Ed25519PrivateKey.generate()
    with open(private_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(public_path, "wb") as f:
        f.write(base64.b64encode(key.public_key().public_bytes_raw()))


def sign(private_path, version, exe):
    version = updater.parse_version(version) or sys.exit("The version must look like 1.2.3")
    with open(private_path, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), None)
    signature = base64.b64encode(key.sign(updater.signed_message(version, exe)))
    updater.verify({"version": version}, exe, signature)   # is it the key launchers know?
    with open(exe + ".sig", "wb") as f:
        f.write(signature)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--new-key":
        new_key(sys.argv[2], updater.KEY_FILE)
        print("Private key: %s (never commit or share it)\nPublic key:  %s" % (sys.argv[2], updater.KEY_FILE))
    elif len(sys.argv) == 4:
        sign(*sys.argv[1:])
        print("Signed: " + sys.argv[3] + ".sig")
    else:
        sys.exit(__doc__)
