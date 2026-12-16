"""Read and set the original controller's Heat, Cool and Off settings."""

import ast
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from io import BytesIO
import math
import os
from pathlib import Path
import stat
import tempfile
from threading import Lock
import time
from tokenize import detect_encoding

try:
    import fcntl
except ImportError:  # Windows supports local fixture tests.
    fcntl = None


class ModeError(RuntimeError):
    """The controller mode cannot be read or changed safely."""


_SEASON = "season_selection"
_OFF = "force_everything_off"
_COOLING = "cooling_activated"
_CONFLICTS = ("force_heat_demand", "force_cool_demand", "cooling_schedule_used")
_FIELDS = {_SEASON, _OFF, _COOLING, *_CONFLICTS}
_SEASONS = {"Heat": "winter", "Cool": "summer"}
_POLL_SECONDS = 0.1
_WINDOWS_LOCK = Lock()


@dataclass(frozen=True)
class _File:
    path: Path
    contents: bytes
    metadata: os.stat_result

    def unchanged(self):
        return _matches(self, _read(self.path))


def _matches(expected, actual):
    return (os.path.samestat(expected.metadata, actual.metadata)
            and expected.metadata.st_mtime_ns == actual.metadata.st_mtime_ns
            and expected.contents == actual.contents)


def _read(path):
    try:
        flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ModeError(f"{path.name} must be a regular file")
        with os.fdopen(os.open(path, flags), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise ModeError(f"{path.name} must be a regular file")
            return _File(path, stream.read(), metadata)
    except OSError as error:
        raise ModeError(f"Cannot read {path.name}: {error.strerror or error.__class__.__name__}") from error


def _settings(file):
    try:
        statements = ast.parse(file.contents).body
    except (SyntaxError, UnicodeError) as error:
        raise ModeError(f"Cannot parse {file.path.name}") from error

    values, locations = {}, {}
    for statement in statements:
        if (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)):
            name = statement.targets[0].id
            if name in _FIELDS:
                literal = statement.value
                expected_type = str if name == _SEASON else bool
                if (name in values or not isinstance(literal, ast.Constant)
                        or type(literal.value) is not expected_type):
                    raise ModeError(f"Unrecognized {name} assignment in {file.path.name}")
                values[name] = literal.value
                locations[name] = literal
                continue
        if any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in _FIELDS
               for node in ast.walk(statement)):
            raise ModeError(f"Unsupported mode assignment in {file.path.name}")
    return values, locations


def _validate_effective(values):
    if not _FIELDS <= values.keys():
        raise ModeError("Controller mode settings are missing from runtime_settings.py")
    if values[_SEASON] not in _SEASONS.values():
        raise ModeError("The controller is using an unsupported season selection")
    if competing := next((name for name in _CONFLICTS if values[name]), None):
        raise ModeError(f"The controller has an active competing setting: {competing}")


def _reload_pending(flag, *, allow_empty=False):
    value = flag.contents.strip()
    if value == b"True" or (allow_empty and not value):
        return True
    if value == b"False":
        return False
    raise ModeError("Unrecognized controller settings reload flag")


def _runtime(home):
    marker = _read(home / "reload_settings.txt")
    if _reload_pending(marker):
        raise ModeError("The controller already has a settings reload pending")
    file = _read(home / "Monobloc" / "runtime_settings.py")
    values, _ = _settings(file)
    _validate_effective(values)
    if not marker.unchanged():
        raise ModeError("The controller settings reload changed during readback")
    return marker, file, values


def read_mode(home: Path) -> str:
    """Return the effective mode once the original controller has loaded its settings."""
    _, _, values = _runtime(home)
    if values[_OFF]:
        return "Off"
    if values[_SEASON] == _SEASONS["Heat"]:
        return "Heat"
    if values[_COOLING]:
        return "Cool"
    raise ModeError("The controller selects summer but permanent cooling is inactive")


@contextmanager
def _mode_lock(home):
    if fcntl is None:
        if not _WINDOWS_LOCK.acquire(blocking=False):
            raise ModeError("Another mode change is in progress")
        try:
            yield
        finally:
            _WINDOWS_LOCK.release()
        return

    with _directory(home) as descriptor:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ModeError("Another mode change is in progress") from error
        yield


@contextmanager
def _directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _updated_contents(file, locations, changes):
    encoding, _ = detect_encoding(BytesIO(file.contents).readline)
    bom = b"\xef\xbb\xbf" if file.contents.startswith(b"\xef\xbb\xbf") else b""
    if bom:
        encoding = "utf-8"
    lines = file.contents[len(bom):].splitlines(keepends=True)
    appended = []
    for name in sorted(changes, key=lambda key: locations[key].col_offset if key in locations else -1,
                       reverse=True):
        value = repr(changes[name]).encode("ascii")
        if name not in locations:
            appended.append(name.encode("ascii") + b" = " + value)
            continue
        location = locations[name]
        if location.lineno != location.end_lineno:
            raise ModeError(f"Cannot change multiline {name} in {file.path.name}")
        index = location.lineno - 1
        line = lines[index]
        start, end = location.col_offset, location.end_col_offset
        if encoding != "utf-8":
            utf8 = line.decode(encoding).encode("utf-8")
            start = len(utf8[:start].decode("utf-8").encode(encoding))
            end = len(utf8[:end].decode("utf-8").encode(encoding))
        lines[index] = line[:start] + value + line[end:]

    contents = b"".join(lines)
    if appended:
        newline = b"\r\n" if b"\r\n" in contents else b"\n"
        if contents and not contents.endswith((b"\n", b"\r")):
            contents += newline
        contents += newline.join(appended) + newline
    return bom + contents


