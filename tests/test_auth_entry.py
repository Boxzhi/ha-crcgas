"""Exercise the real setup, timer callbacks and coordinator with no HA/network."""
import asyncio
import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from test_auth import ROOT, Response, Session, TIMEOUT, TOKENS, fake_aiohttp, success


class Coordinator:
    def __init__(self, hass, logger, *, update_method, **kwargs):
        self.data = None
        self.update = update_method

    async def async_request_refresh(self):
        self.data = await self.update()

    async_config_entry_first_refresh = async_request_refresh


class EntryAuthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.jobs = {}
        self.store = NS(async_load=AsyncMock(return_value=None))
        self.hass = NS(data={}, services=Mock(), config=NS(time_zone="UTC"),
                       config_entries=NS(async_forward_entry_setups=self.forward,
                                         async_update_entry=lambda entry, data: setattr(entry, "data", data)))
        self.entry = NS(data={"bo_token": "bo", "refresh_token": "rt", "wx_code": "wx"},
                        title="test", entry_id="x", options={}, async_start_reauth=Mock(),
                        async_on_unload=Mock(), add_update_listener=Mock())
        self.hass.async_create_task = self.start_task
        dt = NS(utcnow=lambda: datetime.now(timezone.utc), get_time_zone=lambda _: timezone.utc)
        name = "_crcgas_entry"
        spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py")
        self.integration = importlib.util.module_from_spec(spec)
        modules = {
            name: self.integration, "aiohttp": fake_aiohttp,
            name + ".payment_websocket": NS(websocket_payment_history=Mock()),
            "homeassistant.const": NS(Platform=Mock()),
            "homeassistant.config_entries": NS(ConfigEntry=object),
            "homeassistant.core": NS(HomeAssistant=object, callback=lambda f: f),
            "homeassistant.components": NS(websocket_api=Mock()),
            "homeassistant.components.sensor": NS(SensorEntity=object),
            "homeassistant.components.sensor.const": NS(SensorStateClass=Mock()),
            "homeassistant.helpers": NS(entity_registry=Mock()),
            "homeassistant.helpers.storage": NS(Store=Mock(return_value=self.store)),
            "homeassistant.helpers.event": NS(async_track_time_interval=self.track,
                                               async_call_later=Mock(), async_track_point_in_utc_time=Mock()),
            "homeassistant.helpers.aiohttp_client": NS(async_get_clientsession=lambda _: self.session),
            "homeassistant.helpers.update_coordinator": NS(DataUpdateCoordinator=Coordinator),
            "homeassistant.util": NS(dt=dt),
        }
        patched = patch.dict(sys.modules, modules)
        patched.start()
        self.addCleanup(patched.stop)
        spec.loader.exec_module(self.integration)

    def track(self, hass, callback, interval):
        self.jobs[interval.total_seconds()] = callback
        return Mock()

    def start_task(self, coro):
        self.task = asyncio.create_task(coro)
        return self.task

    async def forward(self, entry, platforms):
        await self.integration.sensor.async_setup_entry(self.hass, entry, Mock())
        self.coordinator = self.hass.data["crcgas"]["x_coordinator"]
        self.api = self.hass.data["crcgas"]["x_api"]

    async def test_expired_startup_prompts_once_without_query_loop(self):
        self.session = Session([Response(TIMEOUT)])
        with patch.object(self.integration.auth_diag, "both_expired", return_value=True):
            await self.integration.async_setup_entry(self.hass, self.entry)
            await self.task
        self.assertEqual(self.coordinator.data["integration_status"], "token_expired")
        await self.jobs[60](object())
        await self.jobs[3600](object())
        await self.coordinator.async_request_refresh()
        self.assertEqual(len(self.session.calls), 1)
        self.entry.async_start_reauth.assert_called_once_with(self.hass)

    async def test_timer_expiry_updates_cached_status_before_next_poll(self):
        self.session = Session([Response(success(None)), Response(TIMEOUT)])
        # Control startup task timing; seed a previous successful data update.
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.coordinator.data = {"account_balance": 8, "integration_status": "normal",
                                 "last_fetch_time": "earlier"}
        self.api._retry_at = 0
        with patch.object(self.integration.auth_diag, "both_expired", return_value=True):
            await self.jobs[60](object())
        self.assertEqual(self.coordinator.data["integration_status"], "token_expired")
        self.assertEqual(self.coordinator.data["last_fetch_time"], "earlier")
        self.assertNotEqual(self.coordinator.data["balance_data_status"], "fresh")
        self.entry.async_start_reauth.assert_called_once()
        self.assertEqual(len(self.session.calls), 2)

    async def test_new_credentials_beat_inflight_rotation(self):
        gate = asyncio.Event()
        self.session = Session([Response(success(None)), Response(TOKENS, gate)])
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.api._retry_at = 0
        refresh = asyncio.create_task(self.jobs[3600](object()))
        await asyncio.sleep(0)
        self.entry.data["bo_token"] = "new-login"
        gate.set()
        await refresh
        self.assertEqual(len(self.session.calls), 2)
        self.assertEqual(self.entry.data["bo_token"], "new-login")
        self.entry.async_start_reauth.assert_not_called()

    async def test_second_rejection_requests_business_check_and_recovery_resyncs(self):
        self.session = Session([Response(TIMEOUT), Response(TIMEOUT), Response(TOKENS)])
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.coordinator.async_request_refresh = AsyncMock()
        self.api._retry_at = 0
        await self.jobs[60](object())
        self.coordinator.async_request_refresh.assert_awaited_once()
        self.assertFalse(self.api.exhausted)
        self.entry.async_start_reauth.assert_not_called()
        self.api._retry_at = 0
        await self.jobs[60](object())
        self.assertEqual(self.coordinator.async_request_refresh.await_count, 2)
        self.assertFalse(self.api.session_dead)
        self.assertEqual(self.entry.data["bo_token"], "new-b")
