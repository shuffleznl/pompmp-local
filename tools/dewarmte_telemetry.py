#!/usr/bin/env python3
"""Export the installed Pomp MP's existing Modbus RTU reads via Linux usbmon."""

import argparse
import json
import logging
import os
import re
import select
import signal
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Event


LOG = logging.getLogger("pompmp-telemetry")
USBMON_HEADER = struct.Struct("=QBBBBHBBqiiII8x")
USBMON_STATS = 0x80089203
FTDI_STATUS_ERRORS = 0x1E
REQUEST_TIMEOUT = 4
MAX_SAMPLE_AGE = 75


@dataclass(frozen=True)
class Adapter:
    bus: int
    address: int
    receive_endpoint: int
    send_endpoint: int
    packet_size: int


def find_adapter(tty, sysfs=Path("/sys/class/tty")):
    if not re.fullmatch(r"ttyUSB[0-9]+", tty):
        raise ValueError("the FTDI adapter must be identified by its ttyUSB name")
    port = (sysfs / tty / "device").resolve(strict=True)
    interface = next((path for path in (port, *port.parents) if (path / "bInterfaceNumber").is_file()), None)
    if interface is None:
        raise ValueError(f"{tty} has no USB interface")
    device = interface.parent
    if [(device / f"id{name}").read_text().strip() for name in ("Vendor", "Product")] != ["0403", "6001"]:
        raise ValueError(f"{tty} is not the expected FTDI 0403:6001 adapter")
    endpoints = {}
    for path in interface.glob("ep_*"):
        if (int((path / "bmAttributes").read_text().strip(), 16) & 3) != 2:
            continue
        endpoint = int((path / "bEndpointAddress").read_text().strip(), 16)
        size = int((path / "wMaxPacketSize").read_text().strip(), 16) & 0x7FF
        direction = bool(endpoint & 0x80)
        if direction in endpoints or size < 3:
            raise ValueError(f"{tty} has an unexpected bulk endpoint layout")
        endpoints[direction] = (endpoint, size)
    if endpoints.keys() != {True, False}:
        raise ValueError(f"{tty} needs one bulk endpoint per direction")
    receive, size = endpoints[True]
    send, _ = endpoints[False]
    return Adapter(int((device / "busnum").read_text()), int((device / "devnum").read_text()), receive, send, size)


@dataclass(frozen=True)
class UsbEvent:
    event_type: int
    transfer_type: int
    endpoint: int
    address: int
    bus: int
    sampled_at: float
    status: int
    length: int
    payload: bytes


def read_event(stream):
    header = stream.read(USBMON_HEADER.size)
    if len(header) != USBMON_HEADER.size:
        raise OSError("incomplete usbmon header")
    (_, event_type, transfer_type, endpoint, address, bus, _, _, seconds, micros,
     status, length, captured) = USBMON_HEADER.unpack(header)
    if captured > 1024 * 1024:
        raise OSError("usbmon capture exceeds the bounded reader buffer")
    payload = bytearray()
    while len(payload) < captured:
        chunk = stream.read(captured - len(payload))
        if not chunk:
            raise OSError("incomplete usbmon payload")
        payload.extend(chunk)
    return UsbEvent(event_type, transfer_type, endpoint, address, bus, seconds + micros / 1e6,
                    status, length, bytes(payload))


def ftdi_data(payload, packet_size):
    result = bytearray()
    for start in range(0, len(payload), packet_size):
        packet = payload[start:start + packet_size]
        if len(packet) < 2 or (len(packet) > 2 and packet[1] & FTDI_STATUS_ERRORS):
            raise ValueError("invalid FTDI data packet")
        result.extend(packet[2:])
    return bytes(result)


def valid_crc(frame):
    crc = 0xFFFF
    for byte in frame[:-2]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return frame[-2:] == crc.to_bytes(2, "little")


PUMP_INPUTS = (251, 4, 38, 64)
PUMP_HOLDINGS = (251, 3, 2100, 15)
ELECTRIC_METER = (32, 3, 0, 18)
HEAT_METER = (34, 3, 0, 17)
GROUPS = frozenset((PUMP_INPUTS, PUMP_HOLDINGS, ELECTRIC_METER, HEAT_METER))


def signed(word):
    return word - 65536 if word & 0x8000 else word


def temperature(word):
    measured = signed(word) / 10
    return measured if -100 <= measured <= 150 else None


def decode_group(key, payload):
    _, _, start, count = key
    words = struct.unpack(f">{count}H", payload)

    def word(address):
        return words[address - start]

    def double_word(address):
        return (word(address) << 16) | word(address + 1)

    if key == PUMP_INPUTS:
        return {
            "return_temperature": temperature(word(42)),
            "supply_temperature": temperature(word(43)),
            "outdoor_temperature": temperature(word(50)),
            "compressor_frequency": word(79) if word(79) != 0xFFFF else None,
            "defrost_active": int(bool(word(38) & 2)),
            "fault_active": int(any(word(address) for address in range(90, 102))),
        }
    if key == PUMP_HOLDINGS:
        return {
            "mode": word(2100) if word(2100) != 0xFFFF else None,
            "enabled": word(2101) if word(2101) in (0, 1) else None,
            "cooling_supply_target": temperature(word(2106)),
            "heating_supply_target": temperature(word(2107)),
        }
    if key == ELECTRIC_METER:
        return {"electric_power": signed(word(14)), "electric_energy": double_word(0) / 100}
    return {
        "flow": double_word(12) * 0.001667,
        "thermal_power": double_word(14) * 10,
        "thermal_energy": double_word(0) / 100,
    }


