from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from .settings import LOG_PATH, Config

logger = logging.getLogger("tayson_mail")

def configure_logging() -> None:
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    if sys.stdout is not None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

def _safe_error(error: Exception, config: Config | None = None) -> str:
    message = str(error).replace("\r", " ").replace("\n", " ")
    secrets = {
        os.getenv("GEMINI_API_KEY", ""),
        os.getenv("GMAIL_APP_PASSWORD", ""),
        os.getenv("TELEGRAM_TOKEN", ""),
        os.getenv("GOOGLE_MAPS_API_KEY", ""),
        os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", ""),
        os.getenv("GOOGLE_OAUTH_REFRESH_TOKEN", ""),
    }
    if config is not None:
        secrets.update(
            {config.gemini_api_key, config.gmail_app_password, config.telegram_token}
        )
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[скрыто]")
    return f"{type(error).__name__}: {message[:160]}"
