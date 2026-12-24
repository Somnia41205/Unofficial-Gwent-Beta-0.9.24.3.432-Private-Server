# Hosting on a Server

How to set up a Gwent Beta server on a machine with a public IP.

## 1. Get a server

Anything with Ubuntu 22.04 or newer works. **Oracle Cloud** has free ones:

1. Sign up at [cloud.oracle.com](https://cloud.oracle.com).
2. **Compute → Create Instance**, image **Ubuntu 22.04**, shape **VM.Standard.A1.Flex**. Download the keys.
3. Note the public IP.
4. Networking → your VCN → subnet → Security Lists → Default: add ingress rules for TCP **443, 7777, 8445, 8447 and 8448** from `0.0.0.0/0`.

The setup script opens the same ports in the machine's own firewall. With another provider, open them there.

## 2. Install

The card data isn't part of this repo, you have to extract it from your own copy of the game. On your PC, in `deploy/`:

```bash
python3 extract_data_definitions.py
# if it doesn't find the game:
python3 extract_data_definitions.py "D:\path\to\Gwent The Witcher Card Game"
```

This makes `deploy/Data_definitions/`. New accounts get no cards without it.

Upload everything, still in `deploy/`:

```bash
ssh ubuntu@<YOUR_PUBLIC_IP> mkdir -p gwent
scp setup_server.sh server.py broker.py relay.py db.py seasons.py quests.py arena.py \
    rewards.json nginx-gwent.conf ubuntu@<YOUR_PUBLIC_IP>:gwent/
scp -r static Data_definitions ubuntu@<YOUR_PUBLIC_IP>:gwent/
```

Then install:

```bash
ssh ubuntu@<YOUR_PUBLIC_IP> sudo bash gwent/setup_server.sh
```

At the end it says whether new and old launchers can connect.

## 3. Share the address

Players choose **Other** as the server and enter your IP. To build a launcher with your server as **Community**, put the address into `server.txt` and
run `python release.py --build-only`.

## Updating

Upload the files again and run the same command. `Data_definitions` isn't needed this time. Accounts and settings stay, the database gets backed up to
`/opt/gwent-server/data/backup-...` (newest five are kept), and if the new version doesn't start, the old one is put back.

Update the server before you publish a new launcher.

### After publishing a launcher

If you publish your own launchers (see the [README](../README.md#building-the-launcher)), copy `update.json` to the server too:

```bash
scp static/update.json ubuntu@<YOUR_PUBLIC_IP>:gwent/static/
ssh ubuntu@<YOUR_PUBLIC_IP> sudo cp gwent/static/update.json /opt/gwent-server/static/
```

Launchers then find the update even if GitHub is down, and players on v1.0.3 or older get a message in the game.

## Useful commands

```bash
# restart
sudo systemctl restart gwent.target

# backup
sqlite3 /opt/gwent-server/data/gwent.db ".backup /opt/gwent-server/data/gwent_backup.db"

# list accounts
sqlite3 /opt/gwent-server/data/gwent.db "SELECT id, username FROM users;"

# show a player's sign-in code, if they lost it (make sure it's really them)
sudo -u gwent GWENT_DATA_DIR=/opt/gwent-server/data python3 /opt/gwent-server/db.py code <name>
```

`forget-code` instead of `code` gives the account a new code the next time someone signs in with its user ID.

## Settings

Create `settings.json` in the data folder. No restart needed. If you host with the launcher, they're on the **Host** page.

```json
{ "ranked_ai": false }
```

| Setting | Default | |
|---|---|---|
| `ranked_ai` | `true` | Ranked matches against the AI change your points. `false`: only the usual rewards |
| `holiday` | `"season"` | Midwinter Hunt. `"season"`: 19 December to 9 January, players can turn it on for the rest of the year. `"always"`: all year for everyone. `"off"`: never. Changes show after restarting the game |

## Problems

- **A service won't start:** `sudo journalctl -u gwent-server -n 50` (or `-broker`, `-relay`). Usually a missing file.
- **Matches never start:** 7777 or 8445 is blocked. Check both firewalls, Oracle's and the machine's.
- **Friend invites don't arrive:** 8447 is blocked.
- **Launcher can't connect:** if `curl http://127.0.0.1:8448/settings` works on the server, 8448 is blocked.
- **Only old launchers can't connect:** run `setup_server.sh` again and check the last lines.

## Ports

| Port | Public | |
|------|--------|---|
| 443  | yes | launchers up to v1.0.3 (nginx → `server.py`) |
| 7777 | yes | matches |
| 8445 | yes | notifications |
| 8447 | yes | friend invites |
| 8448 | yes | game and launcher |
| 8443, 8444, 8446 | no | internal |

Cards, art and quests belong to CD PROJEKT RED, see [NOTICE.md](NOTICE.md). Run this for you and your friends, not as a service.
