"""Measured Pomp MP enable, defrost and fault states."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PompMPConfigEntry
from .const import BINARY_METRICS
from .entity import TelemetryEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: PompMPConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add passive binary telemetry entities."""
    async_add_entities(PompMPBinarySensor(entry, key) for key in BINARY_METRICS)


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
