import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tools import dewarmte_ha_temperature_cli as cli
from tools.dewarmte_mode import ModeError, read_heating_temperature, set_heating_temperature


START = "startpoint_supplytemperature"
END = "endpoint_supplytemperature"
REPORT = {"schema": 1, "temperature": 23, "minimum": 20, "maximum": 30}


class HeatingTemperatureTests(unittest.TestCase):
    def setUp(self):
        private_home = tempfile.TemporaryDirectory()
        self.addCleanup(private_home.cleanup)
        self.home = Path(private_home.name)
        app = self.home / "Monobloc"
        app.mkdir()
        self.runtime = app / "runtime_settings.py"
        self.overrides = app / "system_settings.py"
        self.flag = self.home / "reload_settings.txt"
        self.settings = {
            "season_selection": "winter", "force_everything_off": False, "cooling_activated": False,
            "force_heat_demand": False, "force_cool_demand": False, "cooling_schedule_used": False,
            START: 23, END: 23, "startpoint_outdoortemperature": 15, "endpoint_outdoortemperature": -10,
            "use_smart_correction": False, "pompT_correction": 0, "maximum_setpoint_supply_system": 45,
        }
        self.saved = (b"# preserve comment and formatting\r\n"
                      b"startpoint_supplytemperature  =  23  # warm\r\n"
                      b"endpoint_supplytemperature = 23  # cold\r\n"
                      b"unrelated = {'value': 23}\r\n")
        self.overrides.write_bytes(self.saved)
        self.flag.write_bytes(b"False\n")
        self.write_runtime()

    def write_runtime(self, **changes):
        settings = {**self.settings, **changes}
        self.runtime.write_text("".join(f"{name} = {value!r}\n" for name, value in settings.items()),
                                encoding="utf-8")

    def simulate_reload(self, *, corrections=False):
        deadline = time.monotonic() + 3
        while self.flag.read_bytes().strip() != b"True":
            if time.monotonic() >= deadline:
                self.fail("the request did not raise the reload flag")
            time.sleep(0.01)
        tree = ast.parse(self.overrides.read_bytes())
        endpoints = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
                     if isinstance(node, ast.Assign) and node.targets[0].id in (START, END)}
        self.write_runtime(**endpoints, use_smart_correction=corrections)
        self.flag.write_bytes(b"False\n")

    def set_and_reload(self, target, *, corrections=False):
        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(self.simulate_reload, corrections=corrections)
            try:
                return set_heating_temperature(self.home, target, wait_seconds=2)
            finally:
                worker.result()

    def test_reads_negative_outdoor_endpoint_and_current_target_no_op(self):
        before = {path: (path.read_bytes(), path.stat())
                  for path in (self.overrides, self.runtime, self.flag)}
        self.assertEqual(read_heating_temperature(self.home), REPORT)
        self.assertEqual(set_heating_temperature(self.home, 23, wait_seconds=0), REPORT)
        for path, (contents, metadata) in before.items():
            self.assertEqual(path.read_bytes(), contents)
            self.assertTrue(os.path.samestat(path.stat(), metadata))
            self.assertEqual(path.stat().st_mtime_ns, metadata.st_mtime_ns)

    def test_updates_only_both_supply_curve_literals_and_verifies_readback(self):
        if os.name == "posix":
            self.overrides.chmod(0o640)
            self.flag.chmod(0o660)
        self.assertEqual(self.set_and_reload(27), {**REPORT, "temperature": 27})
        expected = self.saved.replace(b" 23  # warm", b" 27  # warm").replace(b" 23  # cold", b" 27  # cold")
        self.assertEqual(self.overrides.read_bytes(), expected)
        self.assertEqual(self.flag.read_bytes(), b"False\n")
        if os.name == "posix":
            self.assertEqual(self.overrides.stat().st_mode & 0o777, 0o640)
            self.assertEqual(self.flag.stat().st_mode & 0o777, 0o660)

    def test_effective_maximum_lowers_allowed_integer_limit(self):
        self.write_runtime(maximum_setpoint_supply_system=25.9)
        self.assertEqual(read_heating_temperature(self.home), {**REPORT, "maximum": 25})
        with self.assertRaisesRegex(ModeError, "configured supply limit"):
            set_heating_temperature(self.home, 26, wait_seconds=0)
        self.assertEqual(self.overrides.read_bytes(), self.saved)
        self.assertEqual(self.flag.read_bytes(), b"False\n")

    def test_rejects_other_modes_corrections_nonflat_and_conflicting_curves(self):
        unsupported = (
            {"season_selection": "summer", "cooling_activated": True},
            {"force_everything_off": True},
            {"cooling_schedule_used": True},
            {"use_smart_correction": True},
            {"pompT_correction": 2},
            {END: 29},
            {"startpoint_outdoortemperature": -10},
        )
        for changes in unsupported:
            with self.subTest(changes=changes):
                self.write_runtime(**changes)
                with self.assertRaises(ModeError):
                    read_heating_temperature(self.home)
                with self.assertRaises(ModeError):
                    set_heating_temperature(self.home, 24, wait_seconds=0)
                self.assertEqual(self.overrides.read_bytes(), self.saved)
                self.assertEqual(self.flag.read_bytes(), b"False\n")

    def test_rejects_unapplied_vendor_override_or_existing_reload(self):
        competing = self.saved + b"use_smart_correction = True\r\n"
        self.overrides.write_bytes(competing)
        with self.assertRaisesRegex(ModeError, "unapplied.*use_smart_correction"):
            set_heating_temperature(self.home, 25, wait_seconds=0)
        self.flag.write_bytes(b"True\n")
        with self.assertRaisesRegex(ModeError, "reload pending"):
            set_heating_temperature(self.home, 25, wait_seconds=0)
        self.assertEqual(self.overrides.read_bytes(), competing)
        self.assertEqual(self.flag.read_bytes(), b"True\n")

    def test_rejects_correction_change_during_reload_readback(self):
        with self.assertRaisesRegex(ModeError, "without confirming the heating target"):
            self.set_and_reload(27, corrections=True)
        self.assertEqual(self.flag.read_bytes(), b"False\n")

    def test_failed_reload_flag_write_restores_exact_override_bytes(self):
        replace = Path.replace

        def fail_flag(staged, destination):
            if destination == self.flag:
                raise PermissionError(13, "simulated marker write failure")
            return replace(staged, destination)

        with patch.object(Path, "replace", fail_flag):
            with self.assertRaisesRegex(ModeError, "simulated marker write failure"):
                set_heating_temperature(self.home, 26, wait_seconds=0)
        self.assertEqual(self.overrides.read_bytes(), self.saved)
        self.assertEqual(self.flag.read_bytes(), b"False\n")


