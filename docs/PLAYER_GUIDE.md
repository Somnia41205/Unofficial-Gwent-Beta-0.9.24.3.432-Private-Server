# Playing on a Private Server

A quick guide to the **Gwent Beta** launcher. You need two things:

- The complete vanilla game files of **Gwent v0.9.24.3.432**. The launcher doesn't download them.
- `GwentBetaLauncher.exe` from the [latest release](../../../releases/latest)

---

## First time

### Windows

1. **Open `GwentBetaLauncher.exe`.** It doesn't need to run as administrator. Windows asks for permission once if
   the launcher has to add files to a protected game folder, or to remove what an older launcher left behind.
2. **Game folder:** if it wasn't found, click **Browse** and choose the folder with `Gwent.exe`.
3. **Server:** leave it on **Community** to meet most players. **This PC** starts a server of your own. **Other** is
   for the server of a friend, who tells you the address.
4. **Name:** choose one, and leave the box below ticked unless you want to start without cards.
5. Click **Install**, then **Play**.

### Linux and Steam Deck

It is the same file. Proton, the part of Steam that runs Windows games, starts it and brings Vulkan along. You don't
need a password or a terminal.

1. On a Steam Deck, switch to **Desktop Mode**. Download `GwentBetaLauncher.exe`.
2. In Steam: **Games → Add a Non-Steam Game to My Library → Browse**, choose the file.
3. Right-click the new entry → **Properties → Compatibility** → tick **Force the use of a specific Steam Play
   compatibility tool** and choose the newest Proton.
4. Start it and go on as on Windows. **Browse** opens in your home folder, which is on drive **Z:**, for example
   `Z:\home\deck`.

This way is new in version 2.0. If something doesn't work, tell us on Discord. The Linux launcher of v1.0.3 can still
play in the meantime.

Lutris, Bottles and Heroic work the same way. With plain Wine, install DXVK as well, or the game may run slowly.

---

## After the first time

Open the launcher and press **Play**. You stay signed in.

**Updates** of the launcher and the mod are installed automatically. If you don't want that, untick **Install updates
automatically** in the settings. The launcher then only tells you that there is a new version. We recommend to leave
it on: after a change to the server, an old version may not work any more.

**On another PC**, choose **I have one** and enter your sign-in code. You get it with **Copy sign-in code** in the
settings of the launcher you use now. Whoever has it can use your account, so keep it to yourself. If you lost it and no
PC knows your account any more, ask the person who runs the server.

**Several accounts:** every server has its own accounts. The launcher remembers all of yours. Change the server in the
settings, or the account with **Use another account**.

**Finding opponents:** the launcher and the game tell you when somebody is looking for a match. To hear about it all the
time, tick **Keep running in the background when I close this window**. The launcher then has an icon next to the
clock. If you don't want these messages, switch them off in the launcher's settings and in the game's, under **General**.

---

## If something goes wrong
---

## If something goes wrong

- **Ask for help:** press **Copy report**, in the settings or next to the error, and paste it into a message on
  [Discord](https://discord.gg/vQJKnxKXG). It says what is installed and what went wrong, without your sign-in code.
- **"This needs your permission once."** Press the button again and choose **Yes** when Windows asks.
- **"You're in line."** Very many players are arriving at the same moment. Leave the launcher open, it starts the game as
  soon as there is room.
- **"No answer from the server."** It may be offline, or your internet connection has a problem. If other players can
  connect, restart your router: sometimes only a part of the connection fails, and most websites still work. On a
  friend's server, check that it is running and that the address is right.
- **The game doesn't start or behaves oddly.** Press **Check and repair** in the settings.
- **It can't find the game.** Choose the folder that contains `Gwent.exe`.
- **You still have the old launcher (v1.0.3 or older).** It keeps working, but it can't update itself. Download the
  new one once; it takes over your account and removes what the old one changed on your PC. After that, the old one
  only opens your account on the same internet connection.
