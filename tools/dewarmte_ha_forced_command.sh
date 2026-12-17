#!/bin/sh
set -eu

case "${SSH_ORIGINAL_COMMAND:-}" in
    telemetry)
        exec /bin/cat /run/pompmp-telemetry/snapshot.json
        ;;
    status|Heat|Cool|Off)
        exec /usr/bin/sudo -n -u dewarmte -- /usr/local/libexec/pompmp-ha/mode "$SSH_ORIGINAL_COMMAND"
        ;;
    heating-temperature|set-heating-temperature)
        exec /usr/bin/sudo -n -u dewarmte -- /usr/local/libexec/pompmp-ha/temperature "$SSH_ORIGINAL_COMMAND"
        ;;
    network|wifi-scan|wifi-stage|wifi-confirm|wifi-cancel)
        exec /usr/bin/sudo -n -- /usr/local/libexec/pompmp-ha/network "$SSH_ORIGINAL_COMMAND"
        ;;
    *)
        printf '%s\n' 'This SSH key supports only the configured Pomp MP mode, heating target, telemetry and Wi-Fi commands.' >&2
        exit 2
        ;;
esac
