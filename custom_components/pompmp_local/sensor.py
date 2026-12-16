"""Measured Pomp MP telemetry sensors."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfFrequency, UnitOfPower, UnitOfTemperature, UnitOfVolumeFlowRate
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PompMPConfigEntry
from .const import REPORTED_MODES
from .entity import TelemetryEntity


def _description(key, device, unit, state=SensorStateClass.MEASUREMENT):
    return SensorEntityDescription(
        key=key, translation_key=key, device_class=device, native_unit_of_measurement=unit, state_class=state,
    )


SENSORS = (
    _description("electric_power", SensorDeviceClass.POWER, UnitOfPower.WATT),
    _description("electric_energy", SensorDeviceClass.ENERGY, UnitOfEnergy.KILO_WATT_HOUR,
                 SensorStateClass.TOTAL_INCREASING),
    _description("thermal_power", SensorDeviceClass.POWER, UnitOfPower.WATT),
    _description("thermal_energy", SensorDeviceClass.ENERGY, UnitOfEnergy.KILO_WATT_HOUR,
                 SensorStateClass.TOTAL_INCREASING),
    _description("flow", SensorDeviceClass.VOLUME_FLOW_RATE, UnitOfVolumeFlowRate.LITERS_PER_MINUTE),
    _description("supply_temperature", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    _description("return_temperature", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    _description("outdoor_temperature", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    _description("compressor_frequency", SensorDeviceClass.FREQUENCY, UnitOfFrequency.HERTZ),
    _description("heating_supply_target", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    _description("cooling_supply_target", SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: PompMPConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add sensors even while the passive capture is still collecting samples."""
    async_add_entities([*(PompMPSensor(entry, description) for description in SENSORS), ReportedModeSensor(entry)])


class PompMPSensor(TelemetryEntity, SensorEntity):
    """A numeric measurement from the existing controller's bus traffic."""

    def __init__(self, entry: PompMPConfigEntry, description: SensorEntityDescription) -> None:
        super().__init__(entry, "sensor", description.key)
        self.entity_description = description

    @property
    def native_value(self) -> int | float | None:
        value = self.sample
        return value.value if value is not None else None


class ReportedModeSensor(TelemetryEntity, SensorEntity):
    """Mode reported by the equipment, separately from the controller setting."""

    _attr_translation_key = "reported_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(REPORTED_MODES.values())

    def __init__(self, entry: PompMPConfigEntry) -> None:
        super().__init__(entry, "sensor", "reported_mode", metric="mode")

    @property
    def native_value(self) -> str | None:
        value = self.sample
        return REPORTED_MODES[value.value] if value is not None else None
