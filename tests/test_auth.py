"""API concurrency regressions without HA or real network credentials."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "custom_components/crcgas"
PKG = "_crcgas_auth_test"
pkg = types.ModuleType(PKG)
pkg.__path__ = [str(ROOT)]
const = types.ModuleType(PKG + ".const")
names = ("DO_REFRESH_TOKEN", "GET_BINDING_CONS", "GET_BILL_DETAIL",
         "GET_BO_TOKEN", "GET_GAS_BILL_LIST", "GET_GAS_BILL_LIST_4_CHART",
         "GET_LOGIN_INFO", "QUERY_ARREARS", "QUERY_PAY_HISTORY")
for name in names:
    setattr(const, "API_" + name, "/" + name)
const.BASE_URL = "https://example.invalid"
fake_aiohttp = types.ModuleType("aiohttp")
fake_aiohttp.ClientError = type("ClientError", (Exception,), {})
fake_aiohttp.ContentTypeError = type("ContentTypeError", (fake_aiohttp.ClientError,), {})
fake_aiohttp.ClientTimeout = lambda **kw: kw
with patch.dict(sys.modules, {PKG: pkg, PKG + ".const": const, "aiohttp": fake_aiohttp}):
    from _crcgas_auth_test import api, health


def success(data):
    return {"success": True, "dataResult": data}


TIMEOUT = {"success": True, "msg": "会话超时", "statusCode": "SESSION_TIMEOUT"}
TOKENS = success({"refreshToken": "new-r", "boToken": "new-b", "wxCode": "new-w"})


class Response:
    status = 200
    def __init__(self, data, gate=None):
        self.data, self.gate = data, gate
    async def __aenter__(self):
        if self.gate:
            await self.gate.wait()
        return self
    async def __aexit__(self, *args):
        return False
    async def json(self):
        return self.data


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
    def request(self, method, url, **kwargs):
        self.calls.append((url.rsplit("/", 1)[-1], dict(kwargs["headers"])))
        return self.responses.pop(0)


class AuthTests(unittest.IsolatedAsyncioTestCase):
    def make(self, responses, callback=None):
        session = Session(responses)
        return api.HuarunGasApi("old-r", "old-b", "old-w", callback, session), session

    async def test_refresh_blocks_business_and_coalesces(self):
        gate = asyncio.Event()
        saved = []
        async def persist(*tokens):
            saved.append(tokens)
        client, session = self.make([Response(TOKENS, gate), Response(success({"totalBal":108.88,"totalAmt":0}))], persist)
        first = asyncio.create_task(client.async_refresh_token())
        await asyncio.sleep(0)
        second = asyncio.create_task(client.async_refresh_token())
        balance = asyncio.create_task(client.async_query_arrears("test"))
        await asyncio.sleep(0)
        self.assertEqual(len(session.calls), 1)
        gate.set()
        await asyncio.gather(first, second, balance)
        self.assertEqual([c[0] for c in session.calls], ["DO_REFRESH_TOKEN","QUERY_ARREARS"])
        self.assertEqual(session.calls[1][1]["wxCode"], "new-w")
        self.assertEqual(saved, [("new-r","new-b","new-w")])

    async def test_session_timeout_recovers_and_retries_once(self):
        client, session = self.make([Response(TIMEOUT), Response(TOKENS),
                                     Response(success({"totalBal":108.88,"totalAmt":0}))])
        result = await client.async_query_arrears("test")
        self.assertEqual(result["dataResult"]["totalBal"], 108.88)
        self.assertEqual([c[0] for c in session.calls], ["QUERY_ARREARS","DO_REFRESH_TOKEN","QUERY_ARREARS"])
        self.assertEqual(session.calls[-1][1]["bo-token"], "new-b")

    async def test_queued_refresh_after_business_timeout(self):
        gate = asyncio.Event()
        client, session = self.make([Response(TIMEOUT, gate), Response(TOKENS), Response(success({}))])
        business = asyncio.create_task(client.async_get_binding_cons())
        await asyncio.sleep(0)
        rotate = asyncio.create_task(client.async_refresh_token())
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(business, rotate)
        self.assertEqual(len(session.calls), 3)

    async def test_two_server_rejections_not_local_skips(self):
        client, session = self.make([Response(TIMEOUT), Response(TIMEOUT), Response(TIMEOUT),
                                     Response(TIMEOUT), Response(success({}))])
        with self.assertRaises(api.SessionTimeoutError):
            await client.async_query_arrears("test")
        self.assertFalse(client.session_dead)
        with self.assertRaises(api.ApiResponseError):
            await client.async_refresh_token()
        self.assertEqual(len(session.calls), 2)
        with self.assertRaises(api.SessionTimeoutError):
            await client.async_get_binding_cons()
        self.assertEqual(len(session.calls), 3)
        self.assertFalse(client.session_dead)
        client._retry_at = 0
        with self.assertRaises(api.SessionTimeoutError):
            await client.async_refresh_token()
        self.assertTrue(client.session_dead)
        await client.async_get_binding_cons()
        self.assertFalse(client.session_dead)
        self.assertEqual(len(session.calls), 5)

    async def test_recovery_after_first_retry(self):
        client, session = self.make([Response(TIMEOUT), Response(TOKENS)])
        with patch.object(api, "time") as clock:
            clock.monotonic.return_value = 100
            with self.assertRaises(api.SessionTimeoutError):
                await client.async_refresh_token()
            clock.monotonic.return_value = 159
            self.assertFalse(client.refresh_due(300))
            clock.monotonic.return_value = 160
            self.assertTrue(client.refresh_due(300))
            await client.async_refresh_token("urgent")
            self.assertFalse(client.refresh_due(300))
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(client.wx_code, "new-w")

    async def test_redaction_and_malformed_results(self):
        for result in (None, "secret", True, ["secret"], {"secret": "secret"}):
            response = Response(dict(success(result), statusCode="secret", msg="secret"))
            response.headers = {"Bo-Token":"secret", "secret":"secret"}
            client, _ = self.make([response])
            with self.assertLogs(api._LOGGER, level="WARNING") as logs:
                with self.assertRaises(api.ApiResponseError):
                    await client.async_refresh_token("startup")
            self.assertNotIn("secret", str(logs.output))
            self.assertIn("bo-token", str(logs.output))
            self.assertEqual(client._diag["dataResult"], type(result).__name__)
            self.assertFalse(client.session_dead)
            self.assertEqual(client.bo_token, "old-b")

    async def test_unchanged_pair_is_not_renewal(self):
        client, _ = self.make([Response(success({"bo-token":"old-b","refresh-token":"old-r"}))])
        with self.assertRaises(api.ApiResponseError):
            await client.async_refresh_token()
        self.assertEqual(client._diag["outcome"], "unchanged")
        self.assertEqual(client._generation, 0)

    async def test_timings_and_rotation(self):
        import base64, json
        def token(end):
            data = json.dumps({"created":1700000000321, "exp":end}).encode()
            return "dummy." + base64.urlsafe_b64encode(data).decode().rstrip("=") + ".test"
        old, new = token(1700010800), token(1700016200)
        self.assertEqual(api.auth_diag.lifetime(old)[0], 10800)
        self.assertEqual(api.auth_diag.lifetime(new)[0], 16200)
        client, _ = self.make([Response(success({"bo-token":new, "refresh-token":new}))])
        client.bo_token, client.refresh_token = old, new
        with patch.object(api.auth_diag.time, "time", return_value=1700010700):
            self.assertTrue(client.refresh_due(300))
            await client.async_refresh_token()
            self.assertFalse(client.refresh_due(300))
        self.assertTrue(client._diag["bo_extended"])
        self.assertFalse(client._diag["refresh_extended"])

    async def test_backoff_does_not_skip_expiry_window(self):
        for remaining, expected in ((420, 120), (240, 60), (0, 900)):
            client, _ = self.make([Response(success(None))])
            client._failures = 3
            with patch.object(client, "get_token_remaining_seconds", side_effect=[3600, remaining]):
                with self.assertRaises(api.ApiResponseError):
                    await client.async_refresh_token()
            self.assertEqual(client._diag["retry_s"], expected)

    async def test_network_error_breaks_rejection_streak(self):
        offline = Response({})
        offline.status = 503
        client, _ = self.make([Response(TIMEOUT), offline, Response(TIMEOUT)])
        for error in (api.SessionTimeoutError, api.TransportError, api.SessionTimeoutError):
            client._retry_at = 0
            with self.assertRaises(error):
                await client.async_refresh_token()
            self.assertFalse(client.session_dead)

    async def test_persistence_failure(self):
        async def fail(*args):
            raise RuntimeError("sensitive")
        client, _ = self.make([Response(TOKENS)], fail)
        with self.assertLogs(api._LOGGER, level="WARNING") as logs:
            with self.assertRaises(api.ApiResponseError):
                await client.async_refresh_token()
        self.assertNotIn("sensitive", str(logs.output))
        self.assertEqual(client._generation, 0)
        self.assertEqual(client._diag["outcome"], "internal_or_persistence_error")

    async def test_result_shape_and_code(self):
        for payload, outcome in [
            ({"success": True}, "missing_result"),
            (success(None), "null_result"), (success({}), "empty_object"),
            (success("text"), "unexpected_result"), (success({"bo-token": "b"}), "incomplete_pair"),
        ]:
            payload.update(statusCode="000000", msg="当前无需刷新，用户 private")
            client, _ = self.make([Response(payload)])
            with self.assertLogs(api._LOGGER, "WARNING") as logs:
                with self.assertRaises(api.ApiResponseError):
                    await client.async_refresh_token()
            self.assertEqual(client._diag["outcome"], outcome)
            self.assertEqual(client._diag["statusCode"], "000000")
            self.assertEqual(client._diag["msg_class"], "not_due")
            self.assertNotIn("private", str(logs.output))
            self.assertFalse(client.exhausted)
            self.assertEqual(client.bo_token, "old-b")

    def test_safe_codes_and_categories(self):
        for code in ("TOKEN_NOT_EXPIRED", "SESSION_TIMEOUT", "E10023", "0000", 401, -1):
            self.assertEqual(api.auth_diag.safe_status(code), str(code))
        for code in ("TOKEN_PRIVATEVALUE", "name@example.com", "a.b.c", "0123456789",
                     "123\nTOKEN", 1234567890123456, True, {"x":"value"}):
            self.assertEqual(api.auth_diag.safe_status(code), "other")
        for msg, expected in [("请求太频繁", "rate_limit"), ("参数错误", "parameter"),
                              ("请重新登录", "auth"), ("操作成功", "ok"), ("unknown", "other")]:
            self.assertEqual(api.auth_diag.message_class(msg), expected)

    async def test_double_expiry_terminal_only_after_server_timeout(self):
        client, session = self.make([Response(success(None)), Response(TIMEOUT)])
        with patch.object(api.auth_diag, "lifetime", return_value=(10800, 1)):
            with self.assertRaises(api.ApiResponseError):
                await client.async_refresh_token("startup")
            self.assertFalse(client.exhausted)
            client._retry_at = 0
            with self.assertRaises(api.SessionTimeoutError):
                await client.async_refresh_token("urgent")
        self.assertTrue(client.session_dead)
        self.assertTrue(client.exhausted)
        self.assertIsNone(client._diag["retry_s"])
        self.assertFalse(client.refresh_due(300))
        for source in ("hourly", "urgent", "business", "manual"):
            with self.assertRaises(api.ApiResponseError):
                await client.async_refresh_token(source)
        with self.assertRaises(api.ApiResponseError):
            await client.async_get_binding_cons()
        self.assertEqual(len(session.calls), 2)

    async def test_partial_or_unknown_expiry_not_terminal(self):
        for exp in (None, 2000, 1000.01):
            client, _ = self.make([Response(TIMEOUT)])
            def lifetime(token):
                return (None, 1 if token == "old-b" else exp)
            with patch.object(api.auth_diag.time, "time", return_value=1000), \
                    patch.object(api.auth_diag, "lifetime", lifetime):
                with self.assertRaises(api.SessionTimeoutError):
                    await client.async_refresh_token()
            self.assertFalse(client.exhausted)
            self.assertFalse(client.session_dead)

    async def test_warning_visibility_across_expiry(self):
        client, _ = self.make([Response(success(None)) for _ in range(4)]
                              + [Response(TIMEOUT), Response(TIMEOUT), Response(TOKENS)])
        with self.assertLogs(api._LOGGER, "WARNING") as logs:
            for left in (310, 305, 190, 70, 0, 0):
                client._retry_at = 0
                with patch.object(client, "get_token_remaining_seconds", return_value=left), \
                     patch.object(api.auth_diag, "timing", return_value={"left_s": left}):
                    with self.assertRaises((api.ApiResponseError, api.SessionTimeoutError)):
                        await client.async_refresh_token("urgent")
            client._retry_at = 0
            await client.async_refresh_token("urgent")
        # Only the duplicate outside the 5-minute window is throttled.
        self.assertEqual(len(logs.output), 6)
        self.assertNotIn('"left_s": 305', str(logs.output))
        for key in ('"left_s": 190', '"left_s": 70', '"rejected": 1',
                    '"rejected": 2', 'rotated_unverified'):
            self.assertIn(key, str(logs.output))

    async def test_busy_is_not_auth(self):
        client, session = self.make([Response({"success":True,"msg":"系统繁忙","dataResult":"123456789012345"})])
        with self.assertRaises(api.ApiResponseError):
            await client.async_query_arrears("test")
        self.assertFalse(client.session_dead)
        self.assertEqual(len(session.calls), 1)

    async def test_same_credentials_no_retry(self):
        client, session = self.make([Response(TIMEOUT), Response(success({"refreshToken":"old-r","boToken":"old-b"}))])
        with self.assertRaises(api.SessionTimeoutError):
            await client.async_get_binding_cons()
        self.assertEqual(len(session.calls), 2)

    async def test_retry_does_not_loop(self):
        client, session = self.make([Response(TIMEOUT), Response(TOKENS), Response(TIMEOUT)])
        with self.assertRaises(api.SessionTimeoutError):
            await client.async_get_binding_cons()
        self.assertEqual(len(session.calls), 3)

    async def test_overlapping_failed_refresh_coalesces(self):
        gate = asyncio.Event()
        client, session = self.make([Response(TIMEOUT, gate)])
        first = asyncio.create_task(client.async_refresh_token())
        await asyncio.sleep(0)
        second = asyncio.create_task(client.async_refresh_token())
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertTrue(all(isinstance(e, api.SessionTimeoutError) for e in results))
        self.assertEqual(len(session.calls), 1)


class HealthTests(unittest.TestCase):
    def test_balance_missing_and_real_zero(self):
        b = health.BalanceSnapshot()
        self.assertFalse(b.update(success({})))
        self.assertIsNone(b.values["account_balance"])
        self.assertTrue(b.update(success({"totalBal":"108.88","totalAmt":"0.00"})))
        self.assertFalse(b.update({"success":False,"dataResult":{"totalBal":0,"totalAmt":1}}))
        self.assertEqual(b.values, {"account_balance":108.88,"arrears":0.0})
        self.assertFalse(b.update(success({"totalBal":0})))
        self.assertEqual(b.values, {"account_balance":0.0,"arrears":0.0})
        self.assertFalse(b.update(success({"totalBal":"NaN","totalAmt":True})))
        self.assertEqual(b.values, {"account_balance":0.0,"arrears":0.0})

    def test_health_classification(self):
        self.assertEqual(health.integration_status({"balance":"auth","payments":"ok"}, True),"partial_error")
        self.assertEqual(health.integration_status({"balance":"ok","payments":"ok"}),"normal")
        self.assertEqual(health.integration_status({"balance":"auth","bills":"auth"}, True),"token_expired")
        self.assertEqual(health.integration_status({"balance":"auth"}, False),"api_error")
        self.assertEqual(health.integration_status({"balance":"network","bills":"network"}),"network_error")
        self.assertEqual(health.integration_status({"balance":"api","bills":"network"}),"api_error")

    def test_skipped_detail_does_not_mask_auth_or_network(self):
        outcomes = {"balance":"auth","payments":"auth","bills":"auth","chart":"auth","detail":"skipped","binding":"auth"}
        self.assertEqual(health.integration_status(outcomes, True), "token_expired")
        self.assertEqual(health.integration_status({"bills":"network","detail":"skipped"}), "network_error")
        self.assertEqual(health.integration_status({"detail":"skipped"}), "api_error")
        self.assertEqual(health.integration_status({"bills":"api","detail":"api"}), "api_error")

    def test_startup_order_and_persistence_wiring(self):
        init = (ROOT / "__init__.py").read_text()
        self.assertLess(init.index("await _async_refresh_token_hourly()"), init.index("await hass.config_entries.async_forward_entry_setups"))
        self.assertIn("new_data[CONF_WX_CODE] = new_wx_code", init)
        self.assertNotIn("hass.async_create_task(_async_refresh_token_hourly())", init)
        self.assertNotIn("刷新Token原始响应", (ROOT / "api.py").read_text())
