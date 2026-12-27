from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

SDK_PARTNER_ID = "iop-sdk-python-20220609"


def _stringify_param(value: Any) -> str | None:
    """Convert a parameter value to string matching Java IopUtils.areNotEmpty rules."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if not text.strip():
        return None
    return text


def sign_iop_request(params: dict[str, Any], app_secret: str, api_name: str) -> str:
    """Compute AliExpress TOP/GOP HMAC-SHA256 signature (uppercase hex).

    Rules verified against both Java SDK (TopExecutor/IopUtils) and Python SDK (iop/base.py):
    - Exclude 'sign', None, and empty/whitespace-only keys or values.
    - Sort remaining parameter keys lexicographically.
    - Prefix `api_name` ONLY when '/' is in `api_name` (GOP/REST style);
      TOP methods (e.g. 'aliexpress.affiliate.productdetail.get') use an empty prefix.
    - Concatenate raw unencoded key+value pairs and sign UTF-8 bytes with HMAC-SHA256.
    """
    filtered: dict[str, str] = {}
    for key, raw_value in params.items():
        if key == "sign" or not key or not str(key).strip():
            continue
        str_value = _stringify_param(raw_value)
        if str_value is not None:
            filtered[str(key)] = str_value

    prefix = api_name if "/" in api_name else ""
    concatenated = prefix + "".join(f"{k}{filtered[k]}" for k in sorted(filtered))

    digest = hmac.new(
        app_secret.encode("utf-8"),
        concatenated.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest.upper()


def build_signed_payload(
    app_key: str,
    app_secret: str,
    method: str,
    biz_params: dict[str, Any],
    timestamp_ms: int | None = None,
) -> dict[str, str]:
    """Build complete form payload for AliExpress TOP /sync endpoint with HMAC-SHA256 sign."""
    ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)

    payload: dict[str, str] = {
        "app_key": str(app_key),
        "method": str(method),
        "sign_method": "sha256",
        "timestamp": str(ms),
        "format": "json",
        "simplify": "true",
        "v": "2.0",
        "partner_id": SDK_PARTNER_ID,
    }

    for key, raw_value in biz_params.items():
        if key == "sign" or not key or not str(key).strip():
            continue
        str_value = _stringify_param(raw_value)
        if str_value is not None:
            payload[str(key)] = str_value

    payload["sign"] = sign_iop_request(payload, app_secret, method)
    return payload
