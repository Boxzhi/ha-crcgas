"""华润燃气 Home Assistant 集成"""
import logging

from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .api import HuarunGasApi
from .const import (
    CONF_BO_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_WX_CODE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
    TOKEN_EXPIRE_THRESHOLD,
    TOKEN_REFRESH_INTERVAL,
)
from . import sensor  # noqa: F401  # 预导入避免 Event Loop 阻塞
from .payment_websocket import websocket_payment_history
from .payment_storage import PaymentHistory
from .snapshot_storage import LiveSnapshotStore
from .const import CONF_CONS_NO

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _LOGGER.info(f"设置华润燃气集成: {entry.title}")
    hass.data.setdefault(DOMAIN, {})
    if not hass.data[DOMAIN].get("payment_ws_registered"):
        websocket_api.async_register_command(hass, websocket_payment_history)
        hass.data[DOMAIN]["payment_ws_registered"] = True
    hass.data[DOMAIN][entry.entry_id] = dict(entry.data)

    # ========== 独立 Token 刷新定时器 ==========
    # 创建 API 实例用于定时刷新 Token（与 sensor.py 中的是同一个引用，在 sensor setup 后共享）
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN, "")
    bo_token = entry.data.get(CONF_BO_TOKEN, "")
    wx_code = entry.data.get(CONF_WX_CODE, "")

    api_key = f"{entry.entry_id}_api"

    def current():
        # A request may finish while the entry is being reconfigured or unloaded.
        return (hass.data[DOMAIN].get(api_key) is api
                and entry.data.get(CONF_BO_TOKEN, "") == api.bo_token
                and entry.data.get(CONF_REFRESH_TOKEN, "") == api.refresh_token
                and entry.data.get(CONF_WX_CODE, "") == api.wx_code)

    async def on_token_refresh(new_refresh_token: str, new_bo_token: str, new_wx_code: str):
        """Token刷新后持久化到 config_entry"""
        if not current():
            raise RuntimeError("Discarded obsolete refresh")
        _LOGGER.info("独立定时器: 保存新Token到config_entry")
        new_data = {**entry.data}
        new_data[CONF_REFRESH_TOKEN] = new_refresh_token
        new_data[CONF_BO_TOKEN] = new_bo_token
        new_data[CONF_WX_CODE] = new_wx_code
        hass.config_entries.async_update_entry(entry, data=new_data)

    session = async_get_clientsession(hass)
    api = HuarunGasApi(refresh_token, bo_token, wx_code, on_token_refresh, session=session)

    # 存储到 hass.data，供 sensor.py 复用
    hass.data[DOMAIN][api_key] = api

    async def _refresh(source):
        if not current() or api.exhausted:
            return
        was_dead = api.session_dead
        recovered = False
        try:
            await api.async_refresh_token(source)
            recovered = was_dead and not api.session_dead
        except Exception as exc:
            _LOGGER.debug("续期未完成 %s", type(exc).__name__)

        # Never request a coordinator update inside the credential lock.
        # Startup has its own initial update. The coordinator owns HA reauth.
        if source == "startup" or not current():
            return
        coordinator = hass.data[DOMAIN].get(f"{entry.entry_id}_coordinator")
        newly_rejected = api.session_dead and not was_dead
        if coordinator is not None and (api.exhausted or newly_rejected or recovered):
            await coordinator.async_request_refresh()

    async def _async_refresh_token_hourly(now=None):
        await _refresh("startup" if now is None else "hourly")

    async def _async_refresh_token_urgent(now=None):
        if api.refresh_due(int(TOKEN_EXPIRE_THRESHOLD.total_seconds())):
            await _refresh("urgent")

    # Complete the first credential attempt before any platform can query.
    # A transient refresh failure must not prevent using still-valid credentials.
    await _async_refresh_token_hourly()

    cancel_timer_hourly = async_track_time_interval(
        hass,
        _async_refresh_token_hourly,
        TOKEN_REFRESH_INTERVAL,
    )
    cancel_timer_urgent = async_track_time_interval(
        hass,
        _async_refresh_token_urgent,
        timedelta(minutes=1),
    )
    hass.data[DOMAIN][f"{entry.entry_id}_token_timer_cancel"] = cancel_timer_hourly
    hass.data[DOMAIN][f"{entry.entry_id}_token_timer_urgent_cancel"] = cancel_timer_urgent
    _LOGGER.info(f"独立Token刷新定时器已启动，整点刷新间隔: {TOKEN_REFRESH_INTERVAL}，紧急检查间隔: 1分钟")

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _LOGGER.info(f"卸载华润燃气集成: {entry.title}")

    # 取消独立 Token 刷新定时器
    cancel_timer_hourly = hass.data[DOMAIN].pop(f"{entry.entry_id}_token_timer_cancel", None)
    if cancel_timer_hourly:
        cancel_timer_hourly()
        _LOGGER.info("独立Token刷新定时器[整点]已取消")
    cancel_timer_urgent = hass.data[DOMAIN].pop(f"{entry.entry_id}_token_timer_urgent_cancel", None)
    if cancel_timer_urgent:
        cancel_timer_urgent()
        _LOGGER.info("独立Token刷新定时器[紧急]已取消")

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        hass.data[DOMAIN].pop(f"{entry.entry_id}_coordinator", None)
        hass.data[DOMAIN].pop(f"{entry.entry_id}_api", None)
        hass.data[DOMAIN].pop(f"{entry.entry_id}_payment_cache", None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the private payment snapshot when the gas account is deleted."""
    await PaymentHistory(hass, entry.entry_id, entry.data.get(CONF_CONS_NO, "")).async_remove()
    await LiveSnapshotStore(hass, entry.entry_id, entry.data.get(CONF_CONS_NO, "")).async_remove()
