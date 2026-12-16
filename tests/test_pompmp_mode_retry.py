"""Regression tests for the Home Assistant mode status retry."""

import asyncio
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

try:
    from homeassistant.helpers.update_coordinator import UpdateFailed
except ModuleNotFoundError as err:
    if err.name != "homeassistant":
        raise
    raise unittest.SkipTest("Run these tests with Home Assistant installed") from err

from custom_components.pompmp_local import client, coordinator


class ModeRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controller = Mock(spec=client.Client)
        self.mode = object.__new__(coordinator.ModeCoordinator)
        self.mode.client = self.controller
        self.mode._lock = asyncio.Lock()
        self.mode.async_request_refresh = AsyncMock()

    async def test_one_failed_read_is_retried_with_lock_released(self):
        self.controller.async_mode.side_effect = [client.SSHConnectionError("timeout"), "Heat"]

        async def check_backoff(delay):
            self.assertEqual(delay, 1.0)
            self.assertFalse(self.mode._lock.locked())

        with patch.object(coordinator.asyncio, "sleep", new=AsyncMock(side_effect=check_backoff)) as backoff:
            self.assertEqual(await self.mode._async_update_data(), "Heat")
        backoff.assert_awaited_once()
        self.assertEqual(self.controller.async_mode.await_args_list, [call(), call()])

    async def test_two_failed_reads_are_reported(self):
        self.controller.async_mode.side_effect = [
            client.SSHConnectionError("timeout"), client.SSHConnectionError("exit status 255"),
        ]
        with patch.object(coordinator, "MODE_READ_RETRY_DELAY", 0):
            with self.assertRaisesRegex(UpdateFailed, "exit status 255"):
                await self.mode._async_update_data()
        self.assertEqual(self.controller.async_mode.await_count, 2)

    async def test_controller_errors_and_bad_responses_are_reported_immediately(self):
        for error in (client.ClientError("exit status 1"), client.ResponseError("Invalid controller mode")):
            with self.subTest(error=type(error).__name__):
                self.controller.async_mode.reset_mock()
                self.controller.async_mode.side_effect = error
                with self.assertRaises(UpdateFailed):
                    await self.mode._async_update_data()
                self.controller.async_mode.assert_awaited_once_with()

    async def test_mode_write_failure_does_not_repeat_the_write(self):
        self.controller.async_mode.side_effect = client.SSHConnectionError("timeout")
        with self.assertRaises(client.SSHConnectionError):
            await self.mode.async_set_mode("Cool")
        self.controller.async_mode.assert_awaited_once_with("Cool")
        self.mode.async_request_refresh.assert_awaited_once_with()


class SSHFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_ssh_error_status_is_classified_as_retryable(self):
        endpoint = client.Client("example.test", 22, "pompmp-ha", Path("key"), Path("known_hosts"))
        for status, expected in ((255, client.SSHConnectionError), (1, client.ClientError)):
            with self.subTest(status=status):
                process = Mock(returncode=status)
                process.stdout.readexactly = AsyncMock(side_effect=asyncio.IncompleteReadError(b"", 1))
                process.wait = AsyncMock(return_value=status)
                with patch.object(client.asyncio, "create_subprocess_exec", return_value=process):
                    with self.assertRaises(expected) as result:
                        await endpoint.async_mode()
                self.assertIs(type(result.exception), expected)

    async def test_request_timeout_is_classified_as_retryable(self):
        endpoint = client.Client("example.test", 22, "pompmp-ha", Path("key"), Path("known_hosts"))
        process = Mock(returncode=None)
        process.stdout.readexactly = AsyncMock(side_effect=TimeoutError())
        process.communicate = AsyncMock()
        with patch.object(client.asyncio, "create_subprocess_exec", return_value=process):
            with self.assertRaisesRegex(client.SSHConnectionError, "timed out"):
                await endpoint.async_mode()
        process.kill.assert_called_once_with()
        process.communicate.assert_awaited_once_with()
