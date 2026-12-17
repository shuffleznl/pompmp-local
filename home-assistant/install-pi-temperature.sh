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
module="$root/tools/dewarmte_mode.py"
helper="$root/tools/dewarmte_ha_temperature_cli.py"
dispatcher="$root/tools/dewarmte_ha_forced_command.sh"

test "$(getent passwd "$account" | cut -d: -f6)" = /var/lib/pompmp-ha
test "$(passwd -S "$account" | awk '{print $2}')" = L
test -r /var/lib/pompmp-ha/.ssh/authorized_keys
test -x "$lib/mode"
test -f "$sudo_dir/pompmp-ha-mode"
/usr/bin/python3 - "$module" "$helper" <<'PY'
import ast
from pathlib import Path
import sys

for source in sys.argv[1:]:
    ast.parse(Path(source).read_bytes())
PY
/bin/sh -n "$dispatcher"

staged_module=$(mktemp "$lib/.pompmp-settings.XXXXXX")
staged_helper=$(mktemp "$lib/.pompmp-heating-temperature.XXXXXX")
staged_dispatcher=$(mktemp "$lib/.pompmp-dispatcher.XXXXXX")
staged_rule=$(mktemp "$sudo_dir/.pompmp-temperature.XXXXXX")
trap 'rm -f -- "$staged_module" "$staged_helper" "$staged_dispatcher" "$staged_rule"' EXIT

install -o root -g root -m 0644 "$module" "$staged_module"
install -o root -g root -m 0755 "$helper" "$staged_helper"
install -o root -g root -m 0755 "$dispatcher" "$staged_dispatcher"
cat > "$staged_rule" <<'SUDOERS'
pompmp-ha ALL=(dewarmte) NOPASSWD: /usr/local/libexec/pompmp-ha/temperature heating-temperature, /usr/local/libexec/pompmp-ha/temperature set-heating-temperature
SUDOERS
chmod 0440 "$staged_rule"
visudo -cf "$staged_rule"

mv -- "$staged_module" "$lib/dewarmte_mode.py"
mv -- "$staged_helper" "$lib/temperature"
mv -- "$staged_rule" "$sudo_dir/pompmp-ha-temperature"
visudo -c -q
/usr/bin/sudo -l -U "$account" -u dewarmte -- "$lib/temperature" heating-temperature >/dev/null
/usr/bin/sudo -l -U "$account" -u dewarmte -- "$lib/temperature" set-heating-temperature >/dev/null
mv -- "$staged_dispatcher" "$lib/authorized-command"

printf '%s\n' 'Installed the restricted Pomp MP heating-target commands.'
