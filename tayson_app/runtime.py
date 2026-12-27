from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from .logging_utils import logger, _safe_error, configure_logging
from .mail import check_mail, send_telegram_notification
from .settings import (
    DEFAULT_MODEL,
    ENV_PATH,
    LOCK_PATH,
    CalendarConfig,
    Config,
    MapsConfig,
    quiet_hours_from_environment,
)
from .telegram_bot import create_telegram_application

class RunLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle: Any = None

    def __enter__(self) -> "RunLock":
        self.handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                if self.handle.read(1) == b"":
                    self.handle.write(b"0")
                    self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError):
            self.handle.close()
            self.handle = None
            raise RuntimeError("Другой экземпляр ассистента уже запущен")
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            finally:
                self.handle.close()

def run_test_notification(config: Config) -> None:
    send_telegram_notification(
        config,
        "Тест: текстовое уведомление работает.",
    )
    logger.info("Тестовое уведомление отправлено")

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Фоновый русскоязычный почтовый ассистент")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="зафиксировать текущую точку отсчёта")
    mode.add_argument("--test", action="store_true", help="проверить текстовое уведомление в Telegram")
    args = parser.parse_args(argv)

    load_dotenv(dotenv_path=ENV_PATH, override=False)
    configure_logging()
    try:
        quiet_hours_start, quiet_hours_end = quiet_hours_from_environment()
        with RunLock(LOCK_PATH):
            if args.test:
                telegram_values = {
                    "TELEGRAM_TOKEN": os.getenv("TELEGRAM_TOKEN"),
                    "TELEGRAM_CHAT_ID": os.getenv("TELEGRAM_CHAT_ID"),
                }
                missing = [name for name, value in telegram_values.items() if not value]
                if missing:
                    raise ValueError("Не заданы обязательные переменные: " + ", ".join(missing))
                config = Config(
                    gemini_api_key="",
                    gmail_user="",
                    gmail_app_password="",
                    telegram_token=telegram_values["TELEGRAM_TOKEN"] or "",
                    telegram_chat_id=telegram_values["TELEGRAM_CHAT_ID"] or "",
                    gemini_model=os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
                    quiet_hours_start=quiet_hours_start,
                    quiet_hours_end=quiet_hours_end,
                )
                run_test_notification(config)
            elif args.init:
                check_mail(Config.from_environment(), initialize=True)
            else:
                config = Config.from_environment()
                calendar_config = CalendarConfig.from_environment()
                maps_config = MapsConfig.from_environment()
                application = create_telegram_application(
                    config, calendar_config, maps_config
                )
                application.run_polling()
        return 0
    except KeyboardInterrupt:
        logger.info("Остановка по запросу")
        return 0
    except Exception as error:
        logger.error("status=run_error error=%s", _safe_error(error))
        return 1