class HeatingTemperatureCLITests(unittest.TestCase):
    def test_fixed_cli_arguments_and_integer_only_stdin(self):
        for malformed in (b"", b"n" * 129, b"[]", b'{"temperature":23.0}', b'{"temperature":true}',
                          b'{"temperature":19}', b'{"temperature":31}', b'{"temperature":23,"temperature":24}',
                          b'{"temperature":23,"extra":null}', b'{"temperature":"23"}'):
            with self.subTest(malformed=malformed), patch.object(cli.subprocess, "run") as systemctl:
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(["set-heating-temperature"], io.BytesIO(malformed)), 2)
                systemctl.assert_not_called()
        self.assertEqual(cli.parse_temperature(io.BytesIO(b'{"temperature":23}\n')), 23)

    def test_returns_exact_structured_status_and_setting_results(self):
        for action in ("heating-temperature", "set-heating-temperature"):
            with self.subTest(action=action), patch.object(cli.subprocess, "run") as systemctl:
                systemctl.return_value.returncode = 0
                with patch.object(cli, "read_heating_temperature", return_value=REPORT) as read:
                    with patch.object(cli, "set_heating_temperature", return_value=REPORT) as set_target:
                        output = io.StringIO()
                        with redirect_stdout(output):
                            self.assertEqual(cli.main([action], io.BytesIO(b'{"temperature":23}')), 0)
                        self.assertEqual(json.loads(output.getvalue()), REPORT)
                        if action == "heating-temperature":
                            read.assert_called_once_with(cli.HOME)
                            set_target.assert_not_called()
                        else:
                            set_target.assert_called_once_with(cli.HOME, 23)
                            read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
