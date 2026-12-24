# Playing on a Private Server

A quick guide to the **Gwent Beta** launcher. You need two things:

- The complete vanilla game files of **Gwent v0.9.24.3.432**. The launcher doesn't download them.
- `GwentBetaLauncher.exe` from the [latest release](../../../releases/latest)

---

## First time

### Windows

1. **Open `GwentBetaLauncher.exe`.** It doesn't need to run as administrator. Windows asks for permission once if
   the launcher has to add files to a protected game folder, or to remove what an older launcher left behind.
2. **Your game:** if it wasn't found, click **Browse** and choose the folder with `Gwent.exe`.
3. **Server:** leave it on **Community** to meet most players. **This PC** starts a server of your own. **Other** is
   for the server of a friend, who tells you the address.
4. **Player name:** choose one, and leave the switch below on unless you want to start without cards.
5. Click **Install and play**, then **PLAY**.

### Linux and Steam Deck

It is the same file. Proton, the part of Steam that runs Windows games, starts it and brings Vulkan along. You don't
need a password or a terminal.

1. On a Steam Deck, switch to **Desktop Mode**. Download `GwentBetaLauncher.exe`.
2. In Steam: **Games → Add a Non-Steam Game to My Library → Browse**, choose the file.
3. Right-click the new entry → **Properties → Compatibility** → tick **Force the use of a specific Steam Play
   compatibility tool** and choose the newest Proton.
4. Start it and go on as on Windows. Your files are on drive **Z:**, for example `Z:\home\deck\...`.

This way is new in version 2.0. If something doesn't work, tell us on Discord. The Linux launcher of v1.0.3 can still
play in the meantime.

Lutris, Bottles and Heroic work the same way. With plain Wine, install DXVK as well, or the game may run slowly.

---

## After the first time

Open the launcher and press **PLAY**. It installs new versions of itself and of the mod on its own.

**Settings** shows your **User ID**. You need it to sign in to your account on another PC (choose **I have an
account** there). It works like a password, so keep it to yourself.

Every server has its own accounts. The launcher remembers all of yours, so you can switch between servers in the
settings at any time.

---

## If something goes wrong

- **"This needs your permission once."** Press the button again and choose **Yes** when Windows asks.
- **"No answer from the server."** It may be offline. If the list of players is empty too, try again later. On a
  friend's server, check that it is running and that the address is right.
- **The game doesn't start or behaves oddly.** Press **Check and repair** in the settings.
- **It can't find the game.** Choose the folder that contains `Gwent.exe`.
- **You still have the old launcher (v1.0.3 or older).** It keeps working, but it can't update itself. Download the
  new one once; it takes over your account and removes what the old one changed on your PC.
