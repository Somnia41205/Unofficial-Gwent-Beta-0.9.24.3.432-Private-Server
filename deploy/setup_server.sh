#!/bin/bash
# Installs the server on Ubuntu 22.04 or newer, or updates it (see docs/SERVER_SETUP.md).
# Run it from the folder with the server's files:
#
#   sudo bash setup_server.sh
#
# An update keeps accounts and settings. If the new version doesn't work, the old one is put back.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DIR=/opt/gwent-server
DATA=$DIR/data
CERTS=$DIR/certs
PROGRAMS="server.py broker.py relay.py db.py seasons.py quests.py arena.py"
PARTS="gwent-server gwent-broker gwent-relay"
PORTS="443 7777 8445 8447 8448"     # 443 is for launchers up to v1.0.3

fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run it with sudo"
for f in $PROGRAMS static; do [ -e "$SRC/$f" ] || fail "$f is missing next to this script"; done
[ -f $DIR/server.py ] && UPDATE=1 || UPDATE=
[ -n "$UPDATE" ] || [ -d "$SRC/Data_definitions" ] || fail "Data_definitions is missing, see the guide"

echo "[1/6] Packages"
# Before version 10, websockets doesn't work with Python 3.10. Ubuntu 22.04 has just this combination.
# It is looked for as the user the server runs as, who may have an own version.
websockets_ok() {
    local as=""
    ! id -u gwent &>/dev/null || as="runuser -u gwent -- env HOME=$DIR"
    $as python3 -c "import sys, websockets; sys.exit(int(websockets.__version__.split('.')[0]) < 10)" 2>/dev/null
}
if ! { command -v nginx && command -v openssl && command -v curl && websockets_ok; } >/dev/null; then
    apt-get update -qq
    apt-get install -y -qq python3 python3-websockets nginx openssl curl
    if ! websockets_ok; then
        apt-get install -y -qq --no-install-recommends python3-pip
        pip3 install -q "websockets>=10"
    fi
fi

echo "[2/6] User, folders, certificate"
id -u gwent &>/dev/null || useradd -r -s /bin/false -m -d $DIR gwent
mkdir -p $DIR $DATA $CERTS
[ -f $CERTS/fake.crt ] || openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=*.gog.com" \
    -addext "subjectAltName=DNS:*.gog.com,DNS:gog.com" -keyout $CERTS/fake.key -out $CERTS/fake.crt 2>/dev/null
if [ ! -f $DIR/gwent.env ]; then
    # only for launchers up to v1.0.3; newer ones use the address they reached the server at
    IP=$(curl -s -m 10 ifconfig.me || true)
    printf 'GWENT_SERVER_IP=%s\nGWENT_DATA_DIR=%s\nGWENT_CERT_DIR=%s\nGWENT_USE_SQLITE=1\n' "$IP" $DATA $CERTS > $DIR/gwent.env
fi
DATA=$(sed -n 's/^GWENT_DATA_DIR=//p' $DIR/gwent.env)

echo "[3/6] Firewall of this machine"
for port in $PORTS; do      # before the rule that rejects everything on Oracle's images
    iptables -C INPUT -p tcp --dport $port -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport $port -j ACCEPT
done
command -v netfilter-persistent >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq iptables-persistent
netfilter-persistent save >/dev/null 2>&1

echo "[4/6] Server"
if [ -n "$UPDATE" ]; then
    # The backup of the database is taken while the server runs. The five newest ones are kept.
    BACKUP=$DATA/backup-$(date +%Y%m%d-%H%M%S).db
    [ ! -f $DATA/gwent.db ] || python3 -c "import sqlite3, sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))" $DATA/gwent.db "$BACKUP"
    { ls -1t $DATA/backup-*.db 2>/dev/null || true; } | tail -n +6 | xargs -r rm --
    rm -rf $DIR/previous && mkdir $DIR/previous
    for f in $PROGRAMS static rewards.json; do [ ! -e $DIR/$f ] || cp -r $DIR/$f $DIR/previous/; done
fi
install_files() {       # from a folder; an older version may not have all of them
    for f in $PROGRAMS static; do
        rm -rf $DIR/$f
        [ ! -e "$1/$f" ] || cp -r "$1/$f" $DIR/$f
    done
}
install_files "$SRC"
# The rewards.json in the repository may be the empty one.
[ ! -f "$SRC/rewards.json" ] || [ "$(stat -c %s "$SRC/rewards.json")" -lt 1000 ] || cp "$SRC/rewards.json" $DIR/
[ ! -d "$SRC/Data_definitions" ] || { rm -rf $DATA/Data_definitions && cp -r "$SRC/Data_definitions" $DATA/; }
chown -R gwent:gwent $DIR
for part in $PARTS; do
    cat > /etc/systemd/system/$part.service <<EOF
