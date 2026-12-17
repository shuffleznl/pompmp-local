"""SSH protocol and telemetry validation for the local controller."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field, replace
from ipaddress import ip_address
import json
import math
from pathlib import Path
import re
import stat
import time

from .const import (
    BINARY_METRICS,
    MAX_CLOCK_SKEW,
    MAX_SAMPLE_AGE,
    MODES,
    NUMERIC_METRICS,
    REPORTED_MODES,
)

SSH_EXECUTABLE = "/usr/bin/ssh"
READ_TIMEOUT = 10
MODE_TIMEOUT = 60
WIFI_SCAN_TIMEOUT = 20
WIFI_STAGE_TIMEOUT = 20
MAX_INPUT = 512
MAX_OUTPUT = 65_536
_DNS_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_USERNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
_MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_PSK = re.compile(r"[0-9a-fA-F]{64}")
_HEATING_WRITE = "set-heating-temperature"
_STDIN_COMMANDS = ("wifi-stage", "wifi-confirm", "wifi-cancel", _HEATING_WRITE)
_COMMANDS = ("status", "telemetry", "network", "wifi-scan", "heating-temperature", *MODES, *_STDIN_COMMANDS)
CONF_HOST_KEY_ALIAS = "host_key_alias"


class ClientError(Exception):
    """The SSH request did not complete successfully."""


class SSHConnectionError(ClientError):
    """OpenSSH timed out or failed before returning a controller result."""


class ResponseError(ClientError):
    """The response did not match the controller protocol."""


class ConfigError(ValueError):
    """A config-flow field could not be validated."""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(reason)
        self.field = field
        self.reason = reason


@dataclass(frozen=True)
class NetworkStatus:
    """Current status of the Pi's Wi-Fi interface."""

    interface: str
    ssid: str | None
    ip: str | None
    mac: str | None
    signal_dbm: int | None
    wifi_available: bool


@dataclass(frozen=True)
class HeatingTemperature:
    """Effective fixed heating-water setting and the Pi's permitted range."""

    temperature: int
    minimum: int
    maximum: int


@dataclass(frozen=True)
class WifiNetwork:
    """A scanned access point advertised by its network name."""

    ssid: str
    signal_dbm: int
    security: str


@dataclass(frozen=True)
class WifiTrial:
    """A pending network change with automatic rollback."""

    token: str = field(repr=False)
    rollback_seconds: int


@dataclass(frozen=True)
class Sample:
    """One measured value and its producer timestamp."""

    value: int | float
    sampled_at: float

    def fresh(self, now: float) -> bool:
        """Return whether the original measurement is recent enough."""
        return -MAX_CLOCK_SKEW <= now - self.sampled_at < MAX_SAMPLE_AGE


def _storage_file(storage: Path, raw: str, field: str, *, forbidden_mode: int) -> Path:
    try:
        path = (storage / raw).resolve(strict=True)
        # OpenSSH expands these characters in path options.
        if not path.is_relative_to(storage) or any(c in str(path) for c in '%$"\\\r\n'):
            raise ConfigError(field, "invalid_path")
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size == 0:
            raise ConfigError(field, "invalid_path")
        if metadata.st_mode & forbidden_mode:
            raise ConfigError(field, "insecure_permissions")
        with path.open("rb"):
            pass
        return path
    except (OSError, RuntimeError, ValueError) as err:
        if isinstance(err, ConfigError):
            raise
        raise ConfigError(field, "invalid_path") from err


