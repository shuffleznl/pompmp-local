"""Expose the Pi's effective fixed heating-water setpoint."""

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PompMPConfigEntry
from .client import ClientError
from .const import DOMAIN, ENTITY_PREFIX
from .entity import device_info
from .heating import HeatingCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: PompMPConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register the heating-water setting."""
    async_add_entities([PompMPHeatingNumber(entry)])


class PompMPHeatingNumber(CoordinatorEntity[HeatingCoordinator], NumberEntity):
    """Set the two endpoints of an already flat heating curve together."""

    _attr_has_entity_name = True
    _attr_translation_key = "heating_temperature"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: PompMPConfigEntry) -> None:
        super().__init__(entry.runtime_data.heating)
        self._attr_device_info = device_info(entry)
        self._attr_unique_id = f"{entry.entry_id}_heating_temperature"
        self.entity_id = f"number.{ENTITY_PREFIX}_heating_temperature"

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data_or_none is not None

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data_or_none
        return data.temperature if data is not None else None

    @property
    def native_min_value(self) -> int:
        data = self.coordinator.data_or_none
        return data.minimum if data is not None else 20

    @property
    def native_max_value(self) -> int:
        data = self.coordinator.data_or_none
        return data.maximum if data is not None else 30

    async def async_set_native_value(self, value: float) -> None:
        """Accept only whole degrees in the currently reported writable range."""
        if not self.available:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="heating_temperature_unavailable")
        if type(value) not in (int, float) or not self.native_min_value <= value <= self.native_max_value or value % 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_heating_temperature")
        try:
            await self.coordinator.async_set_temperature(int(value))
        except ClientError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="heating_temperature_not_confirmed") from err
