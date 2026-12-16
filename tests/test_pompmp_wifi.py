"""Regression tests for the pinned SSH Wi-Fi trial and options flow."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

try:
    import homeassistant  # noqa: F401
except ModuleNotFoundError as err:
    if err.name != "homeassistant":
        raise
    raise unittest.SkipTest("Run these tests with Home Assistant installed") from err

from custom_components.pompmp_local import client, wifi_options

TOKEN = "a" * 32


def endpoint(port=22):
    return client.Client("original.example", port, "pompmp-ha", Path("key"), Path("known_hosts"))


class WifiClientTests(unittest.IsolatedAsyncioTestCase):
    def test_move_retains_original_pin_for_default_and_nonstandard_ports(self):
        for port, alias in ((22, "original.example"), (2222, "[original.example]:2222")):
            with self.subTest(port=port):
                original = endpoint(port)
                new = original.for_host("192.168.20.240")
                self.assertEqual(new.known_hosts, original.known_hosts)
                self.assertEqual(new.host_key_alias, alias)
                argv = new._argv("status")
                self.assertIn(f"HostKeyAlias={alias}", argv)
                self.assertIn("StrictHostKeyChecking=yes", argv)
                self.assertEqual(argv[-3:], ("--", "192.168.20.240", "status"))
                self.assertEqual(new.for_host("second.example").host_key_alias, alias)
        for hostile in ("-oProxyCommand=cat", "other@host", "foo.test\nbar.test"):
            with self.subTest(hostile=hostile), self.assertRaises(client.ConfigError):
                endpoint().for_host(hostile)

    async def test_password_only_reaches_stdin_and_existing_status_has_no_stdin(self):
        secret = "test; p@ss word"
        output = json.dumps({"schema": 1, "token": TOKEN, "rollback_seconds": 120}).encode()
        process = Mock(returncode=0)
        process.stdout.readexactly = AsyncMock(side_effect=asyncio.IncompleteReadError(output, 65_537))
        process.stdin.drain = AsyncMock()
        process.wait = AsyncMock(return_value=0)
        with patch.object(client.asyncio, "create_subprocess_exec", return_value=process) as spawn:
            self.assertEqual(await endpoint().async_wifi_stage(" Hidden café ", secret, True), client.WifiTrial(TOKEN, 120))
        self.assertNotIn(secret, repr(spawn.call_args))
        self.assertNotIn("-n", spawn.call_args.args)
        self.assertEqual(spawn.call_args.kwargs["stdin"], asyncio.subprocess.PIPE)
        self.assertEqual(json.loads(process.stdin.write.call_args.args[0]), {
            "ssid": " Hidden café ", "password": secret, "hidden": True,
        })
        process.stdin.close.assert_called_once_with()
        self.assertIn("-n", endpoint()._argv("status"))
        with self.assertRaises(ValueError):
            endpoint()._argv("status", has_input=True)

    async def test_invalid_credentials_do_not_launch_ssh(self):
        with patch.object(client.asyncio, "create_subprocess_exec") as spawn:
            with self.assertRaises(client.ConfigError):
                await endpoint().async_wifi_stage("é" * 17, "password", True)
            with self.assertRaises(client.ConfigError):
                await endpoint().async_wifi_stage("hidden", "password\nx", True)
        spawn.assert_not_awaited()


class _OptionsFlow(wifi_options.WifiOptionsFlow):
    @property
    def config_entry(self):
        return self.entry


class WifiTrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = _OptionsFlow()
        self.flow.flow_id = "test-flow"
        self.flow.handler = "test-entry"
        self.flow.entry = SimpleNamespace(entry_id="test-entry", data={"host": "original.example"})
        self.flow.hass = SimpleNamespace(
            async_create_task=lambda task, name, **_: asyncio.create_task(task, name=name),
            config_entries=SimpleNamespace(async_update_entry=Mock(), async_schedule_reload=Mock()),
        )
        self.original = Mock(spec=client.Client, host="original.example")
        self.new = Mock(spec=client.Client, host="new.example", host_key_alias="original.example")
        self.original.async_wifi_stage.return_value = client.WifiTrial(TOKEN, 120)

    async def test_hidden_input_masks_password_and_never_uses_it_as_suggestion(self):
        result = await self.flow.async_step_manual({"ssid": "example", "password": "short", "hidden": True})
        fields = {key.schema: (key, selector) for key, selector in result["data_schema"].schema.items()}
        password, selector = fields["password"]
        self.assertEqual(selector.config["type"], "password")
        self.assertNotIn("short", repr(password.description))
        self.assertEqual(result["errors"], {"password": "invalid_wifi_password"})

    async def test_empty_scan_continuation_shows_network_selection(self):
        self.flow._scan = AsyncMock(return_value=[client.WifiNetwork("example", -65, "wpa2-personal")])
        with patch.object(self.flow, "async_show_progress"):
            await self.flow.async_step_scan()
        await self.flow._scan_task
        progress = await self.flow.async_step_scan()
        self.assertEqual(progress["type"], "progress_done")
        self.assertEqual(progress["step_id"], "choose")
        form = await self.flow.async_step_choose({})
        self.assertEqual(form["type"], "form")
        self.assertEqual(form["step_id"], "choose")
        self.original.async_wifi_stage.assert_not_awaited()

    async def test_only_confirmed_pinned_target_updates_locator(self):
        self.new.async_wifi_confirm.side_effect = [client.SSHConnectionError(), "pending", "confirmed"]
        with patch.multiple(wifi_options, _SWITCH_DELAY=0, _CONFIRM_INTERVAL=0):
            result = await self.flow._run_trial(self.original, self.new, "hidden", "password", True)
        self.assertEqual(result, "wifi_connected")
        self.original.async_wifi_stage.assert_awaited_once_with("hidden", "password", True)
        self.original.async_wifi_confirm.assert_not_awaited()
        self.assertEqual(self.new.async_wifi_confirm.await_args_list, [call(TOKEN)] * 3)
        self.flow.hass.config_entries.async_update_entry.assert_called_once_with(self.flow.entry, data={
            "host": "new.example", "host_key_alias": "original.example",
        })
        self.flow.hass.config_entries.async_schedule_reload.assert_called_once_with("test-entry")

    async def test_lost_stage_reply_does_not_repeat_credentials(self):
        self.original.async_wifi_stage.side_effect = client.SSHConnectionError()
        result = await self.flow._run_trial(self.original, self.new, "hidden", "password", True)
        self.assertEqual(result, "wifi_trial_unconfirmed")
        self.original.async_wifi_stage.assert_awaited_once()
        self.new.async_wifi_confirm.assert_not_awaited()
        self.flow.hass.config_entries.async_update_entry.assert_not_called()

    async def test_rollback_does_not_overwrite_locator(self):
        self.new.async_wifi_confirm.return_value = "rolled_back"
        with patch.object(wifi_options, "_SWITCH_DELAY", 0):
            result = await self.flow._run_trial(self.original, self.new, "hidden", "password", True)
        self.assertEqual(result, "wifi_rolled_back")
        self.flow.hass.config_entries.async_update_entry.assert_not_called()

    async def test_cancel_during_inflight_commit_keeps_a_verified_new_locator(self):
        started = asyncio.Event()
        done = asyncio.Event()

        async def confirm(_token):
            started.set()
            await done.wait()
            return "confirmed"

        self.new.async_wifi_confirm.side_effect = confirm
        with patch.object(wifi_options, "_SWITCH_DELAY", 0):
            task = asyncio.create_task(self.flow._run_trial(self.original, self.new, "SSID", "password", False))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            done.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.flow.hass.config_entries.async_update_entry.assert_called_once()
        self.original.async_wifi_cancel.assert_not_awaited()
