# Third-Party Components & Attribution

This project bundles the following third-party software. Each is distributed under its own license.

- **Python** and its standard library (PSF License), **Pillow** (MIT-CMU), **cryptography** (Apache-2.0 / BSD),
  **certifi** (MPL-2.0) and **websockets** (BSD-3-Clause), built into the launcher with **PyInstaller** (GPL with an
  exception for the programs it makes).
- **MelonLoader** (Apache-2.0) and the Microsoft Visual C++ runtime are not bundled. The launcher downloads them from
  their makers when they are missing.

The pictures of the launcher are drawn by `art/make_art.py` and belong to this project.

## Game data (CD PROJEKT RED)

`rewards.json` and related game content are property of CD PROJEKT RED and are NOT covered by this project's license.
Included only so the restoration server can function. Card data is never included; it is read from the player's own game.
