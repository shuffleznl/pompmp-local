"""Original controller mode selection."""

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PompMPConfigEntry
from .client import ClientError
from .const import DOMAIN, ENTITY_PREFIX, MODES
from .coordinator import ModeCoordinator
from .entity import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: PompMPConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the controller's single mode selector."""
    async_add_entities([PompMPModeSelect(entry)])


class PompMPModeSelect(CoordinatorEntity[ModeCoordinator], SelectEntity):
    """Expose the effective mode and issue explicitly selected requests only."""

    _attr_has_entity_name = True
    _attr_translation_key = "mode"
    _attr_options = list(MODES)

    def __init__(self, entry: PompMPConfigEntry) -> None:
        super().__init__(entry.runtime_data.mode)
        self._attr_device_info = device_info(entry)
        self._attr_unique_id = f"{entry.entry_id}_mode"
        self.entity_id = f"select.{ENTITY_PREFIX}_mode"

    @property
    def current_option(self) -> str | None:
        return self.coordinator.data

    async def async_select_option(self, option: str) -> None:
        """Wait for the original controller to confirm the new setting."""
        if option not in MODES:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_mode")
        try:
            await self.coordinator.async_set_mode(option)
        except ClientError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="mode_not_confirmed",
                translation_placeholders={"mode": option},
            ) from err
