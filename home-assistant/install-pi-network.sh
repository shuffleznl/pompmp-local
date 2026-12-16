#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ] || [ "$#" -ne 0 ]; then
    printf 'Usage: sudo sh %s\n' "$0" >&2
    exit 2
fi

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
lib=/usr/local/libexec/pompmp-ha
sudo_dir=/etc/sudoers.d
account=pompmp-ha
backend="$root/tools/pompmp_network.py"
dispatcher="$root/tools/dewarmte_ha_forced_command.sh"

test "$(getent passwd "$account" | cut -d: -f6)" = /var/lib/pompmp-ha
test "$(passwd -S "$account" | awk '{print $2}')" = L
test -r /var/lib/pompmp-ha/.ssh/authorized_keys
test -x "$lib/mode"
test -f "$sudo_dir/pompmp-ha-mode"
test -S /run/wpa_supplicant/wlan0
test -f /etc/wpa_supplicant/wpa_supplicant.conf
/usr/bin/python3 - "$backend" <<'PY'
import ast
from pathlib import Path
import sys

ast.parse(Path(sys.argv[1]).read_bytes())
PY
/bin/sh -n "$dispatcher"

staged_helper=$(mktemp "$lib/.pompmp-network.XXXXXX")
staged_dispatcher=$(mktemp "$lib/.pompmp-dispatcher.XXXXXX")
staged_rule=$(mktemp "$sudo_dir/.pompmp-network.XXXXXX")
trap 'rm -f -- "$staged_helper" "$staged_dispatcher" "$staged_rule"' EXIT

install -o root -g root -m 0755 "$backend" "$staged_helper"
install -o root -g root -m 0755 "$dispatcher" "$staged_dispatcher"
cat > "$staged_rule" <<'SUDOERS'
pompmp-ha ALL=(root) NOPASSWD: /usr/local/libexec/pompmp-ha/network network, /usr/local/libexec/pompmp-ha/network wifi-scan, /usr/local/libexec/pompmp-ha/network wifi-confirm, /usr/local/libexec/pompmp-ha/network wifi-cancel, NOLOG_INPUT: /usr/local/libexec/pompmp-ha/network wifi-stage
SUDOERS
chmod 0440 "$staged_rule"
visudo -cf "$staged_rule"

mv -- "$staged_helper" "$lib/network"
mv -- "$staged_rule" "$sudo_dir/pompmp-ha-network"
visudo -c -q
sudo -n -u "$account" -- /usr/bin/sudo -n -- "$lib/network" network >/dev/null
mv -- "$staged_dispatcher" "$lib/authorized-command"

printf '%s\n' 'Installed the restricted Pomp MP Wi-Fi commands.'
