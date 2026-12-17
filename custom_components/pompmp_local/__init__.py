"""Home Assistant integration for the original Pomp MP controller."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .client import Client, ConfigError
from .coordinator import ModeCoordinator, TelemetryCoordinator
from .heating import HeatingCoordinator
from .network import NetworkCoordinator

PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT, Platform.NUMBER)


@dataclass
class RuntimeData:
    """Polling state for this config entry."""

    mode: ModeCoordinator
    telemetry: TelemetryCoordinator
    network: NetworkCoordinator
    heating: HeatingCoordinator


PompMPConfigEntry = ConfigEntry[RuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: PompMPConfigEntry) -> bool:
    """Set up polling without writing anything to the controller."""
    try:
        client = await hass.async_add_executor_job(
            Client.from_config, Path(hass.config.path()), entry.data["host"], entry.data["port"],
            entry.data["username"], entry.data["private_key"], entry.data["known_hosts"],
            entry.data.get("host_key_alias"),
        )
    except ConfigError as err:
        raise ConfigEntryError(f"Invalid Pomp MP setting ({err.field}): {err.reason}") from err

    data = entry.runtime_data = RuntimeData(
        ModeCoordinator(hass, entry, client), TelemetryCoordinator(hass, entry, client),
        NetworkCoordinator(hass, entry, client), HeatingCoordinator(hass, entry, client),
    )
    await asyncio.gather(data.mode.async_refresh(), data.telemetry.async_refresh())
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(hass, data.network.async_refresh(), "Pomp MP network diagnostics")
    entry.async_create_background_task(hass, data.heating.async_refresh(), "Pomp MP heating setpoint")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PompMPConfigEntry) -> bool:
    """Unload this config entry and stop the coordinators."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