@contextmanager
def _stage(file, contents):
    descriptor, name = tempfile.mkstemp(prefix=f".{file.path.name}.", dir=file.path.parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(contents)
            if hasattr(os, "fchown"):
                metadata = os.fstat(stream.fileno())
                owner = (file.metadata.st_uid, file.metadata.st_gid)
                if (metadata.st_uid, metadata.st_gid) != owner:
                    os.fchown(stream.fileno(), *owner)
            os.chmod(staged, stat.S_IMODE(file.metadata.st_mode))
            stream.flush()
            os.fsync(stream.fileno())
        yield staged
    finally:
        staged.unlink(missing_ok=True)


def _replace(staged, destination):
    staged.replace(destination)
    _sync_parent(destination)


def _sync_parent(destination):
    if os.name != "nt":
        with _directory(destination.parent) as descriptor:
            os.fsync(descriptor)


def _ensure_new_import_timestamp(staged, old):
    # CPython caches equal-sized source files at whole-second mtime resolution.
    current = staged.stat()
    old_second = old.metadata.st_mtime_ns // 1_000_000_000
    if current.st_size == old.metadata.st_size and current.st_mtime_ns // 1_000_000_000 == old_second:
        time.sleep(max(0.0, old_second + 1 - time.time()) + 0.01)
        os.utime(staged, None)


def _wait_for_readback(home, mode, expected, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while True:
        flag = _read(home / "reload_settings.txt")
        if not _reload_pending(flag, allow_empty=True):
            _, _, actual = _runtime(home)
            if all(actual[key] == value for key, value in expected.items()):
                return mode
            raise ModeError(f"The controller reloaded without confirming {mode}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModeError(f"Timed out waiting for the controller to confirm {mode}; reload is pending")
        time.sleep(min(_POLL_SECONDS, remaining))


def set_mode(home: Path, mode: str, *, wait_seconds=45.0) -> str:
    """Request a mode via the original settings reload and confirm its effective state."""
    if mode not in (*_SEASONS, "Off"):
        raise ModeError("Use Heat, Cool or Off")
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise ValueError("wait_seconds must be finite and nonnegative")
    try:
        with _mode_lock(home):
            marker, runtime, effective = _runtime(home)
            overrides = _read(home / "Monobloc" / "system_settings.py")
            saved, locations = _settings(overrides)
            desired = {_OFF: mode == "Off"}
            if mode != "Off":
                desired[_SEASON] = _SEASONS[mode]

            for name in _FIELDS.difference(desired):
                if name in saved and saved[name] != effective[name]:
                    raise ModeError(f"An unapplied change to {name} conflicts with this mode request")
            if mode == "Cool" and not effective[_COOLING]:
                raise ModeError("Cool requires permanent cooling activation in the original controller")

            changes = {key: value for key, value in desired.items()
                       if saved.get(key, effective[key]) != value}
            if not changes and all(effective[key] == value for key, value in desired.items()):
                return mode

            contents = _updated_contents(overrides, locations, changes)
            with ExitStack() as staged:
                new_marker = staged.enter_context(_stage(marker, marker.contents.replace(b"False", b"True")))
                new_settings = None
                rollback = None
                if changes:
                    new_settings = staged.enter_context(_stage(overrides, contents))
                    rollback = staged.enter_context(_stage(overrides, overrides.contents))
                    _ensure_new_import_timestamp(new_settings, overrides)
                if not all(file.unchanged() for file in (marker, runtime, overrides)):
                    raise ModeError("Controller settings changed concurrently; retry the mode request")
                if new_settings is not None:
                    written = _read(new_settings)
                    new_settings.replace(overrides.path)
                try:
                    if new_settings is not None:
                        _sync_parent(overrides.path)
                    # The vendor may already have raised a reload flag for its own update.
                    if marker.unchanged():
                        new_marker.replace(marker.path)
                except (ModeError, OSError):
                    if (rollback is not None and marker.unchanged()
                            and _matches(written, _read(overrides.path))):
                        _replace(rollback, overrides.path)
                    raise
                _sync_parent(marker.path)
            expected = {_SEASON: effective[_SEASON], **desired}
            if mode == "Cool":
                expected[_COOLING] = True
            return _wait_for_readback(home, mode, expected, wait_seconds)
    except OSError as error:
        raise ModeError(f"Could not update controller settings: {error.strerror or error.__class__.__name__}") from error
