from __future__ import annotations

import hashlib
import hmac
import logging

from pydantic import SecretStr

from ae_bot.aliexpress.signing import SDK_PARTNER_ID, build_signed_payload, sign_iop_request
from ae_bot.config import Settings
from ae_bot.logging_utils import SecretRedactingFilter


def test_sign_iop_request_top_protocol_matches_sdk_spec() -> None:
    params = {
        "app_key": "dummy_app_key",
        "method": "aliexpress.affiliate.productdetail.get",
        "sign_method": "sha256",
        "timestamp": "1700000000000",
        "format": "json",
        "simplify": "true",
        "v": "2.0",
        "partner_id": SDK_PARTNER_ID,
        "product_ids": "1005001234567890",
        "country": "DZ",
        "target_currency": "USD",
        "target_language": "AR",
        "ignored_none": None,
        "ignored_blank": "   ",
        "sign": "SHOULD_BE_EXCLUDED",
    }
    secret = "dummy_secret_value"

    expected_concat = (
        "app_keydummy_app_key"
        "countryDZ"
        "formatjson"
        "methodaliexpress.affiliate.productdetail.get"
        f"partner_id{SDK_PARTNER_ID}"
        "product_ids1005001234567890"
        "sign_methodsha256"
        "simplifytrue"
        "target_currencyUSD"
        "target_languageAR"
        "timestamp1700000000000"
        "v2.0"
    )
    expected_sign = hmac.new(
        secret.encode("utf-8"),
        expected_concat.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().upper()

    actual = sign_iop_request(params, secret, "aliexpress.affiliate.productdetail.get")
    assert actual == expected_sign
    assert len(actual) == 64
    assert actual == actual.upper()


def test_sign_iop_request_gop_protocol_prefixes_api_path() -> None:
    params = {"app_key": "k1", "code": "abc", "timestamp": "1700000000000"}
    secret = "s1"
    api_path = "/auth/token/create"

    expected_concat = f"{api_path}app_keyk1codeabctimestamp1700000000000"
    expected_sign = hmac.new(
        secret.encode("utf-8"),
        expected_concat.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().upper()

    assert sign_iop_request(params, secret, api_path) == expected_sign


def test_sign_iop_request_handles_booleans_and_utf8() -> None:
    params = {
        "flag_true": True,
        "flag_false": False,
        "keywords": "سماعات بلوتوث",
    }
    secret = "test_secret_utf8"
    expected_concat = "flag_falsefalseflag_truetruekeywordsسماعات بلوتوث"
    expected = hmac.new(
        secret.encode("utf-8"),
        expected_concat.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().upper()

    assert sign_iop_request(params, secret, "aliexpress.affiliate.hotproduct.query") == expected


def test_build_signed_payload_includes_all_top_params_and_valid_sign() -> None:
    payload = build_signed_payload(
        app_key="999999",
        app_secret="fake_app_secret_xyz",
        method="aliexpress.affiliate.link.generate",
        biz_params={
            "source_values": "https://www.aliexpress.com/item/1005001.html",
            "promotion_link_type": 0,
            "tracking_id": "my_track",
            "ship_to_country": "DZ",
            "empty_field": "",
            "none_field": None,
        },
        timestamp_ms=1711111111000,
    )

    assert payload["app_key"] == "999999"
    assert payload["method"] == "aliexpress.affiliate.link.generate"
    assert payload["sign_method"] == "sha256"
    assert payload["timestamp"] == "1711111111000"
    assert payload["format"] == "json"
    assert payload["simplify"] == "true"
    assert payload["v"] == "2.0"
    assert payload["partner_id"] == SDK_PARTNER_ID
    assert payload["promotion_link_type"] == "0"
    assert "empty_field" not in payload
    assert "none_field" not in payload

    recomputed = sign_iop_request(payload, "fake_app_secret_xyz", payload["method"])
    assert payload["sign"] == recomputed


def test_settings_defaults_and_admin_ids_parsing() -> None:
    settings = Settings(
        _env_file=None,
        telegram_bot_token=SecretStr("123456:DUMMY_BOT_TOKEN"),
        aliexpress_app_key="dummy_key",
        aliexpress_app_secret=SecretStr("dummy_secret"),
        ADMIN_USER_IDS="11111, 22222, invalid, , 33333",
    )

    assert settings.default_country == "DZ"
    assert settings.default_currency == "USD"
    assert settings.default_language == "ar"
    assert settings.admin_user_ids == {11111, 22222, 33333}
    assert "{product_id}" in settings.coins_direct_url_template
    assert "{product_id}" in settings.coins_hub_url_template
    assert "{product_id}" in settings.bundle_deals_url_template


def test_secret_redacting_filter_masks_messages_args_and_exceptions() -> None:
    fake_token = "987654321:FAKE_TELEGRAM_TOKEN_XYZ"
    fake_secret = "SUPER_SECRET_ALI_KEY_999"
    fake_sig = "A" * 64

    redactor = SecretRedactingFilter([fake_token, fake_secret])
    formatter = logging.Formatter("%(message)s")

    # 1. Message + %s args
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Calling https://api.telegram.org/bot%s/getMe with %s and sign=%s&app_secret=%s",
        args=(fake_token, fake_secret, fake_sig, "inline_secret_val"),
        exc_info=None,
    )
    assert redactor.filter(record) is True
    rendered = formatter.format(record)
    assert fake_token not in rendered
    assert fake_secret not in rendered
    assert fake_sig not in rendered
    assert "inline_secret_val" not in rendered
    assert "***REDACTED***" in rendered

    # 2. Exception traceback redaction
    try:
        raise RuntimeError(f"Request failed for bot{fake_token} secret={fake_secret}")
    except RuntimeError:
        import sys

        exc_record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=2,
            msg="Unhandled error",
            args=(),
            exc_info=sys.exc_info(),
        )
    assert redactor.filter(exc_record) is True
    exc_rendered = formatter.format(exc_record)
    assert fake_token not in exc_rendered
    assert fake_secret not in exc_rendered
    assert "***REDACTED***" in exc_rendered
