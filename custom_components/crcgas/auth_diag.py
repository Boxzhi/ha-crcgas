"""Allowlisted refresh metadata only. Never copy server text or credentials."""
import base64
import json
import re
import time

FIELDS = ("bo-token", "boToken", "refresh-token", "refreshToken", "wxCode", "wxcode")
HEADERS = ("bo-token", "refresh-token", "wxcode", "set-cookie", "authorization")


def seconds(value):
    if type(value) not in (int, float) or not 0 < value < 10**13:
        return None
    return value / 1000 if value >= 10**11 else value


def lifetime(token):
    """Unverified timing hints for scheduling only."""
    try:
        _, encoded, _ = token.split(".")
        claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        start = seconds(claims.get("created")) or seconds(claims.get("iat"))
        end = seconds(claims.get("exp"))
        return (round(end - start) if start and end and end >= start else None, end)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None, None


def timing(token):
    total, end = lifetime(token)
    return {"ttl_s": total, "left_s": max(0, int(end - time.time())) if end else None}


def extended(old, new):
    before, after = lifetime(old)[1], lifetime(new)[1]
    return after > before if before and after else None


def response_info(response):
    headers = {key.lower() for key in getattr(response, "headers", {})}
    mime = getattr(response, "content_type", "")
    return {"http": response.status,
            "mime": mime if mime in ("application/json", "text/plain", "text/html") else "other",
            "headers": [key for key in HEADERS if key in headers]}


# Only structured business codes. Never copy arbitrary server messages or keys.
_STATUS = re.compile(r"(?:-?[0-9]{1,6}|[A-Z]{1,3}[0-9]{2,6})")
_STATUS_WORDS = frozenset("""
    BO MP WX USER ACCESS TOKEN SESSION AUTH LOGIN REFRESH REQUEST PARAM PARAMS
    PARAMETER INVALID ERROR FAIL FAILED FAILURE TIMEOUT EXPIRE EXPIRED SUCCESS
    FREQUENT LIMIT BUSY OK NORMAL DENIED SYSTEM SERVICE CODE NO NOT NEED NEEDED
    YET DUE EARLY TOO REQUIRED TIME OUT RATE LIMITED VALID ILLEGAL MISSING
    IS EMPTY OPERATION UNAUTHORIZED FORBIDDEN EXCEPTION REPEAT REPEATED
""".split())
_MESSAGES = (
    ("timeout", ("会话超时", "登录超时", "session timeout")),
    ("not_due", ("无需刷新", "不需要刷新", "尚未过期", "未到刷新", "无需续期", "not expired")),
    ("rate_limit", ("频繁", "限流", "稍后再试", "too many requests")),
    ("busy", ("繁忙", "系统异常", "服务异常", "server busy")),
    ("parameter", ("参数", "parameter")),
    ("auth", ("重新登录", "重新登陆", "未登录", "登录失效", "认证失败", "已过期",
              "无效", "失效", "expired", "invalid token")),
    ("ok", ("操作成功", "请求成功", "刷新成功", "success")),
)


def safe_status(value):
    if value is None:
        return "missing"
    if type(value) is int:
        return str(value) if -999999 <= value <= 999999 else "other"
    if not isinstance(value, str):
        return "other"
    if not value:
        return "empty"
    if value.isascii() and len(value) <= 40 and (_STATUS.fullmatch(value) or
                             all(word in _STATUS_WORDS for word in value.upper().split("_"))):
        return value
    return "other"


def message_class(value):
    if not isinstance(value, str) or not value.strip():
        return "missing"
    message = value[:512].lower()
    return next((kind for kind, terms in _MESSAGES if any(t in message for t in terms)), "other")


def body_info(body):
    if not isinstance(body, dict):
        return {"body": type(body).__name__}
    code = body.get("statusCode")
    result = body.get("dataResult")
    fields = [k for k in FIELDS if k in result] if isinstance(result, dict) else []
    return {
        "success": body.get("success") is True,
        "statusCode": safe_status(code),
        "msg_class": message_class(body.get("msg") or body.get("message")),
        "dataResult": type(result).__name__ if "dataResult" in body else "missing",
        "fields": fields,
        "other_fields": len(result) - len(fields) if isinstance(result, dict) else None,
    }


def both_expired(bo, refresh):
    """Unknown times are not expiry evidence. Require a server rejection too."""
    now = time.time()
    return all(end is not None and end <= now
               for _, end in (lifetime(bo), lifetime(refresh)))


def warning_signature(diag):
    return tuple(diag.get(key) for key in (
        "outcome", "http", "statusCode", "msg_class", "dataResult", "terminal",
    ))