def _host_value(raw: str) -> str:
    if not isinstance(raw, str):
        raise ConfigError("host", "invalid_host")
    host = raw.strip()
    if not host or any(c in "/\\@[]" or c.isspace() or not c.isprintable() for c in host):
        raise ConfigError("host", "invalid_host")
    try:
        ip_address(host)
    except ValueError:
        if len(host) > 254 or not all(_DNS_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")):
            raise ConfigError("host", "invalid_host") from None
    return host


def _host_key_alias(raw: str | None, port: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigError("host", "invalid_host")
    if port == 22:
        return _host_value(raw)
    suffix = f"]:{port}"
    if not raw.startswith("[") or not raw.endswith(suffix):
        raise ConfigError("host", "invalid_host")
    return f"[{_host_value(raw[1:-len(suffix)])}]:{port}"


def _printable_utf8_length(value: object, minimum: int, maximum: int) -> bool:
    if not isinstance(value, str) or not value.isprintable():
        return False
    try:
        return minimum <= len(value.encode("utf-8")) <= maximum
    except UnicodeError:
        return False


def validate_wifi_credentials(ssid: str, password: str, hidden: bool) -> None:
    """Validate byte lengths without changing the Wi-Fi credentials."""
    if not _printable_utf8_length(ssid, 1, 32):
        raise ConfigError("ssid", "invalid_ssid")
    if not isinstance(password, str) or (
        password and not _printable_utf8_length(password, 8, 63) and not _PSK.fullmatch(password)
    ):
        raise ConfigError("password", "invalid_wifi_password")
    if type(hidden) is not bool:
        raise ConfigError("hidden", "invalid_hidden")


def _json_object(output: bytes, kind: str) -> dict:
    try:
        document = json.loads(output)
    except (UnicodeError, ValueError, RecursionError) as err:
        raise ResponseError(f"Invalid {kind} JSON") from err
    if not isinstance(document, dict) or type(document.get("schema")) is not int or document["schema"] != 1:
        raise ResponseError(f"Unsupported {kind} schema")
    return document


def parse_heating_temperature(output: bytes) -> HeatingTemperature:
    """Validate the confirmed range and setpoint reported by the Pi."""
    data = _json_object(output, "heating temperature")
    temperature, minimum, maximum = (data.get(key) for key in ("temperature", "minimum", "maximum"))
    if any(type(value) is not int for value in (temperature, minimum, maximum)) or not (
        0 <= minimum <= temperature <= maximum <= 100
    ):
        raise ResponseError("Invalid heating temperature setting")
    return HeatingTemperature(temperature, minimum, maximum)


def _finite(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def parse_telemetry(output: bytes, now: float) -> dict[str, Sample]:
    """Validate the schema and retain independently valid fields."""
    document = _json_object(output, "telemetry")
    if not isinstance(document.get("values"), dict):
        raise ResponseError("Unsupported telemetry schema")

    samples = {}
    for metric, field in document["values"].items():
        if not isinstance(field, dict):
            continue
        value, timestamp = field.get("value"), field.get("sampled_at")
        if not _finite(value) or not _finite(timestamp) or timestamp <= 0:
            continue
        if metric in BINARY_METRICS:
            if value not in (0, 1):
                continue
        elif metric == "mode":
            if value not in REPORTED_MODES:
                continue
        elif metric not in NUMERIC_METRICS:
            continue
        sample = Sample(value, timestamp)
        if sample.fresh(now):
            samples[metric] = sample
    return samples


@dataclass(frozen=True)
class Client:
    """One pinned, restricted OpenSSH endpoint."""

    host: str
    port: int
    username: str
    private_key: Path
    known_hosts: Path
    host_key_alias: str | None = None

    @classmethod
    def from_config(
        cls, storage: Path, host: str, port: int, username: str,
        private_key: str, known_hosts: str, host_key_alias: str | None = None,
    ) -> Client:
        """Validate endpoint and credentials in the executor."""
        host = _host_value(host)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConfigError("port", "invalid_port")
        username = username.strip()
        if not _USERNAME.fullmatch(username):
            raise ConfigError("username", "invalid_username")
        storage = storage.resolve()
        identity = _storage_file(storage, private_key, "private_key", forbidden_mode=0o077)
        pins = _storage_file(storage, known_hosts, "known_hosts", forbidden_mode=0o022)
        if pins == identity:
            raise ConfigError("known_hosts", "invalid_path")
        return cls(host, port, username, identity, pins, _host_key_alias(host_key_alias, port))

    def for_host(self, host: str) -> Client:
        """Change the locator while keeping the original pinned SSH identity."""
        host = _host_value(host)
        if host == self.host:
            return self
        original = self.host.lower()
        alias = self.host_key_alias or (original if self.port == 22 else f"[{original}]:{self.port}")
        return replace(self, host=host, host_key_alias=alias)

    def _argv(self, command: str, *, has_input: bool = False) -> tuple[str, ...]:
        if command not in _COMMANDS or (command in _STDIN_COMMANDS) != has_input:
            raise ValueError("Unsupported controller command")
        alias = ("-o", f"HostKeyAlias={self.host_key_alias}") if self.host_key_alias else ()
        return (
            SSH_EXECUTABLE, "-F", "/dev/null", *(() if has_input else ("-n",)), "-T",
            "-p", str(self.port), "-l", self.username, "-i", str(self.private_key),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "PreferredAuthentications=publickey", "-o", "StrictHostKeyChecking=yes",
            "-o", f'UserKnownHostsFile="{self.known_hosts}"', "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no", "-o", "ClearAllForwardings=yes",
            "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1", *alias, "--", self.host, command,
        )

    async def _run(self, command: str, *, input: bytes | None = None) -> bytes:
        if input is not None and len(input) > MAX_INPUT:
            raise ValueError("Controller request exceeds maximum size")
        timeout = READ_TIMEOUT
        if command in MODES or command == _HEATING_WRITE:
            timeout = MODE_TIMEOUT
        elif command == "wifi-scan":
            timeout = WIFI_SCAN_TIMEOUT
        elif command == "wifi-stage":
            timeout = WIFI_STAGE_TIMEOUT
        try:
            process = await asyncio.create_subprocess_exec(
                *self._argv(command, has_input=input is not None),
                stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            raise ClientError("Unable to start OpenSSH") from err

        try:
            async with asyncio.timeout(timeout):
                if input is not None:
                    assert process.stdin is not None
                    try:
                        with suppress(BrokenPipeError, ConnectionResetError):
                            process.stdin.write(input)
                            await process.stdin.drain()
                    finally:
                        process.stdin.close()
                assert process.stdout is not None
                try:
                    await process.stdout.readexactly(MAX_OUTPUT + 1)
                except asyncio.IncompleteReadError as eof:
                    output = eof.partial
                else:
                    raise ResponseError("Controller response exceeds maximum size")
                returncode = await process.wait()
        except TimeoutError as err:
            raise SSHConnectionError("Controller request timed out") from err
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()

        if returncode == 255:
            raise SSHConnectionError("Controller SSH request failed with exit status 255")
        if returncode != 0:
            raise ClientError(f"Controller SSH request failed with exit status {returncode}")
        return output

    async def async_mode(self, command: str = "status") -> str:
        """Read mode or send a fixed mode request."""
        if command not in ("status", *MODES):
            raise ValueError("Unsupported mode request")
        mode = (await self._run(command)).decode("ascii", errors="replace").strip()
        if mode not in MODES:
            raise ResponseError("Invalid controller mode")
        return mode

    async def async_telemetry(self) -> dict[str, Sample]:
        """Read measurements without initiating new Modbus traffic."""
        return parse_telemetry(await self._run("telemetry"), time.time())

    async def async_heating_temperature(self) -> HeatingTemperature:
        """Read the effective fixed heating-water setting."""
        return parse_heating_temperature(await self._run("heating-temperature"))

    async def async_set_heating_temperature(self, temperature: int) -> HeatingTemperature:
        """Send the integer once and require a matching controller readback."""
        if type(temperature) is not int:
            raise ValueError("Heating temperature must be an integer")
        output = await self._run(_HEATING_WRITE, input=json.dumps({"temperature": temperature}).encode())
        result = parse_heating_temperature(output)
        if result.temperature != temperature:
            raise ResponseError("Controller did not confirm the requested heating temperature")
        return result

    async def async_network(self) -> NetworkStatus:
        """Read network diagnostics from the original controller."""
        data = _json_object(await self._run("network"), "network")
        interface, ssid, ip = data.get("interface"), data.get("ssid"), data.get("ip")
        mac, signal, available = data.get("mac"), data.get("signal_dbm"), data.get("wifi_available")
        if (interface != "wlan0" or type(available) is not bool
                or (ssid is not None and not _printable_utf8_length(ssid, 1, 32))
                or (mac is not None and (not isinstance(mac, str) or not _MAC.fullmatch(mac)))
                or (signal is not None and type(signal) is not int)):
            raise ResponseError("Invalid network status")
        if ip is not None:
            try:
                if not isinstance(ip, str):
                    raise ValueError
                ip_address(ip)
            except ValueError:
                raise ResponseError("Invalid network address") from None
        return NetworkStatus(interface, ssid, ip, mac, signal, available)

    async def async_wifi_scan(self) -> list[WifiNetwork]:
        """Read the Wi-Fi scan list without changing the active network."""
        data = _json_object(await self._run("wifi-scan"), "Wi-Fi scan")
        if not isinstance(data.get("networks"), list):
            raise ResponseError("Invalid Wi-Fi scan list")
        networks = []
        for item in data["networks"]:
            if not isinstance(item, dict):
                continue
            ssid, signal, security = item.get("ssid"), item.get("signal_dbm"), item.get("security")
            if _printable_utf8_length(ssid, 1, 32) and type(signal) is int and isinstance(security, str):
                networks.append(WifiNetwork(ssid, signal, security))
        return networks

    async def async_wifi_stage(self, ssid: str, password: str, hidden: bool) -> WifiTrial:
        """Send credentials once over SSH stdin and return the trial token."""
        validate_wifi_credentials(ssid, password, hidden)
        payload = json.dumps({"ssid": ssid, "password": password, "hidden": hidden}, ensure_ascii=False).encode()
        data = _json_object(await self._run("wifi-stage", input=payload), "Wi-Fi trial")
        token, seconds = data.get("token"), data.get("rollback_seconds")
        if not isinstance(token, str) or not _TOKEN.fullmatch(token) or type(seconds) is not int or not 1 <= seconds <= 300:
            raise ResponseError("Invalid Wi-Fi trial response")
        return WifiTrial(token, seconds)

    async def _wifi_trial_action(self, command: str, token: str) -> str:
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise ValueError("Invalid Wi-Fi trial token")
        payload = json.dumps({"token": token}).encode()
        data = _json_object(await self._run(command, input=payload), "Wi-Fi trial result")
        status = data.get("status")
        if status not in ("pending", "confirmed", "rolled_back"):
            raise ResponseError("Invalid Wi-Fi trial status")
        return status

    async def async_wifi_confirm(self, token: str) -> str:
        """Confirm a reachable network trial or read its pending status."""
        return await self._wifi_trial_action("wifi-confirm", token)

    async def async_wifi_cancel(self, token: str) -> str:
        """Cancel an unconfirmed trial without changing a confirmed network."""
        return await self._wifi_trial_action("wifi-cancel", token)
