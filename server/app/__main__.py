"""Entry-point: ``python -m app`` / ``uvicorn app.main:app`` / ``asgw`` console script."""

from __future__ import annotations

import logging
import os
import re
import sys

import uvicorn

from .main import create_app

# ``ws://host/ws/agent?token=<secret>&x=1`` → ``token=***``
_TOKEN_PATTERN = re.compile(r"(token=)([^&\s\"']+)")
# Telegram bot API URLs embed the bot token in the *path*, so httpx's INFO log
# line would leak it: ``.../bot123456:AAH-xyz/sendMessage`` → ``bot***/…``.
_TELEGRAM_PATTERN = re.compile(r"(bot)(\d{5,}:[A-Za-z0-9_-]{10,})")
# Generic ``Bearer <secret>`` / ``password=…`` / ``secret=…`` leaks.
_AUTH_PATTERN = re.compile(r"(?i)\b(bearer\s+|password=|secret=|api[_-]?key=)([^\s&\"',]{6,})")


def redact_tokens(message: str) -> str:
    message = _TOKEN_PATTERN.sub(r"\1***", message)
    message = _TELEGRAM_PATTERN.sub(r"\1***", message)
    message = _AUTH_PATTERN.sub(r"\1***", message)
    return message


class _RedactFilter(logging.Filter):
    """Scrub secrets out of log records (uvicorn access log, httpx, errors)."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - stdlib API
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            return True
        clean = redact_tokens(message)
        if clean != message:
            record.msg = clean
            record.args = ()
        return True


# Every third-party logger that can echo a URL or header carrying a secret.
REDACTED_LOGGERS = (
    "uvicorn",
    "uvicorn.access",
    "uvicorn.error",
    # httpx logs "HTTP Request: POST https://api.telegram.org/bot<token>/… 200 OK"
    "httpx",
    "httpcore",
    "asgw.notify",
)


def install_token_redaction() -> None:
    flt = _RedactFilter()
    for name in REDACTED_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactFilter) for f in logger.filters):
            logger.addFilter(flt)


def _configure_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    install_token_redaction()
    # httpx logs every outbound request URL at INFO. Even with the redaction
    # filter above, dropping it to WARNING keeps bot tokens / webhook URLs out
    # of the log entirely (the notifier already records per-channel status).
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main() -> None:
    _configure_logging()
    app = create_app()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", os.environ.get("GATEWAY_PORT", "8787")))
    # Only trust X-Forwarded-* from the reverse proxy(ies) you actually run.
    # "*" let any client spoof its IP (and thus dodge the login throttle).
    trusted_proxies = os.environ.get("GATEWAY_TRUSTED_PROXIES", "127.0.0.1")
    log = logging.getLogger("asgw")
    log.info("listening on http://%s:%s  (WebUI)  — agent: ws://%s:%s/ws/agent", host, port, host, port)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=os.environ.get("UVICORN_LOG_LEVEL", "info"),
        proxy_headers=True,
        forwarded_allow_ips=trusted_proxies,
        # Detect half-open sockets in 20–40 s instead of ~85 s (a locked phone
        # would otherwise look "online" long after the link died).
        ws_ping_interval=20.0,
        ws_ping_timeout=20.0,
    )


if __name__ == "__main__":
    sys.exit(main())
