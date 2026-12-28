from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram.ext import Application

from .calendar_service import (
    CalendarClient,
    due_reminders,
    init_reminder_store,
    reminder_key,
    reminder_message,
    save_sent_reminder,
    was_reminder_sent,
)
from .logging_utils import logger, _safe_error
from .mail import check_mail
from .settings import (
    DEFAULT_CALENDAR_POLL_INTERVAL,
    DEFAULT_EMAIL_POLL_INTERVAL,
    REMINDER_DB_PATH,
    CalendarConfig,
    Config,
    _poll_interval,
    is_quiet_hours,
    seconds_until_quiet_hours_end,
)

async def email_worker(application: Application, config: Config) -> None:
    interval = _poll_interval("EMAIL_POLL_INTERVAL_SECONDS", DEFAULT_EMAIL_POLL_INTERVAL, 60)
    calendar_config: CalendarConfig = application.bot_data["calendar_config"]
    zone = ZoneInfo(calendar_config.timezone_name)
    failures = 0
    was_quiet = False
    while True:
        now = datetime.now(zone)
        if is_quiet_hours(now, config.quiet_hours_start, config.quiet_hours_end):
            if not was_quiet:
                logger.info("Фоновая проверка почты приостановлена на тихие часы")
            was_quiet = True
            await asyncio.sleep(seconds_until_quiet_hours_end(now, config.quiet_hours_end))
            continue
        if was_quiet:
            logger.info("Тихие часы завершены; выполняю отложенную проверку почты")
            was_quiet = False
        try:
            await asyncio.to_thread(check_mail, config)
            failures = 0
            delay = interval
        except asyncio.CancelledError:
            raise
        except TimeoutError as error:
            logger.warning(
                "Таймаут фоновой проверки почты; проверка повторится в следующем цикле: %s",
                _safe_error(error, config),
            )
            failures += 1
            delay = min(interval, 30 * (2 ** min(failures - 1, 5)))
        except Exception as error:
            logger.error("Ошибка фоновой проверки почты: %s", _safe_error(error, config))
            failures += 1
            delay = min(interval, 30 * (2 ** min(failures - 1, 5)))
        await asyncio.sleep(delay)

async def calendar_reminder_worker(application: Application) -> None:
    config: Config = application.bot_data["config"]
    calendar_config: CalendarConfig = application.bot_data["calendar_config"]
    client: CalendarClient = application.bot_data["calendar_client"]
    interval = _poll_interval("CALENDAR_POLL_INTERVAL_SECONDS", DEFAULT_CALENDAR_POLL_INTERVAL, 30)
    zone = ZoneInfo(calendar_config.timezone_name)
    failures = 0
    was_quiet = False
    while True:
        now = datetime.now(zone)
        if is_quiet_hours(
            now, config.quiet_hours_start, config.quiet_hours_end
        ):
            if not was_quiet:
                logger.info("Проверка календарных напоминаний приостановлена на тихие часы")
            was_quiet = True
            await asyncio.sleep(seconds_until_quiet_hours_end(now, config.quiet_hours_end))
            continue
        if was_quiet:
            logger.info("Тихие часы завершены; проверяю отложенные напоминания календаря")
            was_quiet = False
        try:
            events = await asyncio.to_thread(client.upcoming_events, now)
            for event, offset_days in due_reminders(events, now, zone.key):
                key = reminder_key(event, offset_days, zone.key)
                if await asyncio.to_thread(was_reminder_sent, REMINDER_DB_PATH, key):
                    continue
                await application.bot.send_message(
                    chat_id=config.telegram_chat_id,
                    text=reminder_message(event, offset_days),
                )
                await asyncio.to_thread(save_sent_reminder, REMINDER_DB_PATH, key)
                logger.info(
                    "calendar_reminder_sent event_id=%s offset_days=%s",
                    event.get("id"), offset_days,
                )
            failures = 0
            delay = interval
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error("Ошибка проверки Google Calendar: %s", _safe_error(error, config))
            failures += 1
            delay = min(interval, 30 * (2 ** min(failures - 1, 5)))
        await asyncio.sleep(delay)

async def _start_background_workers(application: Application) -> None:
    config: Config = application.bot_data["config"]
    calendar_config: CalendarConfig = application.bot_data["calendar_config"]
    init_reminder_store()
    application.bot_data["calendar_client"] = CalendarClient(calendar_config)
    application.bot_data["worker_tasks"] = [
        asyncio.create_task(email_worker(application, config), name="email-worker"),
        asyncio.create_task(calendar_reminder_worker(application), name="calendar-worker"),
    ]

async def _stop_background_workers(application: Application) -> None:
    tasks = application.bot_data.get("worker_tasks", [])
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
