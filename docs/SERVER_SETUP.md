# Hosting Your Own Private Server

This guide gets you from a fresh cloud server to a working private
**Gwent Beta Restoration** server that you and your friends can play on.

There are three things to do:

1. Extract the card data definitions from your own copy of the game
   (`deploy/extract_data_definitions.py` — see step 2).
2. Put the server/deploy files on a machine with a public IP and start them.
3. Point the launcher at your server and share its IP with those you want to
   play with.

That's it. The launcher handles everything on the players' side.

---

## 1. Get a server

Any Ubuntu 22.04+ machine or even just your own pc or laptop with a public IP and port forwarding works. If you want a remote server, the free option that's more than enough is **Oracle Cloud's Always-Free ARM VM**:

1. Sign up at [cloud.oracle.com](https://cloud.oracle.com).
2. **Compute → Create Instance** → image **Ubuntu 22.04**, shape
   **VM.Standard.A1.Flex** (Ampere ARM). Download your private and public key. Create it.
3. Note the **public IP**.

**Open these ports** so players can reach the server. Two firewalls sit in
front of an Oracle VM:

- **Oracle VCN Security List** (Networking → your VCN → subnet → Security
  Lists → Default): add Ingress rules for TCP **443**, **7777**, **8445**, **8448**,
  and **8447** from `0.0.0.0/0`.
- **The VM's own firewall (iptables):** the setup script in step 2 opens these
  for you.

(On a non-Oracle VPS, just make sure 443, 7777, 8445, 8447 and 8448 are reachable.)

---

## 2. Install and start the server

First, **extract the card data definitions from your own game install.**
This project does not distribute CD PROJEKT RED's game data, so you generate
the `Data_definitions/` folder yourself from a copy of Gwent 0.9.24.3 you own.
On your local machine, from the `deploy/` folder:

```bash
python3 extract_data_definitions.py            # auto-detects common install paths
# or point it at your install:
python3 extract_data_definitions.py "D:\path\to\Gwent The Witcher Card Game"
```

This writes `deploy/Data_definitions/` (Templates.xml, Abilities.xml, etc.). Without it, new accounts get no cards.

Then, from the `deploy/` folder of **your local copy of this repo**, upload the server's files. The
`Data_definitions/` you just generated are required for the first installation:

```bash
ssh ubuntu@<YOUR_PUBLIC_IP> mkdir -p gwent
scp setup_server.sh server.py broker.py relay.py db.py seasons.py quests.py arena.py \
    rewards.json nginx-gwent.conf ubuntu@<YOUR_PUBLIC_IP>:gwent/
scp -r static Data_definitions ubuntu@<YOUR_PUBLIC_IP>:gwent/
```

Install and start it:

```bash
ssh ubuntu@<YOUR_PUBLIC_IP> sudo bash gwent/setup_server.sh
```

The script installs Python, nginx and OpenSSL, makes a certificate, opens the ports in the machine's own firewall,
installs the server as `systemd` services and checks that it answers. At the end it says whether new launchers and
launchers up to v1.0.3 can connect. nginx is only there for the old ones.

## Updating it

Upload the files again and run the same command. Accounts and settings stay. The script makes a backup of the
database first (`/opt/gwent-server/data/backup-...`, the newest five are kept). If the new version doesn't start, it
puts the old one back.

Update the server **before** you publish a new launcher. Players with older launchers can go on playing.

## After a release

If you publish launchers yourself (see the [README](../README.md#building-the-launcher)), copy the release's
`update.json` to the server as well:

```bash
scp static/update.json ubuntu@<YOUR_PUBLIC_IP>:gwent/static/
ssh ubuntu@<YOUR_PUBLIC_IP> sudo cp gwent/static/update.json /opt/gwent-server/static/
```

Launchers then also find the new version when GitHub can't be reached. And players with a launcher up to v1.0.3, which
can't update itself, see a message in the game once that there is a new one.

---

## 3. Share the address

**Share** the public address with those you want to play. In the launcher they choose **Other** as the server and
enter it. To build a launcher that has your server as **Community**, write the address into `server.txt`
and run `python release.py --build-only`.

(Players also need the Gwent 0.9.24.3.432 beta game files)

---

## Keeping it running

```bash
sudo systemctl restart gwent.target          # restart after changing a file

# Back up everything (users, decks, progress are in one SQLite file):
sqlite3 /opt/gwent-server/data/gwent.db \
  ".backup /opt/gwent-server/data/gwent_backup.db"

# See who's registered:
sqlite3 /opt/gwent-server/data/gwent.db \
  "SELECT id, username FROM users;"
```

### A player lost the sign-in code

```bash
sudo -u gwent GWENT_DATA_DIR=/opt/gwent-server/data python3 /opt/gwent-server/db.py code <name>
```

It prints the code. Make sure that it's really the player who asks. With `forget-code` instead of `code`, the account
gets a new code the next time somebody signs in with its user ID.

---

## Settings

Create `settings.json` in the server's data folder to change a rule. It works at
once, without a restart, and players need no update. When the launcher
hosts, they are on its page **Host**.

```json
{ "ranked_ai": false }
```

| Setting | Default | Meaning |
|---|---|---|
| `ranked_ai` | `true` | Ranked matches against the AI change your points. With `false` they only give the usual rewards. |
| `holiday` | `"season"` | The Midwinter Hunt event: `"season"` runs it every winter from 19 December to 9 January, and players can switch it on for the rest of the year in their own settings. `"always"` runs it all year for everyone, `"off"` never. Players see a change the next time they start the game. |

## If something's wrong

**A service won't start** — read its log:
`sudo journalctl -u gwent-server -n 50` (or `-broker` / `-relay`). Usually a
missing data file (did you copy `rewards.json`, the `static/` folder, and
`Data_definitions/`?).

**Friends connect but matches never start** — port 7777 or 8445 is blocked.
Re-check both firewalls (Oracle Security List *and* the VM's iptables).

**Friend invites never arrive** — port 8447 is blocked. Same fix: open 8447 in
both firewalls (it carries game invitations between players).

**The launcher can't reach the server**: does `curl http://127.0.0.1:8448/settings` work on the server itself? If so,
port 8448 is blocked in one of the two firewalls.

**Only players with an old launcher can't connect**: run `setup_server.sh` again and read its last lines.

---

## Ports, for reference

| Port | Open to internet? | What it's for |
|------|-------------------|---------------|
| 443  | Yes | TLS endpoint for the GOG domains (nginx → `server.py`) |
| 7777 | Yes | Live match relay |
| 8445 | Yes | Push-notification broker |
| 8447 | Yes | Friend / game-invite listener |
| 8448 | Yes | Game and launcher requests (plain HTTP); 443 is only for old launchers |
| 8443, 8444, 8446 | No (localhost) | Internal — leave closed |

---

Game content (cards, art, quests) belongs to CD PROJEKT RED - see
`NOTICE.md`. Run this for you and your friends, not as a service.