[Unit]
Description=Gwent open beta: ${part#gwent-}
After=network.target

[Service]
User=gwent
WorkingDirectory=$DIR
EnvironmentFile=$DIR/gwent.env
ExecStart=/usr/bin/python3 $DIR/${part#gwent-}.py
Restart=always
RestartSec=5
# Every player in the game has a connection and a thread. The usual limits end at about 1000.
LimitNOFILE=65536
TasksMax=8192
# When the CPU is busy, matches come before everything else.
CPUWeight=$([ $part = gwent-server ] && echo 100 || echo 1000)

[Install]
WantedBy=multi-user.target
EOF
done
cat > /etc/systemd/system/gwent.target <<EOF
[Unit]
Description=Gwent open beta server
Requires=$(printf '%s.service ' $PARTS)
After=$(printf '%s.service ' $PARTS)

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q $PARTS gwent.target
systemctl restart $PARTS

echo "[5/6] Does it work?"
websocket_answers() {   # curl waits for more until its time is up
    { curl -si -m 1 -H "Connection: Upgrade" -H "Upgrade: websocket" -H "Sec-WebSocket-Version: 13" \
        -H "Sec-WebSocket-Key: $(openssl rand -base64 16)" "http://127.0.0.1:$1" || true; } | grep -aq " 101 "
}
working() {
    for i in $(seq 20); do
        curl -sf -m 5 http://127.0.0.1:8448/settings >/dev/null && systemctl is-active -q $PARTS &&
            websocket_answers 7777/ && websocket_answers 8445/ && return 0
        sleep 1
    done
    return 1
}
if ! working; then
    journalctl -u gwent-server -u gwent-broker -u gwent-relay -n 40 --no-pager || true
    if [ -n "$UPDATE" ]; then
        install_files $DIR/previous
        [ ! -f $DIR/previous/rewards.json ] || cp $DIR/previous/rewards.json $DIR/
        chown -R gwent:gwent $DIR
        systemctl restart $PARTS
        fail "the new version didn't start (see above), so the old one runs again"
    fi
    fail "the server didn't start, see above"
fi
echo "New launchers: yes"
[ -f $DATA/Data_definitions/Templates.xml ] || [ -f $DIR/Data_definitions/Templates.xml ] ||
    echo "WARNING: $DATA/Data_definitions is missing. New accounts get no cards. See step 2 of the guide."

echo "[6/6] nginx, for launchers up to v1.0.3"
if grep -q gwent-server /etc/nginx/nginx.conf; then     # set up by hand from an older nginx-gwent.conf
    NGINX=/etc/nginx/nginx.conf
    cp "$SRC/nginx-gwent.conf" $NGINX.new
else
    NGINX=/etc/nginx/sites-available/gwent
    # the same without the frame that nginx.conf has already
    sed -n '/^    server {/,/^    }/p' "$SRC/nginx-gwent.conf" > $NGINX.new
fi
[ ! -f $NGINX ] || cp $NGINX $NGINX.before
mv $NGINX.new $NGINX
if [ $NGINX != /etc/nginx/nginx.conf ]; then
    ln -sf $NGINX /etc/nginx/sites-enabled/gwent
    rm -f /etc/nginx/sites-enabled/default
fi
if nginx -t 2>/dev/null; then
    systemctl reload-or-restart nginx
else
    nginx -t || true
    [ ! -f $NGINX.before ] || cp $NGINX.before $NGINX
    echo "WARNING: nginx doesn't accept the new configuration, so it keeps the old one."
fi

old_launchers_work() {      # nginx needs a moment to change over
    for i in $(seq 10); do
        curl -skf -m 5 --resolve seawolf-inventory.gog.com:443:127.0.0.1 https://seawolf-inventory.gog.com/item_definitions |
            grep '"Arena Ticket"' >/dev/null && return 0
        sleep 1
    done
    return 1
}
if old_launchers_work; then
    echo "Launchers up to v1.0.3: yes"
else
    echo "Launchers up to v1.0.3: NO. Does one of these files still have an older configuration?"
    grep -rl gwent-server /etc/nginx || true
fi
echo
echo "Done. TCP ports that have to be open in the firewall of your provider, too: $PORTS"
