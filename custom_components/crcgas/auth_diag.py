"""Allowlisted refresh metadata only. Never copy server text or credentials."""
import base64
import json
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


def body_info(body):
    if not isinstance(body, dict):
        return {"body": type(body).__name__}
    code = body.get("statusCode")
    result = body.get("dataResult")
    fields = [k for k in FIELDS if k in result] if isinstance(result, dict) else []
    return {
        "success": body.get("success") is True,
        "statusCode": str(code) if str(code) in ("200", "401", "403", "SUCCESS", "SESSION_TIMEOUT")
        else ("other" if code is not None else "missing"),
        "dataResult": type(result).__name__ if "dataResult" in body else "missing",
        "fields": fields,
        "other_fields": len(result) - len(fields) if isinstance(result, dict) else None,
    }
