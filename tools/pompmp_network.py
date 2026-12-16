#!/usr/bin/python3 -Es
"""Report wlan0 and stage, confirm or roll back an optional Wi-Fi change."""

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


INTERFACE = "wlan0"
CONTROL = Path("/run/wpa_supplicant") / INTERFACE
CONFIG = Path("/etc/wpa_supplicant/wpa_supplicant.conf")
RUNTIME = Path("/run/pompmp-network")
HELPER = "/usr/local/libexec/pompmp-ha/network"
SYSTEMCTL = "/usr/bin/systemctl"
WATCHDOG = "wifi-monitor.service"
ROLLBACK_SECONDS = 120
APPLY_DELAY = 6
SCAN_TIMEOUT = 12
MAX_CONFIG = 65536
MAX_INPUT = 1024
MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", re.IGNORECASE)


class RequestError(ValueError):
    pass


class BackendError(RuntimeError):
    pass


class TrialBusy(BackendError):
    pass


def read_payload(stream):
    raw = stream.read(MAX_INPUT + 1)
    if not raw or len(raw) > MAX_INPUT:
        raise RequestError("Invalid request payload.")

    def object_pairs(items):
        parsed = dict(items)
        if len(parsed) != len(items):
            raise RequestError("Duplicate request keys.")
        return parsed

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=object_pairs)
    except (ValueError, RecursionError):
        raise RequestError("Invalid JSON request.") from None


def encode_ssid(value):
    if not isinstance(value, str) or not value.isprintable():
        raise RequestError("SSID must be plain text.")
    try:
        raw = value.encode("utf-8")
    except UnicodeError:
        raise RequestError("SSID must be valid UTF-8.") from None
    if not 1 <= len(raw) <= 32:
        raise RequestError("SSID must contain 1–32 UTF-8 bytes.")
    return raw


def credentials(payload):
    if not isinstance(payload, dict) or set(payload) != {"ssid", "password", "hidden"}:
        raise RequestError("Request must contain ssid, password and hidden.")
    ssid = encode_ssid(payload["ssid"])
    password = payload["password"]
    hidden = payload["hidden"]
    if not isinstance(password, str) or type(hidden) is not bool:
        raise RequestError("Invalid Wi-Fi credentials.")
    if password == "":
        return ssid.hex(), None, hidden
    if re.fullmatch(r"[a-fA-F0-9]{64}", password):
        return ssid.hex(), password.lower(), hidden
    try:
        raw = password.encode("utf-8")
    except UnicodeError:
        raise RequestError("Invalid Wi-Fi credentials.") from None
    if not password.isprintable() or not 8 <= len(raw) <= 63:
        raise RequestError("Wi-Fi password must contain 8–63 printable bytes or be a 64-digit PSK.")
    psk = hashlib.pbkdf2_hmac("sha1", raw, ssid, 4096, dklen=32).hex()
    return ssid.hex(), psk, hidden


def read_token(payload):
    if not isinstance(payload, dict) or set(payload) != {"token"}:
        raise RequestError("Request must contain a trial token.")
    token = payload["token"]
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        raise RequestError("Invalid trial token.")
    return token


