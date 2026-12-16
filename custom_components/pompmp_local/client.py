"""SSH protocol and telemetry validation for the local controller."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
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
MAX_OUTPUT = 65_536
_DNS_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_USERNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")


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
    host = raw.strip()
    if not host or any(c in "/\\@[]" or c.isspace() or not c.isprintable() for c in host):
        raise ConfigError("host", "invalid_host")
    try:
        ip_address(host)
    except ValueError:
        if len(host) > 254 or not all(_DNS_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")):
            raise ConfigError("host", "invalid_host") from None
    return host


def _finite(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def parse_telemetry(output: bytes, now: float) -> dict[str, Sample]:
    """Validate the schema and retain independently valid fields."""
    try:
        document = json.loads(output)
    except (UnicodeError, ValueError, RecursionError) as err:
        raise ResponseError("Invalid telemetry JSON") from err
    if (not isinstance(document, dict) or type(document.get("schema")) is not int
            or document["schema"] != 1 or not isinstance(document.get("values"), dict)):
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

    @classmethod
    def from_config(
        cls, storage: Path, host: str, port: int, username: str,
        private_key: str, known_hosts: str,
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
        return cls(host, port, username, identity, pins)

    def _argv(self, command: str) -> tuple[str, ...]:
        if command not in ("status", "telemetry", *MODES):
            raise ValueError("Unsupported controller command")
        return (
            SSH_EXECUTABLE, "-F", "/dev/null", "-n", "-T",
            "-p", str(self.port), "-l", self.username, "-i", str(self.private_key),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "PreferredAuthentications=publickey", "-o", "StrictHostKeyChecking=yes",
            "-o", f'UserKnownHostsFile="{self.known_hosts}"', "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no", "-o", "ClearAllForwardings=yes",
            "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1", "--", self.host, command,
        )

    async def _run(self, command: str) -> bytes:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._argv(command), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            raise ClientError("Unable to start OpenSSH") from err

        try:
            async with asyncio.timeout(MODE_TIMEOUT if command in MODES else READ_TIMEOUT):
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
