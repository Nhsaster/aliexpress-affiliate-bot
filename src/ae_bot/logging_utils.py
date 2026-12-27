from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

from ae_bot.config import Settings

_REDACTED = "***REDACTED***"

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_SIGN_PARAM_RE = re.compile(r"(sign=)[A-Fa-f0-9]{32,}")
_APP_SECRET_PARAM_RE = re.compile(r"(app_secret=)[^&\s'\"]+")


class SecretRedactingFilter(logging.Filter):
    """Logging filter that masks known secret values and sensitive URL/query patterns."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        cleaned = {s.strip() for s in secrets if s and s.strip()}
        self._secrets: list[str] = sorted(cleaned, key=len, reverse=True)
        self._exc_formatter = logging.Formatter()

    def redact_text(self, text: str) -> str:
        result = text
        for secret in self._secrets:
            if secret in result:
                result = result.replace(secret, _REDACTED)
        result = _BOT_TOKEN_RE.sub(f"bot{_REDACTED}", result)
        result = _SIGN_PARAM_RE.sub(rf"\1{_REDACTED}", result)
        result = _APP_SECRET_PARAM_RE.sub(rf"\1{_REDACTED}", result)
        return result

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, tuple):
            return tuple(self._redact_value(item) for item in value)
        if isinstance(value, list):
            return [self._redact_value(item) for item in value]
        if isinstance(value, dict):
            return {k: self._redact_value(v) for k, v in value.items()}
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = self.redact_text(rendered)
            record.args = None
        except Exception:
            if isinstance(record.msg, str):
                record.msg = self.redact_text(record.msg)
            elif record.msg is not None:
                record.msg = self.redact_text(str(record.msg))
            if record.args:
                record.args = self._redact_value(record.args)

        if record.exc_info:
            formatted = self._exc_formatter.formatException(record.exc_info)
            record.exc_text = self.redact_text(formatted)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.redact_text(record.exc_text)

        return True


def setup_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    secrets = [
        settings.telegram_bot_token.get_secret_value(),
        settings.aliexpress_app_secret.get_secret_value(),
        settings.enrichment_api_key.get_secret_value(),
        settings.rapidapi_key.get_secret_value(),
    ]
    redactor = SecretRedactingFilter(secrets)

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    )
    handler.addFilter(redactor)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(level)
    root_logger.addHandler(handler)
    root_logger.addFilter(redactor)

    if level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
