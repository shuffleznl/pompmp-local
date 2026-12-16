import io
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import pompmp_network as network


ORIGINAL = b"country=NL\nupdate_config=1\nnetwork={\n\tssid=\"Old\"\n}\n"
PASSPHRASE = "a local passphrase"
NEW_ADDRESS = "192.168.11.20"


class FakeWpa:
    def __init__(self):
        self.operations = []
        self.fail = None
        self.status = b"wpa_state=COMPLETED\nid=0\nssid=Old\nip_address=192.168.10.20\n"
        self.alternate_status = None

    def command(self, message):
        self.operations.append(message)
        if message == "STATUS":
            initial = self.status
            if self.alternate_status is not None:
                self.status, self.alternate_status = self.alternate_status, None
            return initial
        if message == "LIST_NETWORKS":
            return b"network id / ssid / bssid / flags\n0\tOld\tany\t[CURRENT]\n"
        if message == "GET_NETWORK 0 priority":
            return b"2\n"
        if message == "ADD_NETWORK":
            return b"7\n"
        if message == "SIGNAL_POLL":
            return b"RSSI=-56\n"
        raise AssertionError(f"Unexpected control command {message}")

    def ok(self, message):
        self.operations.append(message)
        if self.fail is not None and message.startswith(self.fail):
            raise network.BackendError("Simulated controller rejection.")

    @contextmanager
    def connection(self):
        yield self


class NetworkBackendTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        folder = Path(self.directory.name)
        self.config = folder / "wpa_supplicant.conf"
        self.config.write_bytes(ORIGINAL)
        self.wpa = FakeWpa()
        self.calls = []
        self.failure = None
        self.ticks = 10
        self.ips = {"192.168.10.20"}
        self.backend = network.NetworkBackend(
            runtime=folder, configuration=self.config, wpa=self.wpa.connection, commands=self.run_command,
            addresses=lambda: self.ips, clock=lambda: self.ticks,
        )

    def run_command(self, *args, **options):
        self.calls.append(args)
        rejected = self.failure is not None and any(self.failure in arg for arg in args)
        return SimpleNamespace(returncode=1 if rejected else 0)

    def stage(self):
        return self.backend.stage(*network.credentials(
            {"ssid": "Candidate", "password": PASSPHRASE, "hidden": False},
        ))["token"]

    def apply(self):
        self.backend.apply(self.backend.load()["generation"])

    def connect(self, *, candidate=7, address=NEW_ADDRESS):
        self.wpa.status = (
            f"wpa_state=COMPLETED\nid={candidate}\nssid=Candidate\n"
            f"bssid=11:22:33:44:55:66\naddress=de:ad:be:ef:12:34\nip_address={address}\n"
        ).encode("ascii")
        self.ips = {address}

    def assert_watchdog_resumed(self):
        self.assertIn((network.SYSTEMCTL, "start", "--no-block", network.WATCHDOG), self.calls)

    def test_stage_arms_rollback_before_apply_without_touching_connection(self):
        token = self.stage()
        self.assertRegex(token, r"^[a-f0-9]{32}$")
        self.assertEqual(self.wpa.operations, ["STATUS"])
        self.assertEqual(self.config.read_bytes(), ORIGINAL)
        self.assertIn("--on-active=120s", self.calls[0])
        self.assertIn("--on-active=6s", self.calls[1])
        self.assertNotIn(PASSPHRASE, repr(self.calls))
        self.assertNotIn(PASSPHRASE, self.backend.state_file.read_text())
        self.assertEqual(self.backend.confirm(token)["status"], "pending")

    def test_apply_timer_failure_clears_trial_without_changing_wifi(self):
        self.failure = "--unit=pompmp-wifi-apply"
        with self.assertRaises(network.BackendError):
            self.stage()
        self.assertEqual(self.wpa.operations, ["STATUS"])
        self.assertEqual(self.config.read_bytes(), ORIGINAL)
        self.assertEqual(self.backend.load()["status"], "rolled_back")
        self.assertNotIn("psk", self.backend.load())

    def test_confirmation_requires_candidate_identity_usable_ip_and_stability(self):
        token = self.stage()
        self.apply()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)
        self.assertIn((network.SYSTEMCTL, "stop", network.WATCHDOG), self.calls)
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        self.connect(candidate=0)
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        self.connect(address="169.254.1.2")
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        self.connect()
        self.ips = set()
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        self.connect()
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        self.ticks += 1
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        self.ticks += 1
        self.assertEqual(self.backend.confirm(token), {"schema": 1, "status": "confirmed"})
        persisted = self.config.read_bytes()
        self.assertTrue(persisted.startswith(ORIGINAL))
        self.assertIn(b"ssid=43616e646964617465", persisted)
        self.assertIn(b"priority=3", persisted)
        self.assertRegex(persisted, rb"psk=[a-f0-9]{64}\n")
        self.assertNotIn(PASSPHRASE.encode(), persisted)
        self.assertNotIn("psk", self.backend.load())
        self.assert_watchdog_resumed()
        self.backend.timed_rollback(self.backend.load()["generation"])
        self.assertEqual(self.backend.cancel(token)["status"], "confirmed")
        self.assertNotIn("RECONFIGURE", self.wpa.operations)

    def test_expired_trial_restores_original_and_resumes_watchdog(self):
        token = self.stage()
        self.apply()
        generation = self.backend.load()["generation"]
        self.ticks += network.ROLLBACK_SECONDS
        self.backend.timed_rollback(generation)
        self.assertIn("RECONFIGURE", self.wpa.operations)
        self.assertEqual(self.config.read_bytes(), ORIGINAL)
        self.assert_watchdog_resumed()
        self.assertEqual(self.backend.confirm(token)["status"], "rolled_back")

    def test_cancelling_before_apply_does_not_bounce_live_wifi(self):
        token = self.stage()
        other = "0" * 32 if token != "0" * 32 else "1" * 32
        with self.assertRaises(network.RequestError):
            self.backend.cancel(other)
        self.assertEqual(self.backend.cancel(token)["status"], "rolled_back")
        self.apply()
        self.assertEqual(self.wpa.operations, ["STATUS"])
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_scan_does_not_interrupt_a_pending_trial(self):
        self.stage()
        with self.assertRaisesRegex(network.BackendError, "during a trial"):
            self.backend.scan()
        self.assertEqual(self.wpa.operations, ["STATUS"])

    def test_confirm_reports_pending_when_apply_holds_the_lock(self):
        token = self.stage()
        stream = io.BytesIO(f'{{"token":"{token}"}}'.encode("ascii"))
        output = io.StringIO()
        with (
            patch.object(network.os, "geteuid", return_value=0, create=True),
            patch.object(network, "check_runtime"),
            patch.object(network, "NetworkBackend", return_value=self.backend),
            patch.object(network, "trial_lock", side_effect=network.TrialBusy),
            redirect_stdout(output),
        ):
            self.assertEqual(network.main(["wifi-confirm"], stream), 0)
        self.assertEqual(output.getvalue(), '{"schema":1,"status":"pending"}\n')

    def test_rollback_retries_after_control_socket_error_and_resumes_watchdog(self):
        token = self.stage()
        self.apply()
        generation = self.backend.load()["generation"]
        self.wpa.fail = "RECONFIGURE"
        with self.assertRaises(network.BackendError):
            self.backend.timed_rollback(generation)
        self.assert_watchdog_resumed()
        self.assertEqual(self.backend.load()["status"], "pending")
        self.wpa.fail = None
        self.backend.timed_rollback(generation)
        self.assertEqual(self.backend.cancel(token)["status"], "rolled_back")

    def test_third_party_config_change_prevents_commit(self):
        token = self.stage()
        self.apply()
        self.connect()
        self.assertEqual(self.backend.confirm(token)["status"], "pending")
        changed = ORIGINAL + b"# Simulated independent save\n"
        self.config.write_bytes(changed)
        self.ticks += 3
        self.assertEqual(self.backend.confirm(token)["status"], "rolled_back")
        self.assertEqual(self.config.read_bytes(), changed)
        self.assertIn("RECONFIGURE", self.wpa.operations)
        self.assert_watchdog_resumed()

    def test_reconciles_interruption_after_atomic_commit_without_rollback(self):
        token = self.stage()
        self.apply()
        self.connect()
        self.backend.confirm(token)
        self.ticks += 3
        atomically_write = network.atomic_write

        def interrupted(path, raw):
            atomically_write(path, raw)
            if path == self.config:
                raise OSError("Simulated interrupted commit.")

        with patch.object(network, "atomic_write", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.backend.confirm(token)
        self.backend.timed_rollback(self.backend.load()["generation"])
        self.assertEqual(self.backend.confirm(token)["status"], "confirmed")
        self.assertNotIn("RECONFIGURE", self.wpa.operations)
        self.assert_watchdog_resumed()

    def test_network_status_reports_dissociation_during_read(self):
        self.connect()
        connected = self.backend.network()
        self.assertEqual(connected["ip"], NEW_ADDRESS)
        self.assertEqual(connected["signal_dbm"], -56)
        self.wpa.alternate_status = b"wpa_state=DISCONNECTED\n"
        actual = self.backend.network()
        self.assertEqual(actual["interface"], "wlan0")
        self.assertTrue(actual["wifi_available"])
        for field in ("ssid", "signal_dbm", "ip"):
            self.assertIsNone(actual[field])


class NetworkRequestTests(unittest.TestCase):
    def test_credential_validation_and_psk_vector(self):
        result = network.credentials({"ssid": "IEEE", "password": "password", "hidden": True})
        self.assertEqual(result, (
            "49454545", "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e", True,
        ))
        self.assertEqual(network.credentials({"ssid": " Café ", "password": "", "hidden": False}), (
            "20436166c3a920", None, False,
        ))
        self.assertEqual(network.credentials({"ssid": "Example", "password": "A" * 64, "hidden": False})[1],
                         "a" * 64)
        invalid = (
            {"ssid": "☀" * 11, "password": PASSPHRASE, "hidden": False},
            {"ssid": "Example", "password": "short", "hidden": False},
            {"ssid": "Example", "password": PASSPHRASE, "hidden": 1},
            {"ssid": "Other\nnet", "password": PASSPHRASE, "hidden": False},
            {"ssid": "Other", "password": "C" * 65, "hidden": False},
        )
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(network.RequestError):
                network.credentials(payload)

    def test_rejects_duplicate_oversize_and_invalid_json(self):
        for payload in (b'{"token": "old", "token": "new"}', b"a" * 1025, b"\x80", b"{"):
            with self.subTest(payload=payload[:20]), self.assertRaises(network.RequestError):
                network.read_payload(io.BytesIO(payload))

    def test_scan_strongest_per_escaped_ssid_and_security_mapping(self):
        result = network.scan_networks(
            b"bssid / frequency / signal level / flags / ssid\n"
            b"a\t2412\t-84\t[WPA2-PSK-CCMP][ESS]\tCaf\\xc3\\xa9\n"
            b"b\t2417\t-49\t[WPA2-PSK+SAE-CCMP][ESS]\tCaf\\xc3\\xa9\n"
            b"c\t2422\t-63\t[ESS]\tOpen\n"
            b"d\t2427\t-45\t[WPA2-EAP-CCMP][ESS]\tOffice\n"
            b"e\t2432\t-30\t[ESS]\t\n"
        )
        self.assertEqual(result, [
            {"ssid": "Office", "signal_dbm": -45, "security": "enterprise"},
            {"ssid": "Café", "signal_dbm": -49, "security": "wpa2-wpa3-personal"},
            {"ssid": "Open", "signal_dbm": -63, "security": "open"},
        ])
        with self.assertRaisesRegex(network.BackendError, "current Wi-Fi scan"):
            network.scan_networks(b"FAIL\n")


if __name__ == "__main__":
    unittest.main()
