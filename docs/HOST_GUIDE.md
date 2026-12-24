# Hosting on Your Own PC

The launcher can run a server for you and your friends. For one that runs around the clock on a rented machine, see
[SERVER_SETUP.md](SERVER_SETUP.md).

## Quick start

1. Open the launcher and go to **Host**. Click **Start**. The server runs as long as the launcher does. To close the
   window meanwhile, tick **Keep running in the background when I close this window** in the settings.
2. Click **Let them in** once, if it is there. It adds a rule to Windows Firewall, which needs your permission.
3. Give your friends the address on that page. In their launcher they choose **Other** as the server and enter it.
4. To play on it yourself, click **Play on this server**, or choose **This PC** as the server in the settings.

Accounts are separate for each server, so everyone creates a new one on yours.

## Who can reach it?

- **The same home network:** everyone with the address on the page.
- **Over the internet:** forward the TCP ports **7777, 8445, 8447 and 8448** in your router to your PC and give your
  friends your public address. Add **443** if somebody still uses a launcher up to v1.0.3. Some internet providers
  share one address between customers (CGNAT); then this isn't possible. A network like Tailscale or Radmin VPN, or a
  [rented server](SERVER_SETUP.md), works around that.

## Rules and data

- Whether **AI matches** count for the rank and the season of the **Midwinter Hunt** can be changed on the page, also
  while the server runs.
- **Open server folder** shows the accounts and progress (`gwent.db`) and the log (`server.log`). Copy the folder
  to make a backup.
- Did you host with the older `GwentServerHost.exe`? Put the new launcher into the same folder. It uses the accounts in
  the `data` folder there.

## Everyone needs the same card data

The server takes the card data from your game. All players need the same: an unmodified 0.9.24.3, or exactly the same
mod. Otherwise decks show the wrong cards.

## Troubleshooting

- **"Another program is already running a server"** or **"Another program uses port ..."** It may be the old host program.
  Close it first.
- **"The server did not start."** The message names the log file with the reason. **Copy report** contains its end.
- **Friends get "No answer from the server".** Check that they use the address from the page, that the firewall lets
  them in, and, over the internet, that the ports are forwarded.
