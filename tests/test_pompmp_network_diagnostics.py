"""Regression tests for optional Wi-Fi diagnostics on the original controller."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

try:
    from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
    from homeassistant.const import EntityCategory
    from homeassistant.helpers.update_coordinator import UpdateFailed
except ModuleNotFoundError as err:
    if err.name != "homeassistant":
        raise
    raise unittest.SkipTest("Run these tests with Home Assistant installed") from err

from custom_components import pompmp_local
from custom_components.pompmp_local import client, sensor
from custom_components.pompmp_local.binary_sensor import WiFiAvailableSensor
from custom_components.pompmp_local.network import NetworkCoordinator


class NetworkDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def test_unavailable_network_verb_is_an_independent_poll_failure(self):
        coordinator = object.__new__(NetworkCoordinator)
        coordinator.client = SimpleNamespace(
            async_network=AsyncMock(side_effect=client.ClientError("test response must not be logged")),
        )
        with self.assertRaisesRegex(UpdateFailed, "^Controller network diagnostics are unavailable$"):
            await coordinator._async_update_data()
        coordinator.client.async_network.assert_awaited_once_with()

    async def test_network_poll_does_not_block_preexisting_platforms(self):
        endpoint = Mock()
        mode = SimpleNamespace(async_refresh=AsyncMock())
        telemetry = SimpleNamespace(async_refresh=AsyncMock())
        heating = SimpleNamespace(async_refresh=AsyncMock())
        network_started = asyncio.Event()

        async def poll():
            network_started.set()
            await asyncio.Event().wait()

        network = SimpleNamespace(async_refresh=AsyncMock(side_effect=poll))
        hass = SimpleNamespace(
            async_add_executor_job=AsyncMock(return_value=endpoint),
            config=SimpleNamespace(path=lambda: "test-config"),
            config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
        )

        started = []

        def create_background_task(_hass, coroutine, _name):
            task = asyncio.create_task(coroutine)
            started.append(task)
            return task

        entry = SimpleNamespace(
            data={
                "host": "controller.example",
                "port": 22,
                "username": "pompmp-ha",
                "private_key": "id_ed25519",
                "known_hosts": "known_hosts",
            },
            async_create_background_task=Mock(side_effect=create_background_task),
        )
        with (
            patch.object(pompmp_local, "ModeCoordinator", return_value=mode),
            patch.object(pompmp_local, "TelemetryCoordinator", return_value=telemetry),
            patch.object(pompmp_local, "NetworkCoordinator", return_value=network),
            patch.object(pompmp_local, "HeatingCoordinator", return_value=heating),
        ):
            try:
                self.assertTrue(await asyncio.wait_for(pompmp_local.async_setup_entry(hass, entry), 1))
                await asyncio.wait_for(network_started.wait(), 1)
            finally:
                for task in started:
                    task.cancel()
                await asyncio.gather(*started, return_exceptions=True)

        mode.async_refresh.assert_awaited_once_with()
        telemetry.async_refresh.assert_awaited_once_with()
        heating.async_refresh.assert_awaited_once_with()
        hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(entry, pompmp_local.PLATFORMS)
        hass.async_add_executor_job.assert_awaited_once_with(
            client.Client.from_config, Path("test-config"), "controller.example", 22,
            "pompmp-ha", "id_ed25519", "known_hosts", None,
        )

    async def test_diagnostics_publish_current_data_and_keep_missing_fields_unknown(self):
        coordinator = SimpleNamespace(
            data_or_none=client.NetworkStatus(
                interface="wlan0", ssid=None, ip=None, mac="02:00:00:00:00:01",
                signal_dbm=-57, wifi_available=False,
            ),
            last_update_success=True,
        )
        entry = SimpleNamespace(entry_id="entry", runtime_data=SimpleNamespace(network=coordinator))
        readings = {
            description.key: sensor.PompMPNetworkSensor(entry, field, description)
            for field, description in sensor.NETWORK_SENSORS
        }
        wifi = WiFiAvailableSensor(entry)

        self.assertEqual(readings["wifi_interface"].native_value, "wlan0")
        self.assertIsNone(readings["wifi_ssid"].native_value)
        self.assertIsNone(readings["wifi_ip"].native_value)
        signal = readings["wifi_signal"]
        self.assertEqual(signal.native_value, -57)
        self.assertEqual(signal.entity_id, "sensor.pomp_mp_local_wifi_signal")
        self.assertEqual(signal.native_unit_of_measurement, "dBm")
        self.assertEqual(signal.device_class, SensorDeviceClass.SIGNAL_STRENGTH)
        self.assertEqual(signal.state_class, SensorStateClass.MEASUREMENT)
        self.assertEqual(signal.entity_category, EntityCategory.DIAGNOSTIC)
        self.assertEqual(signal.device_info, wifi.device_info)
        self.assertTrue(wifi.available)
        self.assertIs(wifi.is_on, False)

        coordinator.last_update_success = False
        self.assertFalse(signal.available)
        self.assertIsNone(signal.native_value)
        self.assertFalse(wifi.available)
        self.assertIsNone(wifi.is_on)

        coordinator.last_update_success = True
        coordinator.data_or_none = None
        self.assertFalse(signal.available)
        self.assertFalse(wifi.available)
