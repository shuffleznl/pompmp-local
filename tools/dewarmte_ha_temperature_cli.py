#!/usr/bin/python3 -Es
"""Restricted SSH operations for the original controller's flat heating target."""

import json
import subprocess
import sys
from pathlib import Path

if __package__:
    from .dewarmte_mode import (
        MAX_HEATING_TEMPERATURE, MIN_HEATING_TEMPERATURE, ModeError,
        read_heating_temperature, set_heating_temperature,
    )
else:
    from dewarmte_mode import (
        MAX_HEATING_TEMPERATURE, MIN_HEATING_TEMPERATURE, ModeError,
        read_heating_temperature, set_heating_temperature,
    )


HOME = Path("/var/lib/dewarmte/home")
SERVICE = "dewarmte-control.service"


def parse_temperature(stream):
    raw = stream.read(129)
    if not raw or len(raw) > 128:
        raise ValueError("Invalid heating target payload")

    def object_pairs(items):
        if len(items) != 1 or items[0][0] != "temperature":
            raise ValueError
        return dict(items)

    try:
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=object_pairs)
    except (ValueError, RecursionError):
        raise ValueError("Expected one integer temperature in a JSON object") from None
    temperature = request.get("temperature") if isinstance(request, dict) else None
    if (type(temperature) is not int
            or not MIN_HEATING_TEMPERATURE <= temperature <= MAX_HEATING_TEMPERATURE):
        raise ValueError("Heating target must be an integer from 20 to 30 °C")
    return temperature


def main(argv, input_stream=None):
    if len(argv) != 1 or argv[0] not in {"heating-temperature", "set-heating-temperature"}:
        print("Expected heating-temperature or set-heating-temperature.", file=sys.stderr)
        return 2
    if argv[0] == "set-heating-temperature":
        try:
            temperature = parse_temperature(sys.stdin.buffer if input_stream is None else input_stream)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
    try:
        service = subprocess.run(
            ["/usr/bin/systemctl", "is-active", "--quiet", SERVICE],
            check=False, timeout=5, stdin=subprocess.DEVNULL,
        )
        if service.returncode:
            raise ModeError("Original DeWarmte controller is inactive.")
        if argv[0] == "heating-temperature":
            result = read_heating_temperature(HOME)
        else:
            result = set_heating_temperature(HOME, temperature)
    except (ModeError, OSError, subprocess.SubprocessError) as error:
        if isinstance(error, ModeError):
            print(f"DeWarmte heating target unavailable: {error}", file=sys.stderr)
        else:
            print("DeWarmte heating target unavailable.", file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
