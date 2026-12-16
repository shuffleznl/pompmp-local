#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ] || [ "$#" -ne 2 ]; then
    printf 'Usage: sudo %s HA_PUBLIC_KEY_FILE HA_SOURCE_IP\n' "$0" >&2
    exit 2
fi

key_file=$1
source_ip=$2
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
tools=$root/tools
account=pompmp-ha
account_home=/var/lib/pompmp-ha
lib=/usr/local/libexec/pompmp-ha
sudo_file=/etc/sudoers.d/pompmp-ha-mode
service=pompmp-telemetry.service

/usr/bin/python3 - "$source_ip" "$key_file" <<'PY'
import ipaddress
from pathlib import Path
import re
import sys

try:
    ipaddress.ip_address(sys.argv[1])
except ValueError as exc:
    raise SystemExit("The SSH source must be one IP address.") from exc
if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+(?: [ -~]*)?\n?", Path(sys.argv[2]).read_text()):
    raise SystemExit("Supply one Ed25519 public key.")
PY
/usr/bin/ssh-keygen -l -f "$key_file" >/dev/null
systemctl is-active --quiet dewarmte-control.service
test "$(systemctl show dewarmte-control.service -p User --value)" = dewarmte
test -r /var/lib/dewarmte/home/Monobloc/runtime_settings.py
for file in dewarmte_telemetry.py pompmp-telemetry.service dewarmte_mode.py dewarmte_ha_mode_cli.py dewarmte_ha_forced_command.sh; do
    test -f "$tools/$file"
done

scratch=$(mktemp -d)
trap 'rm -f -- "$scratch/authorized_keys" "$scratch/sudoers"; rmdir -- "$scratch"' EXIT
read -r key_type key_material _ < "$key_file" || test -n "${key_material:-}"
printf 'restrict,from="%s",command="%s/authorized-command" %s %s\n' \
    "$source_ip" "$lib" "$key_type" "$key_material" > "$scratch/authorized_keys"

if getent passwd "$account" >/dev/null; then
    account_path=$(getent passwd "$account" | cut -d: -f6)
    test "$account_path" = "$account_home"
    test "$(passwd -S "$account" | awk '{print $2}')" = L
    if [ -f "$account_home/.ssh/authorized_keys" ]; then
        awk '{print $1, $2, $3}' "$account_home/.ssh/authorized_keys" > "$scratch/sudoers"
        cmp "$scratch/authorized_keys" "$scratch/sudoers" >/dev/null || {
            echo 'The existing integration key or source address differs.' >&2
            exit 1
        }
    fi
else
    test ! -e "$account_home"
    useradd --system --user-group --no-create-home --home-dir "$account_home" --shell /bin/sh "$account"
fi

printf '%s\n' \
    'pompmp-ha ALL=(dewarmte) NOPASSWD: /usr/local/libexec/pompmp-ha/mode status, /usr/local/libexec/pompmp-ha/mode Heat, /usr/local/libexec/pompmp-ha/mode Cool, /usr/local/libexec/pompmp-ha/mode Off' \
    > "$scratch/sudoers"
chmod 0440 "$scratch/sudoers"
visudo -cf "$scratch/sudoers"

install -d -o root -g "$account" -m 0750 "$account_home" "$account_home/.ssh"
install -d -o root -g root -m 0755 "$lib"
install -o root -g root -m 0644 "$tools/dewarmte_mode.py" "$lib/dewarmte_mode.py"
install -o root -g root -m 0644 "$tools/dewarmte_telemetry.py" "$lib/telemetry-capture.py"
install -o root -g root -m 0755 "$tools/dewarmte_ha_mode_cli.py" "$lib/mode"
install -o root -g root -m 0755 "$tools/dewarmte_ha_forced_command.sh" "$lib/authorized-command"
install -o root -g root -m 0440 "$scratch/sudoers" "$sudo_file"
if [ ! -f "$account_home/.ssh/authorized_keys" ]; then
    install -o root -g "$account" -m 0640 "$scratch/authorized_keys" "$account_home/.ssh/authorized_keys"
fi
install -o root -g root -m 0644 "$tools/$service" "/etc/systemd/system/$service"

visudo -c -q
modprobe usbmon
printf '%s\n' usbmon > /etc/modules-load.d/pompmp-telemetry.conf
chmod 0644 /etc/modules-load.d/pompmp-telemetry.conf
systemctl daemon-reload
systemctl enable "$service"
systemctl restart "$service"
sudo -n -u dewarmte -- "$lib/mode" status
