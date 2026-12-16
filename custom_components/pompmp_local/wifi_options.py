"""Configure the Pi's Wi-Fi through a timed, pinned SSH trial."""

from __future__ import annotations

from asyncio import CancelledError, Task, get_running_loop, shield, sleep, timeout_at
from contextlib import suppress
from pathlib import Path

import probatio as vol

from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import (
    CONF_HOST_KEY_ALIAS,
    Client,
    ClientError,
    ConfigError,
    ResponseError,
    SSHConnectionError,
    WifiNetwork,
    validate_wifi_credentials,
)
from .const import CONF_KNOWN_HOSTS, CONF_PRIVATE_KEY

_SSID = "ssid"
_HIDDEN = "hidden"
_NEW_HOST = "new_host"
_USABLE_SECURITY = {
    "open": "Open",
    "wpa-personal": "WPA Personal",
    "wpa2-personal": "WPA2 Personal",
    "wpa-wpa2-personal": "WPA/WPA2 Personal",
    "wpa2-wpa3-personal": "WPA2/WPA3 Personal",
}
_CONFIRM_INTERVAL = 3.0
_SWITCH_DELAY = 7.0


class WifiOptionsFlow(OptionsFlow):
    """Scan or manually enter credentials without storing them in Home Assistant."""

    def __init__(self) -> None:
        self._scan_task: Task[list[WifiNetwork]] | None = None
        self._networks: dict[str, WifiNetwork] = {}
        self._trial_task: Task[str] | None = None
        self._confirmed = False

    async def _client(self) -> Client:
        data = self.config_entry.data
        return await self.hass.async_add_executor_job(
            Client.from_config, Path(self.hass.config.path()), data[CONF_HOST], data[CONF_PORT],
            data[CONF_USERNAME], data[CONF_PRIVATE_KEY], data[CONF_KNOWN_HOSTS], data.get(CONF_HOST_KEY_ALIAS),
        )

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Offer discovery and manual entry."""
        return self.async_show_menu(step_id="init", menu_options=["scan", "manual"])

    async def _scan(self) -> list[WifiNetwork]:
        client = await self._client()
        return await client.async_wifi_scan()

    async def async_step_scan(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Run the scan in a flow progress task."""
        if self._scan_task is None:
            self._scan_task = self.hass.async_create_task(
                self._scan(), "Pomp MP Wi-Fi scan", eager_start=False,
            )
        if not self._scan_task.done():
            return self.async_show_progress(
                step_id="scan", progress_action="scanning", progress_task=self._scan_task,
            )
        try:
            networks = self._scan_task.result()
        except (ClientError, ConfigError):
            networks = []
        finally:
            self._scan_task = None
        self._networks = {}
        for network in sorted(networks, key=lambda value: value.signal_dbm, reverse=True):
            if network.security in _USABLE_SECURITY:
                self._networks.setdefault(network.ssid, network)
        return self.async_show_progress_done(next_step_id="choose" if self._networks else "scan_empty")

    async def async_step_scan_empty(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Offer a rescan or manual entry when the scan has no usable results."""
        return self.async_show_menu(step_id="scan_empty", menu_options=["scan", "manual"])

    async def async_step_choose(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Enter the password for a scanned network."""
        if not self._networks:
            return await self.async_step_scan_empty()
        return await self._credentials("choose", user_input)

    async def async_step_manual(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Enter a network name exactly, including a hidden SSID."""
        return await self._credentials("manual", user_input)

    async def _credentials(self, step: str, user_input: dict | None) -> ConfigFlowResult:
        if self._trial_task is not None:
            return await self.async_step_trial()
        errors: dict[str, str] = {}
        # Home Assistant can advance from scan progress with an empty payload.
        if user_input is not None and _SSID in user_input:
            try:
                ssid, password = user_input[_SSID], user_input.get(CONF_PASSWORD, "")
                hidden = user_input.get(_HIDDEN, False)
                validate_wifi_credentials(ssid, password, hidden)
                if step == "choose":
                    network = self._networks.get(ssid)
                    if network is None:
                        raise ConfigError(_SSID, "invalid_ssid")
                    if (network.security == "open") != (password == ""):
                        raise ConfigError(CONF_PASSWORD, "wifi_password_mismatch")
                original = await self._client()
                new_host = user_input.get(_NEW_HOST, "").strip()
                try:
                    target = original.for_host(new_host) if new_host else original
                except ConfigError:
                    raise ConfigError(_NEW_HOST, "invalid_host") from None
            except ConfigError as err:
                permitted_fields = {_SSID, CONF_PASSWORD, _HIDDEN, _NEW_HOST}
                errors[err.field if err.field in permitted_fields else "base"] = err.reason
            else:
                if self._trial_task is None:
                    self._trial_task = self.hass.async_create_task(
                        self._run_trial(original, target, ssid, password, hidden),
                        "Pomp MP Wi-Fi trial", eager_start=False,
                    )
                return await self.async_step_trial()

        if step == "choose":
            selector = SelectSelector(SelectSelectorConfig(
                options=[
                    {
                        "value": net.ssid,
                        "label": f"{net.ssid} · {_USABLE_SECURITY[net.security]} · {net.signal_dbm} dBm",
                    }
                    for net in self._networks.values()
                ], mode=SelectSelectorMode.DROPDOWN,
            ))
        else:
            selector = TextSelector()
        fields = {
            vol.Required(_SSID): selector,
            vol.Optional(CONF_PASSWORD): TextSelector(TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="new-password",
            )),
            vol.Optional(_NEW_HOST): TextSelector(),
        }
        if step == "manual":
            fields[vol.Optional(_HIDDEN, default=False)] = BooleanSelector()
        suggestions = {key: value for key, value in (user_input or {}).items() if key != CONF_PASSWORD}
        return self.async_show_form(
            step_id=step, data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggestions),
            errors=errors,
        )

    async def async_step_trial(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Wait for the trial in a background progress step."""
        assert self._trial_task is not None
        if not self._trial_task.done():
            return self.async_show_progress(
                step_id="trial", progress_action="trying_network", progress_task=self._trial_task,
            )
        return self.async_show_progress_done(next_step_id="trial_result")

    async def async_step_trial_result(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Close with the trial outcome and leave options storage unchanged."""
        assert self._trial_task is not None
        return self.async_abort(reason=self._trial_task.result())

    async def _run_trial(self, original: Client, target: Client, ssid: str, password: str, hidden: bool) -> str:
        loop = get_running_loop()
        started = loop.time()
        try:
            trial = await original.async_wifi_stage(ssid, password, hidden)
        except (SSHConnectionError, ResponseError):
            # An ambiguous stage might already have started. The Pi owns rollback.
            return "wifi_trial_unconfirmed"
        except ClientError:
            return "wifi_stage_failed"
        finally:
            del password

        deadline = started + trial.rollback_seconds
        try:
            await sleep(min(_SWITCH_DELAY, max(0, deadline - loop.time())))
            while loop.time() < deadline:
                attempt = self.hass.async_create_task(
                    self._confirm_once(original, target, trial.token, deadline), "Confirm Pomp MP Wi-Fi trial",
                )
                try:
                    result = await shield(attempt)
                except CancelledError:
                    # The Pi might have committed during this request. Finish its
                    # readback and save a verified new host before dropping the flow.
                    with suppress(ClientError, TimeoutError):
                        await attempt
                    raise
                if result == "confirmed":
                    return "wifi_connected"
                if result == "rolled_back":
                    return "wifi_rolled_back"
                await sleep(min(_CONFIRM_INTERVAL, max(0, deadline - loop.time())))
        except CancelledError:
            if not self._confirmed:
                with suppress(ClientError):
                    await original.async_wifi_cancel(trial.token)
            raise
        except (ClientError, TimeoutError):
            return "wifi_trial_unconfirmed"
        return "wifi_trial_unconfirmed"

    async def _confirm_once(self, original: Client, target: Client, token: str, deadline: float) -> str:
        try:
            async with timeout_at(deadline):
                status = await target.async_wifi_confirm(token)
        except SSHConnectionError:
            return "pending"
        if status == "confirmed":
            self._confirmed = True
            if target.host != original.host:
                entry = self.config_entry
                self.hass.config_entries.async_update_entry(entry, data={
                    **entry.data, CONF_HOST: target.host, CONF_HOST_KEY_ALIAS: target.host_key_alias,
                })
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return status
