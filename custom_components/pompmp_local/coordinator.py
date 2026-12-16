"""Independent polling for controller mode and measured telemetry."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import Client, ClientError, ResponseError, SSHConnectionError, Sample
from .const import MAX_SAMPLE_AGE, MODES

_LOGGER = logging.getLogger(__name__)
MODE_READ_RETRY_DELAY = 1.0


class ModeCoordinator(DataUpdateCoordinator[str]):
    """Poll the original controller's effective setting."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: Client) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name="Pomp MP mode",
            update_interval=timedelta(seconds=20),
        )
        self.client = client
        self._lock = asyncio.Lock()

    async def _async_read_mode(self) -> str:
        async with self._lock:
            return await self.client.async_mode()

    async def _async_update_data(self) -> str:
        try:
            try:
                return await self._async_read_mode()
            except SSHConnectionError:
                # Let explicit mode commands acquire the lock between read attempts.
                await asyncio.sleep(MODE_READ_RETRY_DELAY)
                return await self._async_read_mode()
        except ClientError as err:
            raise UpdateFailed(str(err)) from err

    async def async_set_mode(self, mode: str) -> None:
        """Send the request once and publish only verified status."""
        if mode not in MODES:
            raise ValueError("Unsupported controller mode")
        try:
            async with self._lock:
                returned = await self.client.async_mode(mode)
                confirmed = await self.client.async_mode()
                self.async_set_updated_data(confirmed)
                if returned != mode or confirmed != mode:
                    raise ResponseError("Controller did not confirm the requested mode")
        except ClientError:
            await self.async_request_refresh()
            raise


class TelemetryCoordinator(DataUpdateCoordinator[dict[str, Sample]]):
    """Keep the most recent measured value per field until its own expiry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: Client) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name="Pomp MP telemetry",
            update_interval=timedelta(seconds=15),
        )
        self.client = client
        self._cancel_expiry: CALLBACK_TYPE | None = None
        self._closed = False

    async def _async_update_data(self) -> dict[str, Sample]:
        try:
            current = await self.client.async_telemetry()
        except ClientError as err:
            # The cache still ages on its own if the next SSH poll fails.
            raise UpdateFailed(str(err)) from err
        now = time.time()
        samples = {key: value for key, value in (self.data or {}).items() if value.fresh(now)}
        for key, value in current.items():
            if key not in samples or samples[key].sampled_at < value.sampled_at:
                samples[key] = value
        self._schedule_expiry(samples, now)
        return samples

    @callback
    def _schedule_expiry(self, samples: dict[str, Sample], now: float) -> None:
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        earliest = min((value.sampled_at for value in samples.values() if value.fresh(now)), default=None)
        if not self._closed and earliest is not None:
            self._cancel_expiry = async_call_later(self.hass, earliest + MAX_SAMPLE_AGE - now, self._expire)

    @callback
    def _expire(self, _now) -> None:
        self._cancel_expiry = None
        self.async_update_listeners()
        self._schedule_expiry(self.data or {}, time.time())

    async def async_shutdown(self) -> None:
        """Stop polling and cancel the per-field expiry callback."""
        self._closed = True
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        await super().async_shutdown()
