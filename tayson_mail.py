"""Compatibility entry point for the modular Tayson application."""

from __future__ import annotations

from tayson_app.settings import (
    BASE_DIR, ENV_PATH, STATE_PATH, LOCK_PATH, LOG_PATH, REMINDER_DB_PATH,
    DEFAULT_MODEL, DEFAULT_EMAIL_POLL_INTERVAL, DEFAULT_CALENDAR_POLL_INTERVAL,
    DEFAULT_QUIET_HOURS_START, DEFAULT_QUIET_HOURS_END, CALENDAR_SCOPE,
    REMINDER_OFFSETS, MAX_PER_RUN, MAX_BODY_CHARS, Config, CalendarConfig,
    FxConfig, MapsConfig,
    parse_quiet_hours, quiet_hours_from_environment, is_quiet_hours,
    seconds_until_quiet_hours_end, _poll_interval,
)
from tayson_app.logging_utils import logger, configure_logging, _safe_error
from tayson_app.mail import (
    Cursor, check_mail, create_gemini_client, analyze_email, send_telegram_notification,
    _decode_header_value, is_bulk_mail, _part_text, _clean_html, extract_text,
    parse_status, parse_gemini_response, read_cursor, save_cursor,
    _message_from_fetch, _uid_values,
)
from tayson_app.calendar_service import (
    CalendarClient, CalendarEvent, init_reminder_store, reminder_key, reminder_message,
    due_reminders, save_sent_reminder, was_reminder_sent,
)
from tayson_app.location_service import (
    LocationResult, LocationService, GoogleGeocodingProvider,
)
from tayson_app.places_service import (
    PlaceCandidate, PlacesSearchResult, PlacesService, FindSearchBudget,
    PLACES_FIELD_MASK, haversine_distance_m,
)
from tayson_app.find_service import (
    FindPlan, FindResult, RankedPlace, FindService, plan_find_query,
    rank_find_results, parse_find_plan,
)
from tayson_app.fx_service import (
    FxConversion, FxService, FxServiceError, annotate_czk_prices_with_eur,
    format_amount, format_rate, parse_fx_input,
)
from tayson_app.scheduling import (
    EVENT_TYPES, EVENT_TYPE_INPUTS, SCHEDULE_JSON_FIELDS, schedule_parser_instruction,
    normalize_location, parse_schedule_response, analyze_schedule_text, schedule_usage_hint,
    parse_scheduled_start, DeleteQuerySpec, delete_parser_instruction,
    parse_delete_response, analyze_delete_text, filter_events_for_delete,
)
from tayson_app.telegram_bot import (
    SCHEDULE_TITLE, SCHEDULE_DATE, SCHEDULE_TIME, SCHEDULE_TYPE, SCHEDULE_LOCATION,
    SCHEDULE_CONFIRM,
    _authorized_private_chat, start_command, schedule_start, schedule_title,
    schedule_date, schedule_time, schedule_type, schedule_location,
    schedule_location_skip, schedule_confirm, cancel_schedule,
    cancel_schedule_callback, schedule_prompt_start, schedule_prompt_text,
    SCHEDULE_PROMPT, SCHEDULE_PROMPT_BUTTON, SCHEDULE_MANUAL_BUTTON,
    create_telegram_application, delete_start, delete_callback,
    DELETE_EVENT_BUTTON, FIND_BUTTON, FX_BUTTON, fx_start, fx_command, fx_text,
    fx_callback, find_command, find_start, find_text,
    find_cancel_callback, _ignore_location_message, _format_find_results,
)
from tayson_app.workers import (
    email_worker, calendar_reminder_worker, _start_background_workers,
    _stop_background_workers,
)
from tayson_app.runtime import RunLock, run_test_notification, main

if __name__ == "__main__":
    raise SystemExit(main())
