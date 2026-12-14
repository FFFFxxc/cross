import asyncio
import unittest
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon.errors.common import InvalidBufferError
from telethon.network.mtprotosender import MTProtoSender

from tg_migrator.config import AutomationConfig, Targets
from tg_migrator.watch import maintain_connection, run_watcher, worker_heartbeat_loop


class StopSignal(Exception):
    pass


class FakeClient:
    def __init__(self):
        self.run_calls = 0
        self.connect_calls = 0
        self.disconnect_calls = 0

    async def run_until_disconnected(self):
        self.run_calls += 1
        if self.run_calls == 1:
            raise InvalidBufferError(b"HTTP code 429")
        raise StopSignal()

    async def disconnect(self):
        self.disconnect_calls += 1

    async def connect(self):
        self.connect_calls += 1


class IncompleteReadClient(FakeClient):
    async def run_until_disconnected(self):
        self.run_calls += 1
        if self.run_calls == 1:
            raise asyncio.IncompleteReadError(b"", 8)
        raise StopSignal()


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_lost_pong_does_not_close_reconnected_transport(self):
        client = FakeClient()
        sender = MTProtoSender(None, loggers=defaultdict(Mock))
        client._sender = sender
        sender.send = Mock()
        sender._start_reconnect = Mock()
        sender._keepalive_ping(11)
        client.connect = AsyncMock(side_effect=[ConnectionError(), None])
        sleep = AsyncMock()
        with self.assertRaises(StopSignal):
            await maintain_connection(client, sleep=sleep)
        sender._keepalive_ping(22)
        sender._start_reconnect.assert_not_called()
        self.assertEqual(sender._ping, 22)
        self.assertEqual(client.connect.await_count, 2)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [1, 2])

    async def test_worker_heartbeat_is_written_before_each_wait(self):
        state = SimpleNamespace(touch_worker_heartbeat=Mock())
        waits = []

        async def stop_after_two(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise StopSignal()

        with self.assertRaises(StopSignal):
            await worker_heartbeat_loop(state, interval=17, sleep=stop_after_two)

        self.assertEqual(state.touch_worker_heartbeat.call_count, 2)
        self.assertEqual(waits, [17, 17])

    async def test_worker_heartbeat_tracks_prolonged_disconnect_and_clears_on_reconnect(self):
        settings = {}
        state = SimpleNamespace(
            touch_worker_heartbeat=Mock(),
            get_setting=lambda key, default=None: settings.get(key, default),
            set_setting=lambda key, value: settings.__setitem__(key, value),
        )
        connected_states = iter([False, False, False, True])
        client = SimpleNamespace(is_connected=lambda: next(connected_states))
        ticks = 0

        async def stop_after_four(_seconds):
            nonlocal ticks
            ticks += 1
            if ticks == 3:
                self.assertIn("отключена", settings.get("worker_last_error", ""))
            if ticks >= 4:
                raise StopSignal()

        with self.assertRaises(StopSignal):
            await worker_heartbeat_loop(
                state,
                client=client,
                interval=1,
                sleep=stop_after_four,
            )

        self.assertEqual(settings.get("worker_last_error"), "")

    async def test_transient_telegram_disconnect_reconnects_before_retrying(self):
        client = FakeClient()

        async def no_wait(_seconds):
            return None

        with self.assertRaises(StopSignal):
            await maintain_connection(client, sleep=no_wait)

        self.assertEqual(client.run_calls, 2)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertEqual(client.connect_calls, 1)

    async def test_incomplete_telegram_read_reconnects_before_retrying(self):
        client = IncompleteReadClient()

        async def no_wait(_seconds):
            return None

        with self.assertRaises(StopSignal):
            await maintain_connection(client, sleep=no_wait)

        self.assertEqual(client.run_calls, 2)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertEqual(client.connect_calls, 1)

    def automation_config(self, enabled):
        return AutomationConfig(
            enabled=enabled,
            owner_ids=frozenset({8235497168}),
            destination="webnmy",
            initial_source="animeworldmem",
            database_url=None,
            max_token="token",
            max_channel="channel_animenaruto",
            max_api_base="https://platform-api2.max.ru",
            signature_text="НАШ ТГК",
            signature_url="https://t.me/webm4ik",
            queue_minimum=18,
            refill_interval=900,
            scan_limit=120,
            fresh_days=30,
            target_scan_limit=1000,
        )

    async def test_disabled_config_preserves_legacy_watcher(self):
        legacy = AsyncMock()
        automation = AsyncMock()
        with (
            patch("tg_migrator.watch._run_legacy_watcher", legacy),
            patch("tg_migrator.watch._run_automation_watcher", automation),
        ):
            await run_watcher(
                object(),
                Targets("old-source", "webnmy"),
                self.automation_config(False),
            )
        legacy.assert_awaited_once()
        automation.assert_not_awaited()

    async def test_enabled_config_uses_automation_watcher(self):
        legacy = AsyncMock()
        automation = AsyncMock()
        with (
            patch("tg_migrator.watch._run_legacy_watcher", legacy),
            patch("tg_migrator.watch._run_automation_watcher", automation),
        ):
            await run_watcher(
                object(),
                Targets("old-source", "webnmy"),
                self.automation_config(True),
            )
        automation.assert_awaited_once()
        legacy.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
