# Unofficial Gwent Beta Restoration

A project to restore offline and online functionality to Gwent's Beta version, currently focused on v0.9.24.3.432.

A mod connects the game to a private server that replaces the now-defunct one. The launcher installs the mod and can also host a server.

## To play
- You need your own version of exactly Gwent 0.9.24.3.432 to be able to play. Make sure it is unmodified.
- Download and run `GwentBetaLauncher.exe` from the [latest release](../../releases/latest). Linux and Steam Deck use the same file through Proton.

See the [**Player Guide**](docs/PLAYER_GUIDE.md) for a walkthrough, [**Features**](docs/FEATURES.md) for what's available and the
[**Changelog**](CHANGELOG.md) for what's new.

Join the Discord server to find games at https://discord.gg/vNwjyqMYhd

## Host your own server

On your own PC: the **Host** page in the launcher, see the [**Host Guide**](docs/HOST_GUIDE.md).
On a free cloud VPS: [**SERVER_SETUP.md**](docs/SERVER_SETUP.md).

## Building the launcher

Needs Python 3.12 on Windows and `pip install pyinstaller pillow cryptography certifi websockets`. Put your server's address into `server.txt`.

- `python release.py --build-only` → `dist/release/GwentBetaLauncher.exe`
- `python release.py` also runs the tests and signs it for auto updates, see the top of [release.py](release.py) for the keys
- Tests only: `python test_launcher.py` and `python deploy/test_server.py`
