"""Configuration flow for the Pomp MP SSH connection."""

from __future__ import annotations

import asyncio
from pathlib import Path

import probatio as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_USERNAME
from homeassistant.core import callback

from .client import Client, ClientError, ConfigError, ResponseError
from .const import (
    CONF_KNOWN_HOSTS,
    CONF_PRIVATE_KEY,
    DEFAULT_KNOWN_HOSTS,
    DEFAULT_PORT,
    DEFAULT_PRIVATE_KEY,
    DEFAULT_USERNAME,
    DEVICE_NAME,
    DOMAIN,
)
from .wifi_options import WifiOptionsFlow

_SCHEMA = vol.Schema({
    vol.Required(CONF_HOST): str,
    vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.Port(),
    vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
    vol.Required(CONF_PRIVATE_KEY, default=DEFAULT_PRIVATE_KEY): str,
    vol.Required(CONF_KNOWN_HOSTS, default=DEFAULT_KNOWN_HOSTS): str,
})


class PompMPConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create the config entry from a verified read-only SSH connection."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Expose the controller's Wi-Fi settings in Configure."""
        return WifiOptionsFlow()

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Configure the controller with the restricted key and host pin."""
        self._async_abort_entries_match()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                client = await self.hass.async_add_executor_job(
                    Client.from_config, Path(self.hass.config.path()), user_input[CONF_HOST],
                    user_input[CONF_PORT], user_input[CONF_USERNAME], user_input[CONF_PRIVATE_KEY],
                    user_input[CONF_KNOWN_HOSTS],
                )
            except ConfigError as err:
                errors[err.field] = err.reason
            else:
                results = await asyncio.gather(client.async_mode(), client.async_telemetry(), return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException) and not isinstance(result, ClientError):
                        raise result
                if all(isinstance(result, ClientError) for result in results):
                    errors["base"] = ("invalid_response" if any(isinstance(result, ResponseError) for result in results)
                                      else "cannot_connect")
                else:
                    return self.async_create_entry(
                        title=DEVICE_NAME, data={**user_input, CONF_HOST: client.host, CONF_USERNAME: client.username},
                    )

        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(_SCHEMA, user_input), errors=errors,
        )
