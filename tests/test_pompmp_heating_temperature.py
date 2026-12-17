"""Regression tests for the pinned SSH setpoint and HA number."""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

try:
    from homeassistant.exceptions import ServiceValidationError
except ModuleNotFoundError as err:
    if err.name != "homeassistant":
        raise
    raise unittest.SkipTest("Run these tests with Home Assistant installed") from err

from custom_components.pompmp_local import client, number


def response(value=26, minimum=20, maximum=30):
    return json.dumps({"schema": 1, "temperature": value, "minimum": minimum, "maximum": maximum}).encode()


class HeatingTemperatureTests(unittest.IsolatedAsyncioTestCase):
    async def test_writes_once_over_stdin_and_requires_matching_readback(self):
        endpoint = client.Client("controller.example", 22, "pompmp-ha", Path("key"), Path("known_hosts"))
        with patch.object(client.Client, "_run", new_callable=AsyncMock) as run:
            run.return_value = response()
            self.assertEqual(await endpoint.async_heating_temperature(), client.HeatingTemperature(26, 20, 30))
            run.assert_awaited_once_with("heating-temperature")
            run.reset_mock()
            with self.assertRaises(client.ResponseError):
                await endpoint.async_set_heating_temperature(27)
            run.assert_awaited_once_with("set-heating-temperature", input=b'{"temperature": 27}')
        self.assertIn("-n", endpoint._argv("heating-temperature"))
        self.assertNotIn("-n", endpoint._argv("set-heating-temperature", has_input=True))
        with self.assertRaises(ValueError):
            endpoint._argv("set-heating-temperature")

    def test_denies_malformed_or_out_of_range_bridge_state(self):
        for result in (response(True), response(26.0), response(19), response(26, maximum=25)):
            with self.subTest(result=result), self.assertRaises(client.ResponseError):
                client.parse_heating_temperature(result)

    async def test_ha_number_uses_reported_bounds_and_availability(self):
        coordinator = SimpleNamespace(
            data_or_none=client.HeatingTemperature(26, 20, 28),
            last_update_success=True, async_set_temperature=AsyncMock(),
        )
        entry = SimpleNamespace(entry_id="entry", runtime_data=SimpleNamespace(heating=coordinator))
        entity = number.PompMPHeatingNumber(entry)
        self.assertEqual(entity.native_value, 26)
        self.assertEqual(entity.native_max_value, 28)
        for value in (26.5, 29, float("nan"), True):
            with self.subTest(value=value), self.assertRaises(ServiceValidationError):
                await entity.async_set_native_value(value)
        coordinator.async_set_temperature.assert_not_awaited()
        await entity.async_set_native_value(27.0)
        coordinator.async_set_temperature.assert_awaited_once_with(27)
        coordinator.last_update_success = False
        self.assertFalse(entity.available)
        with self.assertRaises(ServiceValidationError):
            await entity.async_set_native_value(27.0)
