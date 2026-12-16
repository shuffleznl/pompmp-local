"""Shared Pomp MP device and telemetry entity behavior."""

import time

from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PompMPConfigEntry
from .client import NetworkStatus, Sample
from .const import DEVICE_NAME, DOMAIN, ENTITY_PREFIX
from .coordinator import TelemetryCoordinator
from .network import NetworkCoordinator


def device_info(entry: PompMPConfigEntry) -> DeviceInfo:
    """Use a single device for control and measured telemetry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)}, name=DEVICE_NAME,
        manufacturer="DeWarmte", model="Pomp MP",
    )


class TelemetryEntity(CoordinatorEntity[TelemetryCoordinator]):
    """An independently expiring controller measurement."""

    _attr_has_entity_name = True

    def __init__(self, entry: PompMPConfigEntry, platform: str, key: str, metric: str | None = None) -> None:
        super().__init__(entry.runtime_data.telemetry, context=key)
        self._metric = metric or key
        self._attr_device_info = device_info(entry)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self.entity_id = f"{platform}.{ENTITY_PREFIX}_{key}"

    @property
    def sample(self) -> Sample | None:
        """Return the last measured sample while it remains fresh."""
        value = (self.coordinator.data or {}).get(self._metric)
        return value if value is not None and value.fresh(time.time()) else None

    @property
    def available(self) -> bool:
        """Use the age of this field independently of the SSH poll status."""
        return self.sample is not None


class NetworkEntity(CoordinatorEntity[NetworkCoordinator]):
    """A Wi-Fi diagnostic for the existing Pomp MP device."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, entry: PompMPConfigEntry, platform: str, key: str) -> None:
        super().__init__(entry.runtime_data.network, context=key)
        self._attr_device_info = device_info(entry)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self.entity_id = f"{platform}.{ENTITY_PREFIX}_{key}"

    @property
    def available(self) -> bool:
        """Only report this snapshot when network polling succeeds."""
        return super().available and self.coordinator.data_or_none is not None

    @property
    def network_status(self) -> NetworkStatus | None:
        """Return the last successful snapshot while it is available."""
        return self.coordinator.data_or_none if super().available else None
