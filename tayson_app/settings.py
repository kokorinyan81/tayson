from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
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

DEFAULT_FX_API_URL = "https://open.er-api.com/v6/latest/USD"
DEFAULT_FX_CACHE_TTL_SECONDS = 21600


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


@dataclass(frozen=True)
class FxConfig:
    api_url: str = DEFAULT_FX_API_URL
    cache_ttl_seconds: int = DEFAULT_FX_CACHE_TTL_SECONDS
    show_eur_in_find: bool = True

    @classmethod
    def from_environment(cls) -> "FxConfig":
        api_url = (os.getenv("FX_API_URL") or DEFAULT_FX_API_URL).strip()
        parsed_url = urlsplit(api_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ValueError("FX_API_URL должен быть корректным URL со схемой http или https")

        raw_ttl = os.getenv("FX_CACHE_TTL_SECONDS")
        if raw_ttl is None or not raw_ttl.strip():
            ttl = DEFAULT_FX_CACHE_TTL_SECONDS
        else:
            try:
                ttl = int(raw_ttl)
            except ValueError as error:
                raise ValueError("FX_CACHE_TTL_SECONDS должен быть целым числом секунд") from error
        if ttl < 60:
            raise ValueError("FX_CACHE_TTL_SECONDS должен быть не меньше 60 секунд")

        raw_show_eur = os.getenv("FX_SHOW_EUR_IN_FIND", "true").strip().casefold()
        if raw_show_eur in {"1", "true", "yes", "on"}:
            show_eur = True
        elif raw_show_eur in {"0", "false", "no", "off"}:
            show_eur = False
        else:
            raise ValueError("FX_SHOW_EUR_IN_FIND должен быть логическим значением")
        return cls(api_url, ttl, show_eur)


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
    find_radius_meters: float = 5000
    find_max_results: int = 4
    find_daily_limit: int = 30
    find_cache_ttl_seconds: int = 1800
    find_city_radius_meters: float = 20000

    @classmethod
    def from_environment(cls) -> "MapsConfig":
        region = (os.getenv("MAPS_DEFAULT_REGION") or "").strip()
        language = (os.getenv("MAPS_DEFAULT_LANGUAGE") or "").strip()
        find_radius_meters = _find_radius_from_environment()
        return cls(
            api_key=(os.getenv("GOOGLE_MAPS_API_KEY") or "").strip(),
            default_region=region or "cz",
            default_language=language or "ru",
            find_radius_meters=find_radius_meters,
            find_max_results=_find_max_results_from_environment(),
            find_daily_limit=_find_daily_limit_from_environment(),
            find_cache_ttl_seconds=_find_cache_ttl_from_environment(),
            find_city_radius_meters=_find_city_radius_from_environment(
                find_radius_meters
            ),
        )


def _find_radius_from_environment() -> float:
    value = os.getenv("FIND_RADIUS_METERS")
    if value is None or not value.strip():
        return 5000
    try:
        radius = float(value)
    except ValueError as error:
        raise ValueError("FIND_RADIUS_METERS должен быть числом") from error
    if not 100 <= radius <= 50000:
        raise ValueError("FIND_RADIUS_METERS должен быть в диапазоне 100..50000")
    return radius


def _find_city_radius_from_environment(local_radius: float) -> float:
    value = os.getenv("FIND_CITY_RADIUS_METERS")
    if value is None or not value.strip():
        radius = 20000
    else:
        try:
            radius = float(value)
        except ValueError as error:
            raise ValueError("FIND_CITY_RADIUS_METERS должен быть числом") from error
    if not 1000 <= radius <= 50000:
        raise ValueError("FIND_CITY_RADIUS_METERS должен быть в диапазоне 1000..50000")
    if radius < local_radius:
        raise ValueError(
            "FIND_CITY_RADIUS_METERS должен быть не меньше FIND_RADIUS_METERS"
        )
    return radius


def _find_max_results_from_environment() -> int:
    value = os.getenv("FIND_MAX_RESULTS")
    if value is None or not value.strip():
        return 4
    try:
        return min(4, max(1, int(value)))
    except ValueError as error:
        raise ValueError("FIND_MAX_RESULTS должен быть целым числом") from error


def _find_daily_limit_from_environment() -> int:
    value = os.getenv("FIND_DAILY_LIMIT")
    if value is None or not value.strip():
        return 30
    try:
        limit = int(value)
    except ValueError as error:
        raise ValueError("FIND_DAILY_LIMIT должен быть целым числом") from error
    if limit < 1:
        raise ValueError("FIND_DAILY_LIMIT должен быть не меньше 1")
    return limit


def _find_cache_ttl_from_environment() -> int:
    value = os.getenv("FIND_CACHE_TTL_SECONDS")
    if value is None or not value.strip():
        return 1800
    try:
        ttl = int(value)
    except ValueError as error:
        raise ValueError("FIND_CACHE_TTL_SECONDS должен быть целым числом") from error
    if ttl < 0:
        raise ValueError("FIND_CACHE_TTL_SECONDS должен быть не меньше 0")
    return ttl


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