class PassiveRTU:
    def __init__(self, adapter):
        self.adapter = adapter
        self.tx = bytearray()
        self.rx = bytearray()
        self.pending = None
        self.last_tx_at = 0
        self.responses = {}

    def reset_exchange(self):
        self.tx.clear()
        self.rx.clear()
        self.pending = None

    def observe(self, event):
        adapter = self.adapter
        if (event.bus, event.address, event.transfer_type) != (adapter.bus, adapter.address, 3):
            return False
        if event.endpoint == adapter.send_endpoint and event.event_type == ord("S"):
            return self.send(event)
        if event.endpoint == adapter.receive_endpoint and event.event_type == ord("C"):
            return self.receive(event)
        if event.endpoint in (adapter.send_endpoint, adapter.receive_endpoint) and (
            event.event_type == ord("E") or (event.event_type == ord("C") and event.status != 0)
        ):
            self.reset_exchange()
        return False

    def send(self, event):
        if self.pending is not None or not 0 <= event.sampled_at - self.last_tx_at <= 0.25:
            self.reset_exchange()
        self.last_tx_at = event.sampled_at
        if len(event.payload) != event.length:
            self.reset_exchange()
            return False
        self.tx.extend(event.payload)
        if len(self.tx) < 8:
            return False
        if len(self.tx) == 8 and valid_crc(self.tx):
            key = struct.unpack(">BBHH", self.tx[:6])
            if key in GROUPS:
                self.pending = key, bytes(self.tx), event.sampled_at
        self.tx.clear()
        return False

    def receive(self, event):
        if self.pending is None:
            return False
        key, request, sent_at = self.pending
        if (event.status != 0 or len(event.payload) != event.length
                or not 0 <= event.sampled_at - sent_at <= REQUEST_TIMEOUT):
            self.reset_exchange()
            return False
        try:
            self.rx.extend(ftdi_data(event.payload, self.adapter.packet_size))
        except ValueError:
            self.reset_exchange()
            return False
        if request.startswith(self.rx):
            if self.rx == request:
                self.rx.clear()
            return False
        if self.rx.startswith(request):
            del self.rx[:len(request)]
        if len(self.rx) < 3:
            return False
        unit, function, _, count = key
        expected = 5 + count * 2
        if self.rx[:3] != bytes((unit, function, count * 2)) or len(self.rx) > expected:
            self.reset_exchange()
            return False
        if len(self.rx) != expected:
            return False
        valid = valid_crc(self.rx)
        if valid:
            fields = decode_group(key, self.rx[3:-2])
            self.responses[key] = (event.sampled_at, fields)
        self.reset_exchange()
        return valid

    def snapshot(self, now):
        values = {}
        for sampled_at, fields in self.responses.values():
            if 0 <= now - sampled_at < MAX_SAMPLE_AGE:
                values.update({name: {"value": value, "sampled_at": sampled_at}
                               for name, value in fields.items() if value is not None})
        return {"schema": 1, "values": values}


def write_snapshot(path, snapshot):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".snapshot-",
                                         dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            json.dump(snapshot, file, allow_nan=False, separators=(",", ":"), sort_keys=True)
            file.write("\n")
        temp.chmod(0o640)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def capture_dropped(fd):
    import fcntl

    statistics = bytearray(8)
    fcntl.ioctl(fd, USBMON_STATS, statistics, True)
    _, dropped = struct.unpack("=II", statistics)
    return dropped


def capture(tty, output, stop):
    tracker = None
    adapter = None
    last_output = {"schema": 1, "values": {}}
    write_snapshot(output, last_output)
    previous_error = None
    while not stop.is_set():
        try:
            current = find_adapter(tty)
            device = Path("/dev") / f"usbmon{current.bus}"
            fd = os.open(device, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb", buffering=0) as stream:
                if adapter != current:
                    tracker = PassiveRTU(current)
                    adapter = current
                    last_output = tracker.snapshot(time.time())
                    write_snapshot(output, last_output)
                previous_error = None
                LOG.info("Observing %s address %d, bulk endpoints %02x/%02x, packet size %d",
                         device, adapter.address, adapter.receive_endpoint, adapter.send_endpoint, adapter.packet_size)
                poller = select.poll()
                poller.register(stream, select.POLLIN)
                recheck = time.monotonic() + 5
                next_expiry_check = time.monotonic() + 1
                while not stop.is_set():
                    now = time.monotonic()
                    if now >= recheck:
                        if find_adapter(tty) != adapter:
                            break
                        recheck = now + 5
                    events = poller.poll(1000)
                    updated = False
                    if events:
                        if any(flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for _, flags in events):
                            raise OSError("usbmon disconnected")
                        updated = tracker.observe(read_event(stream))
                    if updated or now >= next_expiry_check:
                        if capture_dropped(stream.fileno()):
                            tracker.reset_exchange()
                            tracker.responses.clear()
                            raise OSError("usbmon dropped packets")
                        next_expiry_check = now + 1
                        current_output = tracker.snapshot(time.time())
                        if current_output != last_output:
                            write_snapshot(output, current_output)
                            last_output = current_output
        except (OSError, ValueError) as error:
            if str(error) != previous_error:
                LOG.warning("Capture unavailable: %s", error)
                previous_error = str(error)
            if tracker is not None:
                tracker.reset_exchange()
                current_output = tracker.snapshot(time.time())
                if current_output != last_output:
                    write_snapshot(output, current_output)
                    last_output = current_output
            stop.wait(5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tty", default="ttyUSB0", help="Adapter sysfs identifier. The TTY is never opened.")
    parser.add_argument("--output", type=Path, default=Path("/run/pompmp-telemetry/snapshot.json"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    capture(args.tty, args.output, stop)


if __name__ == "__main__":
    main()
