# Unofficial Gwent Beta Restoration

A project to restore offline and online functionality to Gwent's Beta version, currently focused on v0.9.24.3.432.

A mod connects the game to a private server that stands in for the now-defunct one. The launcher sets
everything up, keeps itself up to date if you like and can also run a server on your own PC.

## To play
- You need your own version of exactly Gwent 0.9.24.3.432 to be able to play. Make sure it is unmodified.
- Download `GwentBetaLauncher.exe` from the [latest release](../../releases/latest) and run it. It is the same
  file for everything: Windows, Linux and Steam Deck (with Proton), playing and hosting.

See the [**Player Guide**](docs/PLAYER_GUIDE.md) for a walkthrough, and [**Features**](docs/FEATURES.md) for what's available.

Join the Discord server to find games at https://discord.gg/vQJKnxKXG

## Host your own server

The page **Host** in the launcher runs a server on your PC, see the [**Host Guide**](docs/HOST_GUIDE.md).
[**SERVER_SETUP.md**](docs/SERVER_SETUP.md) is a step-by-step guide for a server on a free cloud VPS.

## Building the launcher

You need Python 3.12 on Windows and `pip install pyinstaller pillow cryptography certifi websockets`. Write the
address of your server into `server.txt`, then:

- `python release.py --build-only` makes `dist/release/GwentBetaLauncher.exe`.
- `python release.py` also runs the tests and signs the result, so that installed launchers update to it. The
  first lines of [release.py](release.py) explain the keys.
- `python test_launcher.py` and `python deploy/test_server.py` run the tests.