def run_command(*args, timeout=8):
    try:
        return subprocess.run(
            args, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        raise BackendError("A local networking command failed.") from None


@contextmanager
def wpa_socket():
    with tempfile.TemporaryDirectory(prefix="pompmp-wpa-", dir=RUNTIME) as folder:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.bind(str(Path(folder) / "ctl"))
            sock.connect(str(CONTROL))
            yield WpaControl(sock)


class WpaControl:
    def __init__(self, sock):
        self.socket = sock
        self.events = []

    def receive(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.socket.settimeout(remaining)
        return self.socket.recv(65536)

    def command(self, request, *, timeout=4):
        deadline = time.monotonic() + timeout
        self.socket.settimeout(timeout)
        try:
            self.socket.send(request.encode("ascii"))
            while True:
                reply = self.receive(deadline)
                if re.match(rb"^<[0-9]+>", reply):
                    if len(self.events) < 128:
                        self.events.append(reply)
                else:
                    return reply
        except OSError:
            raise BackendError("The Wi-Fi control socket did not answer.") from None

    def ok(self, request):
        if self.command(request).strip() != b"OK":
            raise BackendError("The Wi-Fi controller rejected a configuration operation.")

    def scan(self):
        self.ok("ATTACH")
        status = self.command("SCAN").strip()
        if status not in (b"OK", b"FAIL-BUSY"):
            raise BackendError("The Wi-Fi controller could not start a scan.")
        deadline = time.monotonic() + SCAN_TIMEOUT
        events = iter(self.events)
        try:
            while True:
                event = next(events, None)
                if event is None:
                    event = self.receive(deadline)
                if b"CTRL-EVENT-SCAN-RESULTS" in event:
                    return self.command("SCAN_RESULTS")
                if b"CTRL-EVENT-SCAN-FAILED" in event:
                    raise BackendError("The Wi-Fi scan failed.")
        except OSError:
            raise BackendError("The Wi-Fi scan timed out.") from None


def parse_lines(payload):
    return dict(line.split(b"=", 1) for line in payload.splitlines() if b"=" in line)


def unescape_ssid(value):
    result = bytearray()
    escapes = {ord("\\"): b"\\", ord('"'): b'"', ord("n"): b"\n", ord("r"): b"\r",
               ord("t"): b"\t", ord("e"): b"\x1b"}
    index = 0
    while index < len(value):
        byte = value[index]
        index += 1
        if byte == 92 and index < len(value):
            escaped = value[index]
            if escaped == ord("x") and re.fullmatch(rb"[0-9a-fA-F]{2}", value[index + 1:index + 3]):
                result.append(int(value[index + 1:index + 3], 16))
                index += 3
                continue
            if escaped in escapes:
                result.extend(escapes[escaped])
                index += 1
                continue
        result.append(byte)
    return bytes(result)


def display_ssid(value):
    try:
        text = unescape_ssid(value).decode("utf-8")
        encode_ssid(text)
    except (UnicodeError, RequestError):
        return None
    return text


def dbm(value):
    try:
        level = int(value)
    except (ValueError, TypeError):
        return None
    return level if -127 <= level < 0 else None


def mac_address(value):
    try:
        formatted = value.decode("ascii").lower()
    except (AttributeError, UnicodeError):
        return None
    return formatted if MAC.fullmatch(formatted) and formatted != "00:00:00:00:00:00" else None


def usable_ip(raw):
    try:
        address = ipaddress.IPv4Address(raw)
    except (ipaddress.AddressValueError, TypeError):
        return None
    if address.is_unspecified or address.is_loopback or address.is_link_local or address.is_multicast:
        return None
    if address.is_reserved:
        return None
    return str(address)


def wlan_addresses():
    result = run_command("/bin/ip", "-j", "-4", "address", "show", "dev", INTERFACE, "scope", "global")
    if result.returncode:
        return set()
    try:
        interfaces = json.loads(result.stdout)
    except ValueError:
        return set()
    return {
        address for interface in interfaces if interface.get("ifname") == INTERFACE
        for info in interface.get("addr_info", [])
        if "tentative" not in info.get("flags", []) and "dadfailed" not in info.get("flags", [])
        if (address := usable_ip(info.get("local"))) is not None
    }


def active_address(control_status, addresses):
    try:
        ip = usable_ip(control_status.get(b"ip_address", b"").decode("ascii"))
    except UnicodeError:
        return None
    return ip if ip in addresses else None


def security_kind(flags):
    capabilities = re.findall(rb"\[([^\]]+)\]", flags.upper())
    wpa = any(cap.startswith(b"WPA-") and b"PSK" in cap for cap in capabilities)
    wpa2 = any(cap.startswith((b"WPA2-", b"RSN-")) and b"PSK" in cap for cap in capabilities)
    sae = any(b"SAE" in cap for cap in capabilities)
    if wpa2 and sae:
        return "wpa2-wpa3-personal"
    if wpa and wpa2:
        return "wpa-wpa2-personal"
    if wpa2:
        return "wpa2-personal"
    if wpa:
        return "wpa-personal"
    if sae:
        return "wpa3-personal"
    if any(b"EAP" in cap or b"IEEE8021X" in cap for cap in capabilities):
        return "enterprise"
    if capabilities and set(capabilities) <= {b"ESS", b"WPS", b"WPS-PBC", b"WPS-PIN", b"P2P"}:
        return "open"
    return "unsupported"


def scan_networks(payload):
    if not payload.startswith(b"bssid / frequency / signal level / flags / ssid"):
        raise BackendError("The controller did not return current Wi-Fi scan results.")
    networks = {}
    for row in payload.splitlines()[1:]:
        fields = row.split(b"\t", 4)
        if len(fields) != 5:
            continue
        _, _, signal, flags, raw_ssid = fields
        ssid = display_ssid(raw_ssid)
        level = dbm(signal)
        if ssid is not None and level is not None and (
            ssid not in networks or networks[ssid]["signal_dbm"] < level
        ):
            networks[ssid] = {"ssid": ssid, "signal_dbm": level, "security": security_kind(flags)}
    return sorted(networks.values(), key=lambda network: (-network["signal_dbm"], network["ssid"]))[:32]


def check_runtime():
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    metadata = RUNTIME.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o077:
        raise BackendError("Wi-Fi trial state directory must be restricted to root.")


@contextmanager
def trial_lock(*, wait=False):
    import fcntl

    descriptor = os.open(RUNTIME / "state.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise TrialBusy("A Wi-Fi trial operation is already in progress.") from None
        yield
    finally:
        os.close(descriptor)


def atomic_write(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def config_bytes(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or (
            os.name == "posix" and (metadata.st_uid != os.geteuid() or metadata.st_mode & 0o022)
        ):
            raise BackendError("The Wi-Fi configuration is not a trusted file.")
        config = stream.read(MAX_CONFIG + 1)
    if not config or len(config) > MAX_CONFIG:
        raise BackendError("The existing Wi-Fi configuration has an unsupported size.")
    return config


def digest(data):
    return hashlib.sha256(data).hexdigest()


def candidate_properties(state):
    props = {
        "ssid": state["ssid"], "scan_ssid": str(int(state["hidden"])),
        "key_mgmt": "NONE" if state["psk"] is None else "WPA-PSK",
        "priority": str(state["priority"]),
    }
    if state["psk"] is not None:
        props["psk"] = state["psk"]
    return props


def candidate_config(original, state):
    stanza = "".join(f"\t{key}={value}\n" for key, value in candidate_properties(state).items())
    updated = original + b"\nnetwork={\n" + stanza.encode("ascii") + b"}\n"
    if len(updated) > MAX_CONFIG:
        raise BackendError("The Wi-Fi configuration has reached its size limit.")
    return updated


def next_priority(wpa):
    response = wpa.command("LIST_NETWORKS")
    if not response.startswith(b"network id"):
        raise BackendError("The controller did not return its known networks.")
    highest = 0
    for row in response.splitlines()[1:]:
        network = row.split(b"\t", 1)[0]
        if not network.isdigit():
            raise BackendError("The controller returned an invalid known network.")
        priority = wpa.command(f"GET_NETWORK {int(network)} priority").strip()
        if not re.fullmatch(rb"-?[0-9]{1,10}", priority):
            raise BackendError("The controller returned an invalid network priority.")
        highest = max(highest, int(priority))
    if highest >= 2147483647:
        raise BackendError("The Wi-Fi network priority cannot be increased.")
    return highest + 1


class NetworkBackend:
    def __init__(
        self, *, runtime=RUNTIME, configuration=CONFIG, wpa=wpa_socket, commands=run_command,
        addresses=wlan_addresses, clock=time.monotonic,
    ):
        self.state_file = runtime / "trial.json"
        self.configuration = configuration
        self.wpa = wpa
        self.run = commands
        self.addresses = addresses
        self.clock = clock

    def network(self):
        state = {
            "schema": 1, "interface": INTERFACE, "ssid": None, "ip": None, "mac": None,
            "signal_dbm": None, "wifi_available": False,
        }
        try:
            path = Path("/sys/class/net") / INTERFACE / "address"
            state["mac"] = mac_address(path.read_bytes().strip())
        except OSError:
            pass
        try:
            with self.wpa() as wpa:
                status = parse_lines(wpa.command("STATUS"))
                state["wifi_available"] = b"wpa_state" in status
                state["mac"] = mac_address(status.get(b"address")) or state["mac"]
                if status.get(b"wpa_state") != b"COMPLETED":
                    return state
                state["ssid"] = display_ssid(status.get(b"ssid", b""))
                state["ip"] = active_address(status, self.addresses())
                signal = parse_lines(wpa.command("SIGNAL_POLL"))
                second_status = parse_lines(wpa.command("STATUS"))
                if (second_status.get(b"wpa_state") != b"COMPLETED"
                        or second_status.get(b"id") != status.get(b"id")
                        or second_status.get(b"bssid") != status.get(b"bssid")):
                    state.update(ssid=None, ip=None)
                    return state
                state["signal_dbm"] = dbm(signal.get(b"RSSI"))
        except (OSError, BackendError):
            state.update(ssid=None, ip=None, signal_dbm=None)
        return state

    def scan(self):
        state = self.load()
        if state is not None and state["status"] == "pending":
            raise BackendError("Wi-Fi scanning is unavailable during a trial.")
        with self.wpa() as wpa:
            return {"schema": 1, "networks": scan_networks(wpa.scan())}

    def load(self):
        try:
            with self.state_file.open("rb") as file:
                raw = file.read(4097)
        except FileNotFoundError:
            return None
        try:
            state = json.loads(raw)
        except (ValueError, RecursionError):
            raise BackendError("Wi-Fi trial state could not be read.") from None
        if len(raw) > 4096 or not isinstance(state, dict) or state.get("status") not in (
            "pending", "confirmed", "rolled_back",
        ):
            raise BackendError("Wi-Fi trial state is invalid.")
        return state

    def store(self, state):
        atomic_write(self.state_file, json.dumps(state, separators=(",", ":"), allow_nan=False).encode("ascii"))

    def selected(self, token):
        state = self.load()
        if state is None or not hmac.compare_digest(token, state["token"]):
            raise RequestError("The Wi-Fi trial token is unknown.")
        return state

    def schedule(self, action, generation, delay):
        args = [
            "/usr/bin/systemd-run", "--quiet", "--collect", f"--unit=pompmp-wifi-{action}-{generation}",
            f"--on-active={delay}s", "--timer-property=AccuracySec=250ms", "--property=UMask=0077",
        ]
        if action == "rollback":
            args.extend(("--property=Restart=on-failure", "--property=RestartSec=5s"))
        args.extend(("/usr/bin/python3", "-I", HELPER, action, generation))
        if self.run(*args).returncode:
            raise BackendError("The independent Wi-Fi trial timer could not be armed.")

    def stage(self, ssid, psk, hidden):
        previous = self.load()
        if previous is not None:
            if previous["status"] == "pending":
                if self.clock() < previous["deadline"] or previous["phase"] == "committing":
                    raise BackendError("A Wi-Fi trial is already pending.")
                self.rollback(previous)
            self.restore_watchdog(previous)
        original = config_bytes(self.configuration)
        with self.wpa() as wpa:
            if b"wpa_state" not in parse_lines(wpa.command("STATUS")):
                raise BackendError("Wi-Fi control is unavailable.")
        state = {
            "status": "pending", "phase": "staged", "token": secrets.token_hex(16),
            "generation": secrets.token_hex(8), "deadline": self.clock() + ROLLBACK_SECONDS,
            "ssid": ssid, "psk": psk, "hidden": hidden, "candidate": None, "watchdog": False,
            "original_digest": digest(original),
        }
        self.store(state)
        try:
            self.schedule("rollback", state["generation"], ROLLBACK_SECONDS)
            self.schedule("apply", state["generation"], APPLY_DELAY)
        except BackendError:
            self.finish(state, "rolled_back")
            raise
        return {"schema": 1, "token": state["token"], "rollback_seconds": ROLLBACK_SECONDS}

    def pause_watchdog(self, state):
        if self.run(SYSTEMCTL, "is-active", "--quiet", WATCHDOG).returncode == 0:
            state["watchdog"] = True
            self.store(state)
            if self.run(SYSTEMCTL, "stop", WATCHDOG, timeout=15).returncode:
                raise BackendError("The watchdog could not be paused for the Wi-Fi trial.")

    def restore_watchdog(self, state):
        if state.get("watchdog"):
            if self.run(SYSTEMCTL, "start", "--no-block", WATCHDOG).returncode:
                raise BackendError("The Wi-Fi watchdog could not be resumed.")
            state["watchdog"] = False
            self.store(state)

    def finish(self, state, status):
        state["status"] = status
        state["phase"] = status
        state.pop("psk", None)
        state.pop("ready", None)
        self.store(state)
        self.restore_watchdog(state)
        return {"schema": 1, "status": status}

    def apply(self, generation):
        state = self.load()
        if state is None or state["generation"] != generation or state["phase"] != "staged":
            return
        if self.clock() >= state["deadline"] or digest(config_bytes(self.configuration)) != state["original_digest"]:
            self.finish(state, "rolled_back")
            return
        state["phase"] = "applying"
        self.store(state)
        try:
            with self.wpa() as wpa:
                self.pause_watchdog(state)
                state["priority"] = next_priority(wpa)
                network = wpa.command("ADD_NETWORK").strip()
                if not re.fullmatch(rb"[0-9]{1,10}", network):
                    raise BackendError("The controller did not create a candidate Wi-Fi network.")
                state["candidate"] = int(network)
                self.store(state)
                for name, value in candidate_properties(state).items():
                    wpa.ok(f"SET_NETWORK {state['candidate']} {name} {value}")
                if self.clock() >= state["deadline"]:
                    raise BackendError("The Wi-Fi trial expired before activation.")
                wpa.ok(f"ENABLE_NETWORK {state['candidate']}")
                wpa.ok("REASSOCIATE")
                state["phase"] = "trial"
                self.store(state)
        except (OSError, BackendError):
            self.rollback(state)
            raise

    def rollback(self, state):
        if state["status"] != "pending":
            self.restore_watchdog(state)
            return {"schema": 1, "status": state["status"]}
        if state["phase"] == "committing" and digest(config_bytes(self.configuration)) == state["new_digest"]:
            return self.finish(state, "confirmed")
        if state["phase"] in ("applying", "trial", "committing"):
            try:
                with self.wpa() as wpa:
                    wpa.ok("RECONFIGURE")
            except (OSError, BackendError):
                self.restore_watchdog(state)
                raise
        return self.finish(state, "rolled_back")

    def timed_rollback(self, generation):
        state = self.load()
        if state is not None and state["generation"] == generation:
            self.rollback(state)

    def confirm(self, token):
        state = self.selected(token)
        if state["status"] != "pending" or state["phase"] == "committing" or self.clock() >= state["deadline"]:
            return self.rollback(state)
        pending = {"schema": 1, "status": "pending"}
        if state["phase"] != "trial":
            return pending
        with self.wpa() as wpa:
            status = parse_lines(wpa.command("STATUS"))
        bssid = mac_address(status.get(b"bssid"))
        ip = active_address(status, self.addresses())
        if not (
            status.get(b"wpa_state") == b"COMPLETED" and ip is not None and bssid is not None
            and status.get(b"id") == str(state["candidate"]).encode("ascii")
            and unescape_ssid(status.get(b"ssid", b"")).hex() == state["ssid"]
        ):
            if state.pop("ready", None) is not None:
                self.store(state)
            return pending
        now = self.clock()
        previous = state.get("ready")
        if previous is None or previous[:2] != [ip, bssid]:
            state["ready"] = [ip, bssid, now]
            self.store(state)
            return pending
        if now - previous[2] < 2:
            return pending
        original = config_bytes(self.configuration)
        if digest(original) != state["original_digest"] or now >= state["deadline"]:
            return self.rollback(state)
        updated = candidate_config(original, state)
        state["phase"] = "committing"
        state["new_digest"] = digest(updated)
        self.store(state)
        if self.clock() >= state["deadline"] or config_bytes(self.configuration) != original:
            return self.rollback(state)
        atomic_write(self.configuration, updated)
        return self.finish(state, "confirmed")

    def cancel(self, token):
        return self.rollback(self.selected(token))


def main(argv, input_stream=None):
    if input_stream is None:
        input_stream = sys.stdin.buffer
    try:
        if not argv:
            raise RequestError("Expected a Wi-Fi operation.")
        action, *options = argv
        internal = action in {"apply", "rollback"}
        if internal:
            if len(options) != 1 or not re.fullmatch(r"[a-f0-9]{16}", options[0]):
                raise RequestError("Invalid Wi-Fi trial job.")
        elif options or action not in {"network", "wifi-scan", "wifi-stage", "wifi-confirm", "wifi-cancel"}:
            raise RequestError("Invalid Wi-Fi operation.")
        if os.geteuid() != 0:
            raise BackendError("The Wi-Fi helper must run as root.")
        check_runtime()
        backend = NetworkBackend()
        if action == "network":
            result = backend.network()
        elif action == "wifi-scan":
            with trial_lock():
                result = backend.scan()
        else:
            payload = None if internal else read_payload(input_stream)
            try:
                with trial_lock(wait=internal):
                    if action == "wifi-stage":
                        result = backend.stage(*credentials(payload))
                    elif action == "wifi-confirm":
                        result = backend.confirm(read_token(payload))
                    elif action == "wifi-cancel":
                        result = backend.cancel(read_token(payload))
                    else:
                        job = backend.apply if action == "apply" else backend.timed_rollback
                        job(options[0])
                        return 0
            except TrialBusy:
                if action != "wifi-confirm":
                    raise
                result = {"schema": 1, "status": backend.selected(read_token(payload))["status"]}
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True, allow_nan=False))
    except RequestError as error:
        print(error, file=sys.stderr)
        return 2
    except BackendError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError):
        print("The local Wi-Fi operation failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
