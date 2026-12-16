#!/bin/sh
set -eu

case "${SSH_ORIGINAL_COMMAND:-}" in
    telemetry)
        exec /bin/cat /run/pompmp-telemetry/snapshot.json
        ;;
    status|Heat|Cool|Off)
        exec /usr/bin/sudo -n -u dewarmte -- /usr/local/libexec/pompmp-ha/mode "$SSH_ORIGINAL_COMMAND"
        ;;
    *)
        printf '%s\n' 'This SSH key supports only status, telemetry, Heat, Cool and Off.' >&2
        exit 2
        ;;
esac
