from __future__ import annotations

import hashlib
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .logging_utils import logger
from .settings import CALENDAR_SCOPE, REMINDER_DB_PATH, REMINDER_OFFSETS, CalendarConfig


@dataclass(frozen=True)
class CalendarEvent:
    event_id: str
    summary: str
    start: datetime | date
    end: datetime | date | None
    is_all_day: bool
    location: str | None
    description: str | None
    is_recurring: bool


class CalendarClient:
    def __init__(self, config: CalendarConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._service = None

    def _get_service(self) -> Any:
        if self._service is None:
            credentials = Credentials(
                token=None,
                refresh_token=self.config.refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=self.config.client_id,
                client_secret=self.config.client_secret,
                scopes=[CALENDAR_SCOPE],
            )
            self._service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        return self._service

    def create_event(
        self,
        draft_id: str,
        title: str,
        event_type: str,
        starts_at: datetime,
        location: str | None = None,
    ) -> dict[str, Any]:
        event_id = hashlib.sha256(draft_id.encode("utf-8")).hexdigest()[:32]
        zone = ZoneInfo(self.config.timezone_name)
        ends_at = (
            starts_at.astimezone(timezone.utc) + timedelta(hours=1)
        ).astimezone(zone)
        body = {
            "id": event_id,
            "summary": title,
            "description": f"Тип события: {event_type}",
            "start": {"dateTime": starts_at.isoformat(), "timeZone": zone.key},
            "end": {"dateTime": ends_at.isoformat(), "timeZone": zone.key},
        }
        if location and location.strip():
            body["location"] = location.strip()
        with self._lock:
            service = self._get_service()
            try:
                return service.events().insert(
                    calendarId=self.config.calendar_id, body=body
                ).execute()
            except HttpError as error:
                if error.resp.status != 409:
                    raise
                return service.events().get(
                    calendarId=self.config.calendar_id, eventId=event_id
                ).execute()

    def upcoming_events(self, now: datetime) -> list[dict[str, Any]]:
        zone = ZoneInfo(self.config.timezone_name)
        local_now = now.astimezone(zone)
        range_start = datetime.combine(local_now.date(), time.min, tzinfo=zone)
        range_end = range_start + timedelta(days=9)
        with self._lock:
            response = self._get_service().events().list(
                calendarId=self.config.calendar_id,
                timeMin=range_start.astimezone(timezone.utc).isoformat(),
                timeMax=range_end.astimezone(timezone.utc).isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=2500,
            ).execute()
        return response.get("items", [])

    def list_events_in_range(
        self, time_min: datetime, time_max: datetime, max_results: int = 20
    ) -> list[CalendarEvent]:
        with self._lock:
            response = self._get_service().events().list(
                calendarId=self.config.calendar_id,
                timeMin=time_min.isoformat(),
                timeMax=time_max.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=max_results,
            ).execute()

        zone = ZoneInfo(self.config.timezone_name)

        def event_value(raw: dict[str, Any], all_day: bool) -> datetime | date | None:
            if all_day:
                value = raw.get("date")
                return date.fromisoformat(value) if isinstance(value, str) else None
            value = raw.get("dateTime")
            if not isinstance(value, str):
                return None
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=zone)
            return parsed.astimezone(zone)

        normalized: list[CalendarEvent] = []
        for item in response.get("items", []):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                logger.warning("Пропускаю событие Google Calendar без корректного ID")
                continue
            start_data = item.get("start")
            end_data = item.get("end")
            if not isinstance(start_data, dict):
                logger.warning("Пропускаю событие Google Calendar без даты начала")
                continue
            is_all_day = isinstance(start_data.get("date"), str)
            try:
                start = event_value(start_data, is_all_day)
                end = (
                    event_value(end_data, is_all_day)
                    if isinstance(end_data, dict)
                    else None
                )
            except (TypeError, ValueError):
                logger.warning("Пропускаю событие Google Calendar с некорректной датой")
                continue
            if start is None:
                logger.warning("Пропускаю событие Google Calendar без корректной даты начала")
                continue
            location = item.get("location")
            description = item.get("description")
            normalized.append(CalendarEvent(
                event_id=item["id"],
                summary=item.get("summary") or "(без названия)",
                start=start,
                end=end,
                is_all_day=is_all_day,
                location=location.strip() if isinstance(location, str) and location.strip() else None,
                description=description.strip() if isinstance(description, str) and description.strip() else None,
                is_recurring=bool(item.get("recurringEventId")),
            ))
        return normalized

    def delete_event(self, event_id: str) -> str:
        with self._lock:
            try:
                self._get_service().events().delete(
                    calendarId=self.config.calendar_id, eventId=event_id
                ).execute()
            except HttpError as error:
                if getattr(error.resp, "status", None) in {404, 410}:
                    return "already_deleted"
                raise
        return "deleted"

def init_reminder_store(path: Path = REMINDER_DB_PATH) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS sent_reminders (
                reminder_key TEXT PRIMARY KEY,
                sent_at TEXT NOT NULL
            )"""
        )

def reminder_key(event: dict[str, Any], offset_days: int, timezone_name: str) -> str:
    start = event.get("start", {})
    event_time = start.get("dateTime", start.get("date", ""))
    identity = "\x1f".join(
        (event.get("id", ""), event_time, str(offset_days), timezone_name)
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()

def reminder_message(event: dict[str, Any], offset_days: int) -> str:
    title = event.get("summary") or "(без названия)"
    start = event.get("start", {})
    when = start.get("dateTime", start.get("date", ""))
    if offset_days == 0:
        timing = "сегодня"
    else:
        timing = f"через {offset_days} дн."
    message = f"Событие {timing}: {title}\nНачало: {when}"
    location = event.get("location")
    if isinstance(location, str) and location.strip():
        message += f"\nМесто: {location.strip()}"
    return message

def due_reminders(
    events: list[dict[str, Any]], now: datetime, timezone_name: str
) -> list[tuple[dict[str, Any], int]]:
    today = now.astimezone(ZoneInfo(timezone_name)).date()
    due: list[tuple[dict[str, Any], int]] = []
    for event in events:
        start = event.get("start", {})
        try:
            event_date = (
                date.fromisoformat(start["date"])
                if "date" in start
                else datetime.fromisoformat(start["dateTime"]).astimezone(
                    ZoneInfo(timezone_name)
                ).date()
            )
        except (KeyError, TypeError, ValueError):
            logger.warning("Пропускаю событие календаря с некорректной датой")
            continue
        days_until = (event_date - today).days
        if days_until < 0:
            continue
        if days_until in REMINDER_OFFSETS:
            due.append((event, days_until))
    return due

def save_sent_reminder(path: Path, key: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT OR IGNORE INTO sent_reminders (reminder_key, sent_at) VALUES (?, ?)",
            (key, datetime.now(timezone.utc).isoformat()),
        )

def was_reminder_sent(path: Path, key: str) -> bool:
    with closing(sqlite3.connect(path)) as connection, connection:
        return connection.execute(
            "SELECT 1 FROM sent_reminders WHERE reminder_key = ?", (key,)
        ).fetchone() is not None
