#!/usr/bin/python3 -Es
"""Limited CLI for the original DeWarmte controller's SSH integration."""

import subprocess
import sys
from pathlib import Path

from dewarmte_mode import ModeError, read_mode, set_mode


HOME = Path("/var/lib/dewarmte/home")
SERVICE = "dewarmte-control.service"


def main(argv):
    if len(argv) != 1 or argv[0] not in {"status", "Heat", "Cool", "Off"}:
        print("Expected status, Heat, Cool or Off.", file=sys.stderr)
        return 2
    try:
        if subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", SERVICE], check=False).returncode:
            raise ModeError("Original DeWarmte controller is inactive.")
        mode = read_mode(HOME) if argv[0] == "status" else set_mode(HOME, argv[0])
    except (ModeError, OSError) as exc:
        print(f"DeWarmte mode unavailable: {exc}", file=sys.stderr)
        return 1
    print(mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
