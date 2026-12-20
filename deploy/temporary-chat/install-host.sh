#!/bin/bash
# Install only the root-owned parts. Leave the live SSH forward and cloudflared running.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
[[ $EUID = 0 && -n ${SUDO_USER:-} && $SUDO_USER != root ]]
cd -- "$(dirname -- "$0")"
host=$(hostname -s)
[[ $host = dc1 || $host = dc2 ]]
files=(70-omni-memory.conf install-host.sh omni-chat-route.socket
       omni-chat-route@.service omni-chat-forward.service route.json route.py)
if ! sha256sum -- "${files[@]}" | cmp -s - SHA256SUMS; then
    echo "Expected the seven deployment files and their checksums in the documented order." >&2
    exit 1
fi
[[ $(/usr/bin/python3 -I -c 'import json; print(json.load(open("route.json"))["user"])') = "$SUDO_USER" ]]
grep -Fxq "SocketUser=$SUDO_USER" omni-chat-route.socket
target=/usr/local/libexec/omni-chat
backup=$(mktemp -d /var/backups/omni-chat-route.XXXXXXXX)
echo "Backup $backup"
save() {
    local file=$1
    if [[ -e "$file" || -L "$file" ]]; then
        cp -a --parents "$file" "$backup"
    else
        printf '%s\n' "$file" >> "$backup/new-files"
    fi
}
put() {
    local file=$1 path=$2 mode=$3
    save "$path"
    install -o root -g root -m "$mode" -D "$file" "$path"
}
for t in hibernate hybrid-sleep suspend-then-hibernate; do
    file="/etc/systemd/system/$t.target"
    if [[ ! -e $file && ! -L $file ]]; then
        save "$file"
        ln -s /dev/null "$file"
    fi
    [[ $(readlink "$file") = /dev/null ]]
done
install -d -o root -g root -m 0755 "$target"
put route.json "$target/route.json" 0644
put route.py "$target/route.py" 0755
if [[ $host = dc1 ]]; then
    /usr/bin/python3 -I -c 'import yaml'
    put 70-omni-memory.conf /etc/systemd/system/cloudflared.service.d/70-omni-memory.conf 0644
    systemctl daemon-reload
    systemctl is-active --quiet cloudflared.service
    [[ $(systemctl show cloudflared.service -p MemorySwapMax --value) = 0 ]]
    [[ $(systemctl show cloudflared.service -p LimitCORE --value) = 0 ]]
    echo "PASS dc1 persistent cloudflared protection"
else
    put omni-chat-route.socket /etc/systemd/system/omni-chat-route.socket 0644
    put omni-chat-route@.service /etc/systemd/system/omni-chat-route@.service 0644
    systemctl daemon-reload
    systemctl enable --now omni-chat-route.socket
    systemctl is-active --quiet omni-chat-route.socket
    [[ -S /run/omni-chat-route.sock ]]
    echo "PASS dc2 dedicated SSH protection socket"
fi
systemctl is-enabled --quiet ssh.socket || systemctl is-enabled --quiet ssh.service
for t in hibernate hybrid-sleep suspend-then-hibernate; do
    [[ $(systemctl show "$t.target" -p LoadState --value) = masked ]]
done
echo "PASS $host persistent hibernation masks"
