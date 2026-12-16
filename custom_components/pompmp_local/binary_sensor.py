"""Measured Pomp MP enable, defrost and fault states and Wi-Fi diagnostics."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PompMPConfigEntry
from .const import BINARY_METRICS
from .entity import NetworkEntity, TelemetryEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: PompMPConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add passive telemetry and the Wi-Fi control diagnostic."""
    async_add_entities([*(PompMPBinarySensor(entry, key) for key in BINARY_METRICS), WiFiAvailableSensor(entry)])


class PompMPBinarySensor(TelemetryEntity, BinarySensorEntity):
    """An independently expiring binary measurement."""

    def __init__(self, entry: PompMPConfigEntry, key: str) -> None:
        super().__init__(entry, "binary_sensor", key)
        self.entity_description = BinarySensorEntityDescription(
            key=key, translation_key=key,
            device_class=BinarySensorDeviceClass.PROBLEM if key == "fault_active" else None,
        )

    @property
    def is_on(self) -> bool | None:
        value = self.sample
        return bool(value.value) if value is not None else None


class WiFiAvailableSensor(NetworkEntity, BinarySensorEntity):
    """Whether the Pi can query the Wi-Fi control interface."""

    def __init__(self, entry: PompMPConfigEntry) -> None:
        super().__init__(entry, "binary_sensor", "wifi_available")

    @property
    def is_on(self) -> bool | None:
        snapshot = self.network_status
        return snapshot.wifi_available if snapshot is not None else None
