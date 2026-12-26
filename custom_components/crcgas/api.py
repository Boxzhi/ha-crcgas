"""华润燃气 API封装 - v1.0.8

修复: httpx → aiohttp (HA内置，零外部依赖)
"""

import json
import logging
import time
import asyncio
from datetime import datetime
from typing import Any, Dict, Optional, Callable, Awaitable

import aiohttp

from . import auth_diag
from .const import (
    API_DO_REFRESH_TOKEN,
    API_GET_BINDING_CONS,
    API_GET_BILL_DETAIL,
    API_GET_BO_TOKEN,
    API_GET_GAS_BILL_LIST,
    API_GET_GAS_BILL_LIST_4_CHART,
    API_GET_LOGIN_INFO,
    API_QUERY_ARREARS,
    API_QUERY_PAY_HISTORY,
    BASE_URL,
)

_LOGGER = logging.getLogger(__name__)


class SessionTimeoutError(Exception):
    """会话超时/Token失效异常"""
    pass


class TransportError(Exception):
    """HTTP or network transport failure."""


class ApiResponseError(Exception):
    """Server returned an invalid or unsuccessful response."""


class HuarunGasApi:
    """华润燃气 API客户端 - 使用 aiohttp（HA内置）"""

    def __init__(
        self,
        refresh_token: str,
        bo_token: str,
        wx_code: str,
        on_token_refresh: Optional[Callable[[str, str, str], Awaitable[None]]] = None,
        session=None,  # 外部注入aiohttp session（从HA获取）
    ):
        self.refresh_token = refresh_token
        self.bo_token = bo_token
        self.wx_code = wx_code
        self._on_token_refresh = on_token_refresh
        self._session = session  # aiohttp.ClientSession
        # All cloud I/O using these rotating credentials shares one lock.
        self._auth_lock = asyncio.Lock()
        self._generation = 0
        self._refresh_attempt = 0
        self._refresh_error = None
        self._refresh_result = {}
        self._last_recovery = float("-inf")
        self._retry_at = 0.0
        self._failures = 0
        self._rejections = 0
        self._last_warning = float("-inf")
        self._diag = {}
        self._last_signature = None
        self._exhausted = False

    def _mark_session_alive(self):
        # A working business call disproves expiry, but not a refresh failure.
        self._rejections = 0

    def get_token_remaining_seconds(self, token=None):
        return auth_diag.timing(token or self.bo_token)["left_s"]

    def is_token_expiring_soon(self, threshold_seconds=300):
        return any(left is not None and left < threshold_seconds
                   for left in (self.get_token_remaining_seconds(),
                                self.get_token_remaining_seconds(self.refresh_token)))

    @property
    def exhausted(self):
        """Only a new config entry instance can resume a rejected, expired pair."""
        return self._exhausted

    def refresh_due(self, threshold_seconds):
        if self.exhausted:
            return False
        if self._failures:
            return time.monotonic() >= self._retry_at
        return self.is_token_expiring_soon(threshold_seconds)

    @staticmethod
    def _is_session_timeout(data: Dict[str, Any]) -> bool:
        """
        检测华润API的特殊错误格式。
        
        华润API的错误响应：
          {"success": true, "msg": "会话超时", "statusCode": "SESSION_TIMEOUT", "dataResult": "2048458744932626432"}
        
        成功响应：
          {"success": true, "msg": "操作成功", "dataResult": {dict or list}}
        """
        msg = str(data.get("msg") or "")
        status_code = data.get("statusCode", "")
        return "会话超时" in msg or str(status_code).strip().upper() == "SESSION_TIMEOUT"

    def _get_headers(self) -> dict:
        """获取请求头（动态更新token）"""
        return {
            "Content-Type": "application/json;charset=UTF-8",
            "refresh-token": self.refresh_token,
            "bo-token": self.bo_token,
            "wxCode": self.wx_code,
            # 微信小程序必需请求头
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 "
                "Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI"
            ),
            "xweb_xhr": "1",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Referer": "https://servicewechat.com/wx34991921b0f92df7/46/page-frame.html",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }

    @property
    def session_dead(self):
        """Use the normal two-rejection rule unless both expiries are confirmed."""
        return self.exhausted or self._rejections >= 2

    async def _exchange(self, method, endpoint, **kwargs):
        """Single HTTP exchange. Caller owns the credential lock."""
        if self.exhausted:
            raise ApiResponseError("Waiting for reauthentication")
        url = f"{BASE_URL}{endpoint}"
        try:
            async with self._session.request(
                method, url, headers=self._get_headers(),
                timeout=aiohttp.ClientTimeout(total=30), **kwargs,
            ) as response:
                if endpoint == API_DO_REFRESH_TOKEN:
                    self._diag.update(auth_diag.response_info(response))
                if response.status != 200:
                    raise TransportError(f"HTTP {response.status}: {endpoint}")
                try:
                    data = await response.json()
                except (ValueError, aiohttp.ContentTypeError) as exc:
                    raise ApiResponseError(f"Invalid JSON: {endpoint}") from exc
        except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
            raise TransportError(f"{type(exc).__name__}: {endpoint}") from exc
        if endpoint == API_DO_REFRESH_TOKEN:
            self._diag.update(auth_diag.body_info(data))
        if not isinstance(data, dict):
            raise ApiResponseError(f"Invalid response: {endpoint}")
        if self._is_session_timeout(data):
            raise SessionTimeoutError(f"SESSION_TIMEOUT: {endpoint}")
        if "系统繁忙" in str(data.get("msg") or ""):
            raise ApiResponseError(f"Server busy: {endpoint}")
        return data

    async def _request(self, method, endpoint, **kwargs):
        """Keep refresh and business exchanges mutually exclusive.
        
        Retry a read-only business query once, only after credential rotation.
        Recovery refresh attempts are globally throttled per API instance.
        """
        async with self._auth_lock:
            generation = self._generation
            try:
                data = await self._exchange(method, endpoint, **kwargs)
            except SessionTimeoutError:
                pass
            else:
                if data.get("success") is True:
                    self._mark_session_alive()
                return data

        # Release the lock so an already queued refresh can complete first.
        async with self._auth_lock:
            if self._generation == generation and time.monotonic() - self._last_recovery >= 60:
                self._last_recovery = time.monotonic()
                try:
                    await self._refresh_locked("recovery")
                except (SessionTimeoutError, TransportError, ApiResponseError) as exc:
                    _LOGGER.debug("认证恢复未完成: %s", type(exc).__name__)
            if self._generation == generation:
                raise SessionTimeoutError(f"SESSION_TIMEOUT: {endpoint}")
            data = await self._exchange(method, endpoint, **kwargs)
            if data.get("success") is True:
                self._mark_session_alive()
            return data

    async def async_refresh_token(self, source="manual") -> Dict[str, Any]:
        """Coalesce overlapping refresh calls, including failed attempts."""
        attempt = self._refresh_attempt
        async with self._auth_lock:
            if attempt != self._refresh_attempt:
                if self._refresh_error is not None:
                    raise self._refresh_error("Previous simultaneous refresh failed")
                return dict(self._refresh_result)
            return await self._refresh_locked(source)

    async def _refresh_locked(self, source):
        if self.exhausted:
            raise ApiResponseError("Waiting for reauthentication")
        if time.monotonic() < self._retry_at:
            raise ApiResponseError("Local refresh backoff")
        self._refresh_error = None
        self._refresh_result = {}
        self._diag = diag = {
            "source": source if source in ("startup", "hourly", "urgent", "recovery", "business") else "manual",
            "bo": auth_diag.timing(self.bo_token),
            "refresh": auth_diag.timing(self.refresh_token),
            "outcome": "cancelled",
        }
        try:
            data = await self._exchange("GET", API_DO_REFRESH_TOKEN)
            if data.get("success") is not True:
                raise ApiResponseError("Token refresh unsuccessful")
            result = data.get("dataResult")
            if not isinstance(result, dict):
                if "dataResult" not in data:
                    diag["outcome"] = "missing_result"
                elif result is None:
                    diag["outcome"] = "null_result"
                else:
                    diag["outcome"] = "unexpected_result"
                raise ApiResponseError("Invalid token refresh response")
            new_rt = result.get("refresh-token") or result.get("refreshToken")
            new_bt = result.get("bo-token") or result.get("boToken")
            new_wx = result.get("wxCode") or result.get("wxcode") or self.wx_code
            if not all(isinstance(value, str) and value for value in (new_rt, new_bt, new_wx)):
                diag["outcome"] = "incomplete_pair" if result else "empty_object"
                raise ApiResponseError("Token refresh response missing credentials")
            changed = (new_rt != self.refresh_token, new_bt != self.bo_token, new_wx != self.wx_code)
            bo_extended = auth_diag.extended(self.bo_token, new_bt)
            rt_extended = auth_diag.extended(self.refresh_token, new_rt)
            diag.update(bo_changed=changed[1], refresh_changed=changed[0], wx_changed=changed[2],
                        bo_extended=bo_extended, refresh_extended=rt_extended,
                        next_bo=auth_diag.timing(new_bt), next_refresh=auth_diag.timing(new_rt))
            if not any(changed):
                diag["outcome"] = "unchanged"
                raise ApiResponseError("Credentials unchanged")
            # Persist even a same-expiry rotation; the previous pair may be revoked.
            if self._on_token_refresh:
                await self._on_token_refresh(new_rt, new_bt, new_wx)
            self._generation += 1
            self.refresh_token, self.bo_token, self.wx_code = new_rt, new_bt, new_wx
            self._mark_session_alive()
            diag["outcome"] = "bo_extended" if bo_extended else "rotated_unverified"
            self._failures = 0
            self._retry_at = 0.0
            self._last_warning = float("-inf")
            self._refresh_result = {"refresh-token": new_rt, "bo-token": new_bt}
            return dict(self._refresh_result)
        except asyncio.CancelledError:
            self._refresh_error = ApiResponseError
            raise
        except (SessionTimeoutError, TransportError, ApiResponseError) as exc:
            self._refresh_error = type(exc)
            if isinstance(exc, SessionTimeoutError):
                self._rejections += 1
                self._exhausted = auth_diag.both_expired(self.bo_token, self.refresh_token)
            else:
                self._rejections = 0
            if diag["outcome"] == "cancelled":
                diag["outcome"] = type(exc).__name__
            raise
        except Exception as exc:
            self._refresh_error = ApiResponseError
            diag["outcome"] = "internal_or_persistence_error"
            raise ApiResponseError("Token refresh or persistence failed") from exc
        finally:
            self._refresh_attempt += 1
            self._finish_refresh(source, diag)

    def _finish_refresh(self, source, diag):
        now = time.monotonic()
        if self.exhausted:
            self._retry_at = float("inf")
            diag.update(terminal=True, retry_s=None, rejected=self._rejections)
        elif self._refresh_error:
            self._failures += 1
            delay = (60, 120, 300, 900)[min(self._failures - 1, 3)]
            if diag["outcome"] == "unchanged" or (
                diag["outcome"] == "null_result" and diag.get("msg_class") == "not_due"
            ):
                delay = 900
            # Retain the final renewal window. Avoid continuing minute retries
            # after BO expiry, but still check when the refresh token expires.
            for token in (self.bo_token, self.refresh_token):
                left = self.get_token_remaining_seconds(token)
                if left:
                    boundary = left if self.session_dead else left - 300
                    delay = min(delay, max(60, boundary))
            self._retry_at = now + delay
            diag.update(retry_s=delay, rejected=self._rejections)

        signature = auth_diag.warning_signature(diag)
        near_expiry = any(
            info["left_s"] is not None and 0 < info["left_s"] <= 300
            for info in (diag["bo"], diag["refresh"])
        )
        # Default HA logs filter INFO. Preserve transitions, the last five
        # minutes, and both independent rejections without repeating stale errors.
        warn = (source == "startup" or near_expiry or signature != self._last_signature
                or self._rejections in (1, 2)
                or (self._refresh_error and now - self._last_warning >= 1800))
        self._last_signature = signature
        if warn:
            self._last_warning = now
        _LOGGER.log(logging.WARNING if warn else logging.INFO,
                    "CRC GAS 续期诊断 %s", json.dumps(diag, ensure_ascii=False))

    async def async_get_login_info(self) -> Dict[str, Any]:
        """获取登录信息"""
        return await self._request("GET", API_GET_LOGIN_INFO)

    async def async_get_binding_cons(self) -> Dict[str, Any]:
        """获取绑定的用户信息"""
        return await self._request("GET", API_GET_BINDING_CONS)

    async def async_get_gas_bill_list(self, cons_no: str, page: int = 1, page_num: int = 6) -> Dict[str, Any]:
        """获取账单列表"""
        params = {"consNo": cons_no, "page": page, "pageNum": page_num}
        return await self._request("GET", API_GET_GAS_BILL_LIST, params=params)

    async def async_get_bill_detail(self, cons_no: str, bill_ym: str, application_no: str) -> Dict[str, Any]:
        """获取账单详情 - 参数: billYm + consNo + applicationNo"""
        params = {"consNo": cons_no, "billYm": bill_ym, "applicationNo": application_no}
        return await self._request("GET", API_GET_BILL_DETAIL, params=params)

    async def async_get_gas_bill_list4chart(self, cons_no: str) -> Dict[str, Any]:
        """获取月度用气量图表数据"""
        params = {"consNo": cons_no}
        return await self._request("GET", API_GET_GAS_BILL_LIST_4_CHART, params=params)

    async def async_query_arrears(self, cons_no: str) -> Dict[str, Any]:
        """查询欠费 - POST请求，JSON body"""
        order_time = datetime.now().strftime("%Y%m%d%H%M%S")
        payload = {
            "busiType": 1,
            "consNo": cons_no,
            "orderTime": order_time,
            "onlyQuery": 1
        }
        return await self._request("POST", API_QUERY_ARREARS, json=payload)

    async def async_get_bo_token(self) -> Dict[str, Any]:
        """获取 BO Token"""
        return await self._request("GET", API_GET_BO_TOKEN)

    async def async_query_pay_history(self, cons_no: str, page: int = 1, page_num: int = 6, start_ym: str = "2000-01", end_ym: str = "2100-12") -> Dict[str, Any]:
        """查询缴费历史"""
        params = {"consNo": cons_no, "page": page, "pageNum": page_num, "startYm": start_ym, "endYm": end_ym}
        return await self._request("GET", API_QUERY_PAY_HISTORY, params=params)
