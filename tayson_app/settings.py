from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_DIR = Path(__file__).resolve().parent.parent

ENV_PATH = BASE_DIR / ".env"

STATE_PATH = BASE_DIR / "state.json"

LOCK_PATH = BASE_DIR / "tayson.lock"

LOG_PATH = BASE_DIR / "tayson.log"

REMINDER_DB_PATH = BASE_DIR / "calendar_reminders.sqlite3"

DEFAULT_MODEL = "gemini-3.5-flash-lite"

DEFAULT_EMAIL_POLL_INTERVAL = 900

DEFAULT_CALENDAR_POLL_INTERVAL = 60

DEFAULT_QUIET_HOURS_START = "00:00"

DEFAULT_QUIET_HOURS_END = "06:30"

CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"

REMINDER_OFFSETS = (7, 3, 1, 0)

MAX_PER_RUN = 10

MAX_BODY_CHARS = 2500


@dataclass(frozen=True)
class Config:
    gemini_api_key: str
    gmail_user: str
    gmail_app_password: str
    telegram_token: str
    telegram_chat_id: str
    gemini_model: str = DEFAULT_MODEL
    quiet_hours_start: str | None = DEFAULT_QUIET_HOURS_START
    quiet_hours_end: str | None = DEFAULT_QUIET_HOURS_END

    @classmethod
    def from_environment(cls) -> "Config":
        quiet_hours_start, quiet_hours_end = quiet_hours_from_environment()
        required = {
            "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY"),
            "GMAIL_USER": os.getenv("GMAIL_USER"),
            "GMAIL_APP_PASSWORD": os.getenv("GMAIL_APP_PASSWORD"),
            "TELEGRAM_TOKEN": os.getenv("TELEGRAM_TOKEN"),
            "TELEGRAM_CHAT_ID": os.getenv("TELEGRAM_CHAT_ID"),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError("Не заданы обязательные переменные: " + ", ".join(missing))
        return cls(
            gemini_api_key=required["GEMINI_API_KEY"] or "",
            gmail_user=required["GMAIL_USER"] or "",
            gmail_app_password=required["GMAIL_APP_PASSWORD"] or "",
            telegram_token=required["TELEGRAM_TOKEN"] or "",
            telegram_chat_id=required["TELEGRAM_CHAT_ID"] or "",
            gemini_model=os.getenv("GEMINI_MODEL", DEFAULT_MODEL),
            quiet_hours_start=quiet_hours_start,
            quiet_hours_end=quiet_hours_end,
        )

def parse_quiet_hours(start: str | None, end: str | None) -> tuple[time, time] | None:
    start_value = "" if start is None else start
    end_value = "" if end is None else end
    if not start_value and not end_value:
        return None
    if not start_value or not end_value:
        raise ValueError("QUIET_HOURS_START и QUIET_HOURS_END должны быть заданы вместе")
    pattern = r"(?:[01]\d|2[0-3]):[0-5]\d"
    if not re.fullmatch(pattern, start_value) or not re.fullmatch(pattern, end_value):
        raise ValueError("QUIET_HOURS_START и QUIET_HOURS_END должны иметь формат ЧЧ:ММ (24 часа)")
    return time.fromisoformat(start_value), time.fromisoformat(end_value)

def quiet_hours_from_environment() -> tuple[str | None, str | None]:
    start = os.getenv("QUIET_HOURS_START", DEFAULT_QUIET_HOURS_START)
    end = os.getenv("QUIET_HOURS_END", DEFAULT_QUIET_HOURS_END)
    parsed = parse_quiet_hours(start, end)
    if parsed is None:
        return None, None
    return start, end

def is_quiet_hours(now: datetime, start: str | None, end: str | None) -> bool:
    """Return whether local wall-clock ``now`` is in [start, end); equal bounds disable it."""
    bounds = parse_quiet_hours(start, end)
    if bounds is None:
        return False
    start_time, end_time = bounds
    if start_time == end_time:
        return False
    current_time = now.timetz().replace(tzinfo=None)
    if start_time < end_time:
        return start_time <= current_time < end_time
    return current_time >= start_time or current_time < end_time

def seconds_until_quiet_hours_end(now: datetime, end: str) -> float:
    end_time = time.fromisoformat(end)
    local_now = now
    target = datetime.combine(local_now.date(), end_time, tzinfo=local_now.tzinfo)
    if target <= local_now:
        target += timedelta(days=1)
    return max(0.0, (target.astimezone(timezone.utc) - local_now.astimezone(timezone.utc)).total_seconds())

@dataclass(frozen=True)
class CalendarConfig:
    client_id: str
    client_secret: str
    refresh_token: str
    calendar_id: str
    timezone_name: str

    @classmethod
    def from_environment(cls) -> "CalendarConfig":
        required = {
            "GOOGLE_OAUTH_CLIENT_ID": os.getenv("GOOGLE_OAUTH_CLIENT_ID"),
            "GOOGLE_OAUTH_CLIENT_SECRET": os.getenv("GOOGLE_OAUTH_CLIENT_SECRET"),
            "GOOGLE_OAUTH_REFRESH_TOKEN": os.getenv("GOOGLE_OAUTH_REFRESH_TOKEN"),
            "CALENDAR_TIMEZONE": os.getenv("CALENDAR_TIMEZONE"),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError("Не заданы обязательные переменные: " + ", ".join(missing))
        timezone_name = required["CALENDAR_TIMEZONE"] or ""
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as error:
            raise ValueError("CALENDAR_TIMEZONE должен быть корректным IANA timezone") from error
        return cls(
            client_id=required["GOOGLE_OAUTH_CLIENT_ID"] or "",
            client_secret=required["GOOGLE_OAUTH_CLIENT_SECRET"] or "",
            refresh_token=required["GOOGLE_OAUTH_REFRESH_TOKEN"] or "",
            calendar_id=os.getenv("GOOGLE_CALENDAR_ID", "primary"),
            timezone_name=timezone_name,
        )


@dataclass(frozen=True)
class MapsConfig:
    api_key: str = ""
    default_region: str = "cz"
    default_language: str = "ru"

    @classmethod
    def from_environment(cls) -> "MapsConfig":
        region = (os.getenv("MAPS_DEFAULT_REGION") or "").strip()
        language = (os.getenv("MAPS_DEFAULT_LANGUAGE") or "").strip()
        return cls(
            api_key=(os.getenv("GOOGLE_MAPS_API_KEY") or "").strip(),
            default_region=region or "cz",
            default_language=language or "ru",
        )


def _poll_interval(name: str, default: int, minimum: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        interval = int(value)
    except ValueError as error:
        raise ValueError(f"{name} должен быть целым числом секунд") from error
    if interval < minimum:
        raise ValueError(f"{name} должен быть не меньше {minimum} секунд")
    return interval
