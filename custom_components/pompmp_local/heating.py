"""Poll and update the optional fixed heating-water setpoint."""

import asyncio
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import Client, ClientError, HeatingTemperature

_LOGGER = logging.getLogger(__name__)


class HeatingCoordinator(DataUpdateCoordinator[HeatingTemperature]):
    """Keep the verified setting independent of operating telemetry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: Client) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name="Pomp MP heating setpoint",
            update_interval=timedelta(seconds=30), always_update=False,
        )
        self.client = client
        self._lock = asyncio.Lock()

    async def _async_update_data(self) -> HeatingTemperature:
        try:
            async with self._lock:
                return await self.client.async_heating_temperature()
        except ClientError as err:
            raise UpdateFailed("Fixed heating-water setting is unavailable") from err

    async def async_set_temperature(self, temperature: int) -> None:
        """Send the request once and publish the Pi's confirmed readback."""
        try:
            async with self._lock:
                result = await self.client.async_set_heating_temperature(temperature)
                self.async_set_updated_data(result)
        except ClientError:
            await self.async_request_refresh()
            raise
