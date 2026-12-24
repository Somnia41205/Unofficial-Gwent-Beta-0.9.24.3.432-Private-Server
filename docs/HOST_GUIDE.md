# Hosting on Your Own PC

For a server that runs 24/7, see [SERVER_SETUP.md](SERVER_SETUP.md).

1. In the launcher, go to **Host** and click **Start**. The server runs while the launcher is open. Tick **Keep running in the background when I
   close this window** in the settings to close the window.
2. Click **Let them in** if it's there, for the Windows Firewall.
3. Give your friends the address on that page. They choose **Other** as the server and enter it.
4. To play on it yourself, click **Play on this server**.

Accounts are separate for every server, so everyone makes a new one on yours. Everyone also needs the same card data: an unmodified 0.9.24.3 or
exactly the same mod.

## Playing over the internet

Works right away in your home network. For everyone else, forward the TCP ports **7777, 8445, 8447 and 8448** to your PC and share your public IP.
Add **443** if someone still uses v1.0.3 or older.

If your provider uses CGNAT, port forwarding won't work. Use Tailscale, Radmin VPN or a [rented server](SERVER_SETUP.md) instead.

## Settings and data

- The **Host** page has options for AI matches in ranked and for the Midwinter Hunt. They also work while the server is running.
- **Open server folder** has the accounts (`gwent.db`) and the log (`server.log`). Copy the folder for a backup.
- Coming from the old `GwentServerHost.exe`? Put the new launcher in the same folder, it uses the accounts in `data`.

## Problems

- **"Another program is already running a server"** or **"Another program uses port ..."**: probably the old host program, close it first.
- **"The server did not start"**: the message says which log to check. **Copy report** includes the end of it.
- **Friends get "No answer from the server"**: check the address, the firewall and the forwarded ports.
