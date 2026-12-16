"""Poll optional Wi-Fi diagnostics independently of heat-pump operation."""

from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import Client, ClientError, NetworkStatus

_LOGGER = logging.getLogger(__name__)


class NetworkCoordinator(DataUpdateCoordinator[NetworkStatus]):
    """Fetch the controller's current Wi-Fi interface status."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: Client) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name="Pomp MP network diagnostics",
            update_interval=timedelta(minutes=1), always_update=False,
        )
        self.client = client

    async def _async_update_data(self) -> NetworkStatus:
        try:
            return await self.client.async_network()
        except ClientError as err:
            raise UpdateFailed("Controller network diagnostics are unavailable") from err
