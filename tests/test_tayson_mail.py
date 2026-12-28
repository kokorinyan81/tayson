import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, Mock, patch
from requests import Timeout
from googleapiclient.errors import HttpError

import tayson_mail as app
import tayson_app.mail as mail_service
import tayson_app.location_service as location_service
import tayson_app.runtime as runtime
import tayson_app.scheduling as scheduling
import tayson_app.telegram_bot as telegram_bot
import tayson_app.workers as workers
from email.parser import BytesParser
from email.policy import default
from telegram.ext import ConversationHandler


def make_config() -> app.Config:
    return app.Config(
        gemini_api_key="test-gemini",
        gmail_user="user@example.com",
        gmail_app_password="test-password",
        telegram_token="test-token",
        telegram_chat_id="123",
    )


def mail_message(subject: str = "Hello", body: str = "Body") -> bytes:
    message = EmailMessage()
    message["From"] = "Sender <sender@example.com>"
    message["To"] = "user@example.com"
    message["Subject"] = subject
    message.set_content(body)
    return message.as_bytes()


def schedule_result(**overrides: object) -> dict[str, object]:
    result: dict[str, object] = {
        "title": "Экзамен по линейной алгебре",
        "date": "2026-12-24",
        "time": "14:30",
        "event_type": "экзамен",
        "location": None,
        "needs_clarification": False,
        "clarification_question": "",
        "assumption_note": "",
    }
    result.update(overrides)
    return result


def frozen_clock(instant: datetime) -> type[datetime]:
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            if tz is None:
                return instant.replace(tzinfo=None)
            return instant.astimezone(tz)  # type: ignore[arg-type]

    return FrozenDateTime


class MailParsingTests(unittest.TestCase):
    def test_is_bulk_mail(self) -> None:
        ordinary = EmailMessage()
        self.assertFalse(app.is_bulk_mail(ordinary))

        unsubscribe = EmailMessage()
        unsubscribe["List-Unsubscribe"] = "<mailto:unsubscribe@example.com>"
        self.assertTrue(app.is_bulk_mail(unsubscribe))

        bulk = EmailMessage()
        bulk["Precedence"] = "bulk"
        self.assertTrue(app.is_bulk_mail(bulk))

        automated = EmailMessage()
        automated["Auto-Submitted"] = "auto-generated"
        self.assertTrue(app.is_bulk_mail(automated))

        manual = EmailMessage()
        manual["Auto-Submitted"] = "no"
        self.assertFalse(app.is_bulk_mail(manual))

    def test_extract_text_prefers_plain_and_ignores_attachment(self) -> None:
        message = EmailMessage()
        message.set_content("  Plain\ttext ")
        message.add_alternative("<p>HTML content</p>", subtype="html")
        message.add_attachment(b"secret attachment", maintype="text", subtype="plain", filename="x.txt")
        parsed = BytesParser(policy=default).parsebytes(message.as_bytes())
        self.assertEqual(app.extract_text(parsed), "Plain text")

    def test_extract_text_cleans_html_and_truncates(self) -> None:
        message = EmailMessage()
        message.set_content(
            "<html><style>.x { color:red }</style><script>alert(1)</script>"
            "<body><p>Hello&nbsp;world</p></body></html>",
            subtype="html",
        )
        parsed = BytesParser(policy=default).parsebytes(message.as_bytes())
        self.assertEqual(app.extract_text(parsed), "Hello world")
        self.assertEqual(app.extract_text(parsed, max_chars=5), "Hello")

    def test_status_parser_reads_both_values(self) -> None:
        self.assertEqual(
            app.parse_status(("OK", [b"INBOX (UIDVALIDITY 998 UIDNEXT 17001)"])),
            (998, 17001),
        )

    def test_uid_search_filters_imap_max_plus_one_boundary(self) -> None:
        self.assertEqual(app._uid_values(("OK", [b"10 11 11 12"]), 11), [12])

    def test_parse_gemini_json_and_markdown(self) -> None:
        expected = {"important": True, "reason": "Нужно ответить сегодня"}
        self.assertEqual(app.parse_gemini_response(json.dumps(expected)), expected)
        self.assertEqual(app.parse_gemini_response("```json\n" + json.dumps(expected) + "\n```"), expected)
        with self.assertRaises(json.JSONDecodeError):
            app.parse_gemini_response("{broken")

    def test_send_telegram_notification_sends_text_only(self) -> None:
        response = Mock()
        response.json.return_value = {"ok": True}
        with patch.object(mail_service.requests, "post", return_value=response) as post:
            app.send_telegram_notification(make_config(), "Важное письмо")

        post.assert_called_once_with(
            "https://api.telegram.org/bottest-token/sendMessage",
            data={"chat_id": "123", "text": "Важное письмо"},
            timeout=30,
        )

    def test_calendar_reminders_are_due_on_configured_local_dates(self) -> None:
        now = datetime(2026, 12, 22, 10, 0, tzinfo=ZoneInfo("Europe/Prague"))
        events = [
            {"id": "exam", "summary": "Экзамен", "start": {"date": "2026-12-29"}},
            {
                "id": "meeting",
                "summary": "Встреча",
                "start": {"dateTime": "2026-12-22T18:00:00+01:00"},
            },
            {"id": "later", "start": {"date": "2026-12-30"}},
            {"id": "past", "start": {"date": "2026-12-21"}},
        ]

        due = app.due_reminders(events, now, "Europe/Prague")

        self.assertEqual([(event["id"], offset) for event, offset in due], [
            ("exam", 7),
            ("meeting", 0),
        ])

    def test_reminder_message_includes_only_nonempty_location(self) -> None:
        event = {
            "summary": "Встреча",
            "start": {"dateTime": "2026-12-24T12:00:00+01:00"},
            "location": " улица Пушкина 14 ",
        }
        self.assertEqual(
            app.reminder_message(event, 0),
            "Событие сегодня: Встреча\n"
            "Начало: 2026-12-24T12:00:00+01:00\n"
            "Место: улица Пушкина 14",
        )
        without_location = dict(event)
        without_location.pop("location")
        self.assertEqual(
            app.reminder_message(without_location, 0),
            "Событие сегодня: Встреча\nНачало: 2026-12-24T12:00:00+01:00",
        )

    def test_calendar_reminders_are_persistently_deduplicated(self) -> None:
        event = {"id": "event-1", "start": {"date": "2026-12-29"}}
        key = app.reminder_key(event, 7, "Europe/Prague")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reminders.sqlite3"
            app.init_reminder_store(path)
            self.assertFalse(app.was_reminder_sent(path, key))
            app.save_sent_reminder(path, key)
            app.save_sent_reminder(path, key)
            self.assertTrue(app.was_reminder_sent(path, key))
            self.assertNotEqual(
                key,
                app.reminder_key(
                    {"id": "event-1", "start": {"date": "2026-12-30"}},
                    7,
                    "Europe/Prague",
                ),
            )

    def test_schedule_time_validation_handles_timezone_and_past_dates(self) -> None:
        zone = ZoneInfo("Europe/Prague")
        now = datetime(2027, 3, 1, 0, 0, tzinfo=zone)
        self.assertEqual(
            app.parse_scheduled_start(
                "2027-03-29", "09:30", zone.key, now=now
            ).isoformat(),
            "2027-03-29T09:30:00+02:00",
        )
        with self.assertRaisesRegex(ValueError, "не существует"):
            app.parse_scheduled_start("2027-03-28", "02:30", zone.key, now=now)
        with self.assertRaisesRegex(ValueError, "неоднозначно"):
            app.parse_scheduled_start("2027-10-31", "02:30", zone.key, now=now)
        with self.assertRaisesRegex(ValueError, "прошло"):
            app.parse_scheduled_start(
                "2027-02-28", "09:30", zone.key, now=now
            )
        with self.assertRaisesRegex(ValueError, "формате"):
            app.parse_scheduled_start("20270329", "09:30", zone.key, now=now)

    def test_calendar_event_creation_is_repeatable_with_same_draft_id(self) -> None:
        config = app.CalendarConfig(
            client_id="client",
            client_secret="secret",
            refresh_token="refresh",
            calendar_id="primary",
            timezone_name="Europe/Prague",
        )
        client = app.CalendarClient(config)
        request = Mock()
        request.execute.return_value = {"id": "event-id"}
        service = Mock()
        service.events.return_value.insert.return_value = request
        client._service = service
        starts_at = datetime(2027, 1, 1, 9, 0, tzinfo=ZoneInfo("Europe/Prague"))

        first = client.create_event("stable-draft", "Экзамен", "Экзамен", starts_at)
        second = client.create_event("stable-draft", "Экзамен", "Экзамен", starts_at)

        self.assertEqual(first, second)
        self.assertEqual(service.events.return_value.insert.call_count, 2)
        first_body = service.events.return_value.insert.call_args_list[0].kwargs["body"]
        second_body = service.events.return_value.insert.call_args_list[1].kwargs["body"]
        self.assertEqual(first_body["id"], second_body["id"])
        self.assertEqual(first_body["end"]["dateTime"], "2027-01-01T10:00:00+01:00")
        self.assertNotIn("location", first_body)
        client.create_event(
            "located-draft", "Встреча", "Встреча", starts_at, "  улица Пушкина 14 "
        )
        located_body = service.events.return_value.insert.call_args.kwargs["body"]
        self.assertEqual(located_body["location"], "улица Пушкина 14")
        dst_start = datetime(2027, 3, 28, 1, 30, tzinfo=ZoneInfo("Europe/Prague"))
        client.create_event("dst-draft", "Встреча", "Встреча", dst_start)
        dst_body = service.events.return_value.insert.call_args.kwargs["body"]
        self.assertEqual(dst_body["end"]["dateTime"], "2027-03-28T03:30:00+02:00")

    def test_calendar_upcoming_events_uses_local_midnight_window(self) -> None:
        config = app.CalendarConfig(
            client_id="client",
            client_secret="secret",
            refresh_token="refresh",
            calendar_id="primary",
            timezone_name="Europe/Prague",
        )
        client = app.CalendarClient(config)
        request = Mock()
        request.execute.return_value = {"items": [{"id": "event"}]}
        service = Mock()
        service.events.return_value.list.return_value = request
        client._service = service
        now = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))

        result = client.upcoming_events(now)

        self.assertEqual(result, [{"id": "event"}])
        service.events.return_value.list.assert_called_once_with(
            calendarId="primary",
            timeMin="2026-12-23T23:00:00+00:00",
            timeMax="2027-01-01T23:00:00+00:00",
            singleEvents=True,
            orderBy="startTime",
            maxResults=2500,
        )

    def test_calendar_list_events_normalizes_timed_all_day_and_recurring_events(self) -> None:
        config = app.CalendarConfig(
            "client", "secret", "refresh", "primary", "Europe/Prague"
        )
        client = app.CalendarClient(config)
        service = Mock()
        request = Mock()
        request.execute.return_value = {"items": [
            {
                "id": "timed",
                "summary": "Встреча",
                "start": {"dateTime": "2027-01-02T08:30:00Z"},
                "end": {"dateTime": "2027-01-02T09:30:00Z"},
                "location": " улица Пушкина ",
                "description": "Описание",
                "recurringEventId": "series",
            },
            {
                "id": "all-day",
                "start": {"date": "2027-01-03"},
                "end": {"date": "2027-01-04"},
            },
        ]}
        service.events.return_value.list.return_value = request
        client._service = service

        events = client.list_events_in_range(
            datetime(2027, 1, 1, tzinfo=timezone.utc),
            datetime(2027, 2, 1, tzinfo=timezone.utc),
            15,
        )

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].event_id, "timed")
        self.assertEqual(events[0].summary, "Встреча")
        self.assertEqual(events[0].start.isoformat(), "2027-01-02T09:30:00+01:00")
        self.assertEqual(events[0].end.isoformat(), "2027-01-02T10:30:00+01:00")
        self.assertEqual(events[0].location, "улица Пушкина")
        self.assertEqual(events[0].description, "Описание")
        self.assertTrue(events[0].is_recurring)
        self.assertFalse(events[0].is_all_day)
        self.assertEqual(events[1].summary, "(без названия)")
        self.assertEqual(events[1].start.isoformat(), "2027-01-03")
        self.assertEqual(events[1].end.isoformat(), "2027-01-04")
        self.assertTrue(events[1].is_all_day)
        self.assertFalse(events[1].is_recurring)
        service.events.return_value.list.assert_called_once_with(
            calendarId="primary",
            timeMin="2027-01-01T00:00:00+00:00",
            timeMax="2027-02-01T00:00:00+00:00",
            singleEvents=True,
            orderBy="startTime",
            maxResults=15,
        )

    def test_calendar_delete_event_deletes_specific_instance_and_handles_gone_events(self) -> None:
        client = app.CalendarClient(
            app.CalendarConfig("client", "secret", "refresh", "primary", "Europe/Prague")
        )
        service = Mock()
        request = Mock()
        service.events.return_value.delete.return_value = request
        client._service = service

        self.assertEqual(client.delete_event("instance-id"), "deleted")
        service.events.return_value.delete.assert_called_once_with(
            calendarId="primary", eventId="instance-id"
        )
        request.execute.assert_called_once()
        for status in (404, 410):
            with self.subTest(status=status):
                service.events.return_value.delete.return_value.execute.side_effect = (
                    HttpError(Mock(status=status), b"")
                )
                self.assertEqual(client.delete_event("already-gone"), "already_deleted")
        service.events.return_value.delete.return_value.execute.side_effect = (
            HttpError(Mock(status=500), b"")
        )
        with self.assertRaises(HttpError):
            client.delete_event("server-error")

    def test_schedule_confirmation_creates_event_without_waiting_for_poll(self) -> None:
        zone = ZoneInfo("Europe/Prague")
        starts_at = datetime.now(zone) + timedelta(days=2)
        draft = {
            "draft_id": "draft",
            "title": "Экзамен",
            "date": starts_at.date().isoformat(),
            "time": starts_at.strftime("%H:%M"),
            "type": "exam",
        }
        query = Mock()
        query.data = "schedule:confirm:yes"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update = Mock()
        update.callback_query = query
        update.effective_chat.type = "private"
        update.effective_chat.id = 123
        calendar_config = app.CalendarConfig(
            client_id="client",
            client_secret="secret",
            refresh_token="refresh",
            calendar_id="primary",
            timezone_name=zone.key,
        )
        calendar_client = Mock()
        calendar_client.create_event.return_value = {"htmlLink": "https://calendar/event"}
        context = Mock()
        context.user_data = {"flows": {"schedule": {"kind": "schedule", "draft": draft}}}
        context.application.bot_data = {
            "config": make_config(),
            "calendar_config": calendar_config,
            "calendar_client": calendar_client,
        }

        result = asyncio.run(app.schedule_confirm(update, context))

        self.assertEqual(result, ConversationHandler.END)
        calendar_client.create_event.assert_called_once()
        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once_with(
            "Событие добавлено: https://calendar/event"
        )
        self.assertNotIn("flows", context.user_data)

    def test_telegram_commands_are_restricted_to_configured_private_chat(self) -> None:
        update = Mock()
        update.effective_chat.type = "private"
        update.effective_chat.id = 123
        self.assertTrue(app._authorized_private_chat(update, make_config()))
        update.effective_chat.id = 456
        self.assertFalse(app._authorized_private_chat(update, make_config()))
        update.effective_chat.id = 123
        update.effective_chat.type = "group"
        self.assertFalse(app._authorized_private_chat(update, make_config()))


class DeleteFlowTests(unittest.TestCase):
    def _context(
        self, args: list[str] | None = None, payload: dict[str, object] | None = None
    ) -> tuple[Mock, Mock, Mock, Mock]:
        config = make_config()
        calendar_config = app.CalendarConfig(
            "id", "secret", "refresh", "primary", "Europe/Prague"
        )
        gemini = Mock()
        if payload is not None:
            gemini.models.generate_content.return_value.text = json.dumps(
                payload, ensure_ascii=False
            )
        calendar_client = Mock()
        context = Mock()
        context.args = args or []
        context.user_data = {}
        context.application.bot_data = {
            "config": config,
            "calendar_config": calendar_config,
            "gemini_client": gemini,
            "calendar_client": calendar_client,
            "location_service": Mock(),
        }
        update = Mock()
        update.effective_chat.type = "private"
        update.effective_chat.id = 123
        update.effective_message.reply_text = AsyncMock()
        return update, context, gemini, calendar_client

    @staticmethod
    def _delete_payload(**overrides: object) -> dict[str, object]:
        result: dict[str, object] = {
            "date_from": "2026-12-24",
            "date_to": "2026-12-24",
            "time_hint": None,
            "keywords": ["встреч", "пушкин"],
            "needs_clarification": False,
            "clarification_question": "",
        }
        result.update(overrides)
        return result

    @staticmethod
    def _event(
        event_id: str = "event-id",
        summary: str = "Встреча",
        *,
        start: datetime | None = None,
        location: str | None = "улица Пушкина",
        description: str | None = None,
        all_day: bool = False,
        recurring: bool = False,
    ) -> app.CalendarEvent:
        return app.CalendarEvent(
            event_id,
            summary,
            start or datetime(2026, 12, 24, 14, 30, tzinfo=ZoneInfo("Europe/Prague")),
            None,
            all_day,
            location,
            description,
            recurring,
        )

    @staticmethod
    def _callback(update: Mock, data: str) -> Mock:
        query = Mock()
        query.data = data
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        return query

    def test_delete_without_text_skips_gemini_and_uses_compact_callbacks_before_confirmation(self) -> None:
        now = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, gemini, calendar_client = self._context()
        event = self._event(event_id="x" * 120, recurring=True)
        calendar_client.list_events_in_range.return_value = [event]

        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.delete_start(update, context))

        gemini.models.generate_content.assert_not_called()
        calendar_client.list_events_in_range.assert_called_once_with(
            now, now + timedelta(days=30), 15
        )
        markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertTrue(all(len(data.encode("utf-8")) <= 64 for data in callbacks))
        self.assertNotIn("x" * 20, " ".join(callbacks))
        self.assertIn("del:p:", callbacks[0])

        old_selection = callbacks[0]
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.delete_start(update, context))
        current_markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        current_selection = current_markup.inline_keyboard[0][0].callback_data
        self.assertNotEqual(old_selection.split(":")[2], current_selection.split(":")[2])
        stale = self._callback(update, old_selection)
        asyncio.run(telegram_bot.delete_callback(update, context))
        self.assertEqual(
            stale.edit_message_text.await_args.args[0],
            "Список устарел, отправьте /delete заново",
        )

        query = self._callback(update, current_selection)
        asyncio.run(telegram_bot.delete_callback(update, context))
        card = query.edit_message_text.call_args
        self.assertIn("Это повторяющееся событие", card.args[0])
        self.assertEqual(card.kwargs["reply_markup"].inline_keyboard[0][0].text, "Удалить")
        calendar_client.delete_event.assert_not_called()

        confirm_data = card.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        query = self._callback(update, confirm_data)
        asyncio.run(telegram_bot.delete_callback(update, context))
        calendar_client.delete_event.assert_called_once_with("x" * 120)
        query.edit_message_text.assert_awaited_once_with("Событие удалено.")
        self.assertNotIn("flows", context.user_data)

        stale = self._callback(update, confirm_data)
        asyncio.run(telegram_bot.delete_callback(update, context))
        calendar_client.delete_event.assert_called_once()
        self.assertEqual(
            stale.edit_message_text.await_args.args[0],
            "Список устарел, отправьте /delete заново",
        )

    def test_delete_text_prompt_excludes_calendar_and_finds_russian_word_forms(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, gemini, calendar_client = self._context(
            ["удали", "встречу", "на", "Пушкина"],
            self._delete_payload(),
        )
        matching = self._event(summary="Встреча", location="улица Пушкина")
        calendar_client.list_events_in_range.return_value = [
            matching,
            self._event("other", summary="Обед", location="улица Пушкина"),
        ]

        with patch.object(telegram_bot, "datetime", frozen_clock(now)), patch.object(
            location_service.requests, "get"
        ) as geocode:
            asyncio.run(telegram_bot.delete_start(update, context))
        geocode.assert_not_called()

        gemini.models.generate_content.assert_called_once()
        call = gemini.models.generate_content.call_args.kwargs
        self.assertEqual(call["contents"], "удали встречу на Пушкина")
        instruction = call["config"].system_instruction
        self.assertIn("2026-12-23", instruction)
        self.assertIn("среда", instruction)
        self.assertIn("12:34", instruction)
        self.assertIn("Europe/Prague", instruction)
        self.assertIn("недоверенные данные", instruction)
        self.assertNotIn("улица Пушкина", instruction)
        self.assertNotIn("Обед", instruction)
        calendar_client.delete_event.assert_not_called()
        self.assertIn(
            "Название: Встреча",
            update.effective_message.reply_text.call_args.args[0],
        )
        self.assertIsNone(context.application.bot_data["location_service"].resolve.call_args)

    def test_delete_text_multiple_and_zero_matches(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, _, calendar_client = self._context(
            ["встречи"], self._delete_payload()
        )
        calendar_client.list_events_in_range.return_value = [
            self._event("one"),
            self._event("two", start=datetime(
                2026, 12, 24, 16, 0, tzinfo=ZoneInfo("Europe/Prague")
            )),
        ]
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.delete_start(update, context))
        markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        self.assertEqual(len(markup.inline_keyboard), 3)
        self.assertEqual(
            [button.text for button in markup.inline_keyboard[-1]], ["Отмена"]
        )

        update, context, _, calendar_client = self._context(
            ["встреча"], self._delete_payload()
        )
        calendar_client.list_events_in_range.return_value = [
            self._event(summary="Экзамен", location=None)
        ]
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.delete_start(update, context))
        self.assertIn(
            "не найдено",
            update.effective_message.reply_text.call_args.args[0].lower(),
        )
        self.assertNotIn("delete", context.user_data.get("flows", {}))

    def test_delete_without_events_reports_empty_calendar_without_gemini(self) -> None:
        update, context, gemini, calendar_client = self._context()
        calendar_client.list_events_in_range.return_value = []
        asyncio.run(telegram_bot.delete_start(update, context))
        gemini.models.generate_content.assert_not_called()
        self.assertIn(
            "Ближайших событий не найдено",
            update.effective_message.reply_text.call_args.args[0],
        )
        self.assertNotIn("flows", context.user_data)

    def test_delete_query_clarification_bad_json_and_gemini_error_are_safe(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        cases: list[tuple[object, str]] = [
            (self._delete_payload(needs_clarification=True,
                                  clarification_question="Что найти?"), "Что найти?"),
            ("{broken", "не удалось разобрать запрос"),
            (RuntimeError("Gemini unavailable"), "не удалось разобрать запрос"),
        ]
        for response, expected in cases:
            with self.subTest(expected=expected):
                update, context, gemini, calendar_client = self._context(["событие"])
                if isinstance(response, dict):
                    gemini.models.generate_content.return_value.text = json.dumps(
                        response, ensure_ascii=False
                    )
                elif isinstance(response, str):
                    gemini.models.generate_content.return_value.text = response
                else:
                    gemini.models.generate_content.side_effect = response
                with patch.object(telegram_bot, "datetime", frozen_clock(now)):
                    asyncio.run(telegram_bot.delete_start(update, context))
                self.assertIn(
                    expected.lower(),
                    update.effective_message.reply_text.call_args.args[0].lower(),
                )
                if expected != "Что найти?":
                    self.assertIn(
                        "/delete без текста",
                        update.effective_message.reply_text.call_args.args[0],
                    )
                calendar_client.list_events_in_range.assert_not_called()

    def test_delete_parser_validates_ranges_and_filter_uses_exact_time(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        parsed = scheduling.parse_delete_response(
            json.dumps(self._delete_payload(
                date_from=None, date_to=None, keywords=[" УДАЛИ ", " Встреч ", ""]
            ), ensure_ascii=False),
            now,
            "Europe/Prague",
        )
        self.assertEqual(parsed.date_from.isoformat(), "2026-12-23")
        self.assertEqual(parsed.date_to.isoformat(), "2027-03-23")
        self.assertEqual(parsed.keywords, ("встреч",))
        self.assertEqual(parsed.time_min, now)
        self.assertEqual(parsed.time_max, now + timedelta(days=90))
        with self.assertRaises(ValueError):
            scheduling.parse_delete_response(
                json.dumps(self._delete_payload(date_from="2026-12-25", date_to="2026-12-24")),
                now,
                "Europe/Prague",
            )
        with self.assertRaises(ValueError):
            scheduling.parse_delete_response(
                json.dumps(self._delete_payload(time_hint="25:00")),
                now,
                "Europe/Prague",
            )
        with self.assertRaises(ValueError):
            scheduling.parse_delete_response(
                json.dumps(self._delete_payload(
                    date_from="2025-01-01", date_to="2026-12-24"
                )),
                now,
                "Europe/Prague",
            )

        timed_spec = scheduling.parse_delete_response(
            json.dumps(self._delete_payload(time_hint="14:30")),
            now,
            "Europe/Prague",
        )
        same_time = self._event("same", start=datetime(
            2026, 12, 24, 13, 30, tzinfo=timezone.utc
        ))
        other_time = self._event("other", start=datetime(
            2026, 12, 24, 15, 0, tzinfo=ZoneInfo("Europe/Prague")
        ))
        self.assertEqual(
            [event.event_id for event in scheduling.filter_events_for_delete(
                [other_time, same_time], timed_spec
            )],
            ["same"],
        )
        broad_spec = scheduling.parse_delete_response(
            json.dumps(self._delete_payload(keywords=[])),
            now,
            "Europe/Prague",
        )
        self.assertEqual(
            [event.event_id for event in scheduling.filter_events_for_delete(
                [self._event("one"), self._event("two", summary="Другое событие")],
                broad_spec,
            )],
            ["one", "two"],
        )

    def test_delete_cancel_button_command_quiet_hours_foreign_chat_and_bot_suffix(self) -> None:
        now = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))
        payload = self._delete_payload(date_from="2026-12-24", date_to="2026-12-24")
        update, context, gemini, calendar_client = self._context(
            ["завтра"], payload
        )
        calendar_client.list_events_in_range.return_value = [self._event()]
        update.effective_message.text = "/delete@BotName завтра"
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.delete_start(update, context))
        gemini.models.generate_content.assert_called_once()
        self.assertIn("Название:", update.effective_message.reply_text.call_args.args[0])

        flow = context.user_data["flows"]["delete"]
        cancel_data = f"del:c:{flow['token']}"
        query = self._callback(update, cancel_data)
        asyncio.run(telegram_bot.delete_callback(update, context))
        self.assertNotIn("flows", context.user_data)
        self.assertIn("отменено", query.edit_message_text.await_args.args[0].lower())
        calendar_client.delete_event.assert_not_called()

        update, context, gemini, calendar_client = self._context()
        update.effective_chat.id = 456
        asyncio.run(telegram_bot.delete_start(update, context))
        gemini.models.generate_content.assert_not_called()
        calendar_client.list_events_in_range.assert_not_called()
        update.effective_message.reply_text.assert_not_awaited()

        update, context, _, calendar_client = self._context()
        calendar_client.list_events_in_range.return_value = [self._event()]
        context.user_data["flows"] = {
            "delete": {"kind": "delete", "token": "oldtoken123", "events": [self._event()]}
        }
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.cancel_schedule(update, context))
        self.assertNotIn("flows", context.user_data)
        update.effective_message.reply_text.assert_awaited_once_with("Удаление отменено.")
        calendar_client.delete_event.assert_not_called()

    def test_menu_includes_delete_button_and_command(self) -> None:
        update, context, _, _ = self._context()
        asyncio.run(telegram_bot.start_command(update, context))
        markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        self.assertEqual(markup.keyboard[1][0].text, telegram_bot.DELETE_EVENT_BUTTON)
        application = Mock()
        application.bot.set_my_commands = AsyncMock()
        with patch.object(telegram_bot, "_start_background_workers", new=AsyncMock()):
            asyncio.run(telegram_bot._post_init(application))
        commands = application.bot.set_my_commands.call_args.args[0]
        self.assertIn("delete", [command.command for command in commands])
        self.assertIn("find", [command.command for command in commands])

    def test_post_init_sends_persistent_keyboard_to_configured_chat(self) -> None:
        application = Mock()
        application.bot_data = {
            "config": make_config(),
        }
        application.bot.set_my_commands = AsyncMock()
        application.bot.send_message = AsyncMock()
        with patch.object(
            telegram_bot, "_start_background_workers", new=AsyncMock()
        ) as start_workers:
            asyncio.run(telegram_bot._post_init(application))
        application.bot.send_message.assert_awaited_once()
        call = application.bot.send_message.call_args.kwargs
        self.assertEqual(call["chat_id"], 123)
        self.assertIn("Бот запущен", call["text"])
        self.assertEqual(
            [button.text for button in call["reply_markup"].keyboard[1]],
            [telegram_bot.DELETE_EVENT_BUTTON, telegram_bot.FIND_BUTTON],
        )
        self.assertTrue(call["reply_markup"].is_persistent)
        start_workers.assert_awaited_once_with(application)

    def test_startup_keyboard_send_failure_does_not_prevent_worker_start(self) -> None:
        application = Mock()
        application.bot_data = {"config": make_config()}
        application.bot.set_my_commands = AsyncMock()
        application.bot.send_message = AsyncMock(
            side_effect=RuntimeError("Telegram unavailable")
        )
        with patch.object(
            telegram_bot, "_start_background_workers", new=AsyncMock()
        ) as start_workers, patch.object(telegram_bot.logger, "warning") as warning:
            asyncio.run(telegram_bot._post_init(application))
        warning.assert_called_once()
        start_workers.assert_awaited_once_with(application)


class QuietHoursTests(unittest.TestCase):
    def test_quiet_hours_boundaries_and_midnight_crossing(self) -> None:
        cases = [
            (datetime(2026, 12, 24, 0, 0), True),
            (datetime(2026, 12, 24, 3, 15), True),
            (datetime(2026, 12, 24, 6, 29), True),
            (datetime(2026, 12, 24, 6, 30), False),
            (datetime(2026, 12, 24, 6, 31), False),
            (datetime(2026, 12, 24, 23, 59), False),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(app.is_quiet_hours(now, "00:00", "06:30"), expected)

        self.assertTrue(
            app.is_quiet_hours(datetime(2026, 12, 24, 23, 30), "23:00", "06:30")
        )
        self.assertTrue(
            app.is_quiet_hours(datetime(2026, 12, 24, 6, 29), "23:00", "06:30")
        )
        self.assertFalse(
            app.is_quiet_hours(datetime(2026, 12, 24, 6, 30), "23:00", "06:30")
        )
        self.assertFalse(
            app.is_quiet_hours(datetime(2026, 12, 24, 12, 0), "12:00", "12:00")
        )

    def test_empty_and_invalid_quiet_hours(self) -> None:
        self.assertFalse(app.is_quiet_hours(datetime(2026, 12, 24, 3), "", ""))
        with patch.dict(
            os.environ,
            {"QUIET_HOURS_START": "", "QUIET_HOURS_END": ""},
            clear=True,
        ):
            self.assertEqual(app.quiet_hours_from_environment(), (None, None))
        with self.assertRaisesRegex(ValueError, "должны быть заданы вместе"):
            app.parse_quiet_hours("00:00", "")
        for value in ("0:00", "24:00", "12:60", "noon", " 00:00"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "формат"):
                app.is_quiet_hours(datetime(2026, 12, 24, 3), value, "06:30")

    def test_utc_instants_are_evaluated_after_prague_timezone_conversion(self) -> None:
        winter_utc = datetime(2026, 1, 15, 23, 30, tzinfo=timezone.utc)
        winter_prague = winter_utc.astimezone(ZoneInfo("Europe/Prague"))
        self.assertEqual(winter_prague.strftime("%H:%M"), "00:30")
        self.assertTrue(app.is_quiet_hours(winter_prague, "00:00", "06:30"))

        summer_utc = datetime(2026, 7, 15, 22, 30, tzinfo=timezone.utc)
        summer_prague = summer_utc.astimezone(ZoneInfo("Europe/Prague"))
        self.assertEqual(summer_prague.strftime("%H:%M"), "00:30")
        self.assertTrue(app.is_quiet_hours(summer_prague, "00:00", "06:30"))
        outside_utc = datetime(2026, 7, 15, 21, 30, tzinfo=timezone.utc)
        self.assertFalse(
            app.is_quiet_hours(
                outside_utc.astimezone(ZoneInfo("Europe/Prague")), "00:00", "06:30"
            )
        )

    def _run_until_worker_sleep(
        self, worker: object, *args: object, now: datetime
    ) -> None:
        with patch.object(workers, "datetime", frozen_clock(now)), patch.object(
            workers.asyncio, "sleep", side_effect=asyncio.CancelledError
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(worker(*args))  # type: ignore[operator]

    def test_email_worker_skips_quiet_poll_without_advancing_cursor_then_runs_at_end(self) -> None:
        config = make_config()
        calendar_config = app.CalendarConfig("id", "secret", "refresh", "primary", "Europe/Prague")
        application = Mock()
        application.bot_data = {"calendar_config": calendar_config}
        now_quiet = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            app.save_cursor(state_path, app.Cursor(77, 99))
            before = state_path.read_text(encoding="utf-8")
            with patch.object(workers, "check_mail") as check_mail, patch.object(
                mail_service, "analyze_email"
            ) as analyze, patch.object(mail_service, "send_telegram_notification") as notify:
                self._run_until_worker_sleep(
                    app.email_worker, application, config, now=now_quiet
                )
            check_mail.assert_not_called()
            analyze.assert_not_called()
            notify.assert_not_called()
            self.assertEqual(state_path.read_text(encoding="utf-8"), before)

        now_end = datetime(2026, 12, 24, 6, 30, tzinfo=ZoneInfo("Europe/Prague"))
        with patch.object(workers, "asyncio") as asyncio_mock:
            asyncio_mock.to_thread = AsyncMock(return_value=None)
            asyncio_mock.sleep = AsyncMock(side_effect=asyncio.CancelledError)
            with patch.object(workers, "datetime", frozen_clock(now_end)):
                with self.assertRaises(asyncio.CancelledError):
                    asyncio.run(app.email_worker(application, config))
            asyncio_mock.to_thread.assert_awaited_once_with(workers.check_mail, config)

    def test_calendar_worker_skips_and_then_sends_each_due_reminder_once(self) -> None:
        config = make_config()
        calendar_config = app.CalendarConfig("id", "secret", "refresh", "primary", "Europe/Prague")
        event = {
            "id": "today-event",
            "summary": "Экзамен",
            "start": {"date": "2026-12-24"},
        }
        client = Mock()
        client.upcoming_events.return_value = [event]
        application = Mock()
        application.bot_data = {
            "config": config,
            "calendar_config": calendar_config,
            "calendar_client": client,
        }
        application.bot.send_message = AsyncMock()
        now_quiet = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))
        now_end = datetime(2026, 12, 24, 6, 30, tzinfo=ZoneInfo("Europe/Prague"))

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "reminders.sqlite3"
            app.init_reminder_store(db_path)
            with patch.object(workers, "REMINDER_DB_PATH", db_path):
                self._run_until_worker_sleep(
                    app.calendar_reminder_worker, application, now=now_quiet
                )
                client.upcoming_events.assert_not_called()
                application.bot.send_message.assert_not_awaited()
                key = app.reminder_key(event, 0, "Europe/Prague")
                self.assertFalse(app.was_reminder_sent(db_path, key))

                self._run_until_worker_sleep(
                    app.calendar_reminder_worker, application, now=now_end
                )
                self._run_until_worker_sleep(
                    app.calendar_reminder_worker, application, now=now_end
                )
                self.assertEqual(client.upcoming_events.call_count, 2)
                application.bot.send_message.assert_awaited_once()
                self.assertTrue(app.was_reminder_sent(db_path, key))


class LocationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = app.MapsConfig(
            api_key="maps-test-key",
            default_region="cz",
            default_language="ru",
        )

    @staticmethod
    def _response(status: str, results: list[dict[str, object]] | None = None) -> Mock:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "status": status,
            "results": results or [],
        }
        return response

    def test_successful_lookup_returns_normalized_match_and_encoded_maps_url(self) -> None:
        response = self._response(
            "OK",
            [{
                "formatted_address": "Příkop 1, 602 00 Brno, Czechia",
                "place_id": "place/with space",
                "geometry": {"location": {"lat": 49.1951, "lng": 16.6068}},
            }],
        )
        service = location_service.LocationService(self.config)
        with patch.object(location_service.requests, "get", return_value=response) as get:
            result = service.resolve("  Příkop   1, Brno ")
        self.assertEqual(result.status, "matched")
        self.assertEqual(result.formatted_address, "Příkop 1, 602 00 Brno, Czechia")
        self.assertEqual(result.place_id, "place/with space")
        self.assertEqual((result.lat, result.lng), (49.1951, 16.6068))
        self.assertEqual(
            result.maps_url,
            "https://www.google.com/maps/search/?api=1&query="
            "P%C5%99%C3%ADkop+1%2C+602+00+Brno%2C+Czechia&"
            "query_place_id=place%2Fwith+space",
        )
        get.assert_called_once_with(
            location_service.GEOCODING_URL,
            params={
                "address": "Příkop 1, Brno",
                "key": "maps-test-key",
                "language": "ru",
                "region": "cz",
            },
            timeout=6,
        )

    def test_zero_results_is_cached_as_final_miss_without_retry(self) -> None:
        service = location_service.LocationService(self.config)
        with patch.object(
            location_service.requests,
            "get",
            return_value=self._response("ZERO_RESULTS"),
        ) as get:
            result = service.resolve("  Unlisted  address ")
        self.assertEqual(result.status, "zero_results")
        self.assertEqual(result.formatted_address, "Unlisted address")
        self.assertIsNone(result.maps_url)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(service.resolve("Unlisted address"), result)
        self.assertEqual(get.call_count, 1)

    def test_successful_lookup_cache_uses_normalized_query_language_and_region(self) -> None:
        response = self._response(
            "OK",
            [{
                "formatted_address": "Address, Brno",
                "place_id": "place-id",
                "geometry": {"location": {"lat": 49.2, "lng": 16.6}},
            }],
        )
        service = location_service.LocationService(self.config)
        with patch.object(location_service.requests, "get", return_value=response) as get:
            first = service.resolve("  Address   Brno ")
            second = service.resolve("Address Brno")
        self.assertEqual(first, second)
        self.assertEqual(get.call_count, 1)

        other_region = location_service.LocationService(
            app.MapsConfig("maps-test-key", "us", "ru")
        )
        with patch.object(location_service.requests, "get", return_value=response) as get:
            other_region.resolve("Address Brno")
        self.assertEqual(get.call_args.kwargs["params"]["region"], "us")

    def test_missing_api_key_returns_raw_location_without_http_request(self) -> None:
        service = location_service.LocationService(app.MapsConfig())
        with patch.object(location_service.requests, "get") as get:
            result = service.resolve("  Main   Street ")
        self.assertEqual(result.formatted_address, "Main Street")
        self.assertEqual(result.status, "disabled")
        self.assertIsNone(result.maps_url)
        get.assert_not_called()

    def test_invalid_request_and_transient_failure_are_single_attempt_raw_fallbacks(self) -> None:
        service = location_service.LocationService(self.config)
        invalid_response = self._response("INVALID_REQUEST")
        with patch.object(
            location_service.requests, "get", return_value=invalid_response
        ) as get:
            invalid = service.resolve("Invalid query")
        self.assertEqual(invalid.status, "invalid_request")
        self.assertEqual(invalid.formatted_address, "Invalid query")
        get.assert_called_once()

        with patch.object(
            location_service.requests, "get", side_effect=Timeout
        ) as get:
            failed = service.resolve("Temporary failure")
        self.assertEqual(failed.status, "unavailable")
        self.assertEqual(failed.formatted_address, "Temporary failure")
        get.assert_called_once()

    def test_maps_configuration_defaults_and_empty_key(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GOOGLE_MAPS_API_KEY": "",
                "MAPS_DEFAULT_REGION": "",
                "MAPS_DEFAULT_LANGUAGE": "",
            },
            clear=True,
        ):
            config = app.MapsConfig.from_environment()
        self.assertEqual(config, app.MapsConfig("", "cz", "ru"))


class ScheduleTextTests(unittest.TestCase):
    def _context(
        self, args: list[str], payload: dict[str, object] | None = None
    ) -> tuple[Mock, Mock, Mock, Mock]:
        config = make_config()
        calendar_config = app.CalendarConfig(
            "id", "secret", "refresh", "primary", "Europe/Prague"
        )
        gemini = Mock()
        if payload is not None:
            gemini.models.generate_content.return_value.text = json.dumps(
                payload, ensure_ascii=False
            )
        calendar_client = Mock()
        context = Mock()
        context.args = args
        context.user_data = {}
        context.application.bot_data = {
            "config": config,
            "calendar_config": calendar_config,
            "gemini_client": gemini,
            "calendar_client": calendar_client,
            "location_service": location_service.LocationService(app.MapsConfig()),
        }
        update = Mock()
        update.effective_chat.type = "private"
        update.effective_chat.id = 123
        update.effective_message.reply_text = AsyncMock()
        return update, context, gemini, calendar_client

    def _manual_schedule_at_location(
        self,
    ) -> tuple[Mock, Mock, Mock]:
        update, context, _, calendar_client = self._context([])
        update.effective_message.text = ""
        asyncio.run(telegram_bot.schedule_start(update, context))
        update.effective_message.text = "Встреча"
        asyncio.run(telegram_bot.schedule_title(update, context))
        update.effective_message.text = "2026-12-24"
        asyncio.run(telegram_bot.schedule_date(update, context))
        update.effective_message.text = "14:30"
        asyncio.run(telegram_bot.schedule_time(update, context))
        query = Mock()
        query.data = "schedule:type:meeting"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        result = asyncio.run(telegram_bot.schedule_type(update, context))
        self.assertEqual(result, app.SCHEDULE_LOCATION)
        return update, context, calendar_client

    def _confirm_schedule(self, context: Mock) -> Mock:
        query = Mock()
        query.data = "schedule:confirm:yes"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update = Mock()
        update.callback_query = query
        update.effective_chat.type = "private"
        update.effective_chat.id = 123
        return update

    def test_normalize_location_collapses_spaces_and_maps_empty_values_to_none(self) -> None:
        self.assertEqual(
            scheduling.normalize_location("  улица\t Пушкина \n14  "),
            "улица Пушкина 14",
        )
        for value in (None, "", "  ", "-", "нет", "пропустить", "SKIP"):
            with self.subTest(value=value):
                self.assertIsNone(scheduling.normalize_location(value))
        with self.assertRaisesRegex(ValueError, "200 символов"):
            scheduling.normalize_location("а" * 201)
        with self.assertRaisesRegex(ValueError, "строкой или null"):
            scheduling.normalize_location(123)  # type: ignore[arg-type]

    def test_text_schedule_parses_in_local_context_shows_summary_and_confirms_before_create(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        payload = schedule_result(assumption_note="Дата определена как ближайший будущий день.")
        update, context, gemini, calendar_client = self._context(
            ["завтра", "в", "14:30", "экзамен", "по", "линейной", "алгебре"],
            payload,
        )
        calendar_client.create_event.return_value = {
            "htmlLink": "https://calendar/event"
        }

        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(app.schedule_start(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        instruction = gemini.models.generate_content.call_args.kwargs[
            "config"
        ].system_instruction
        self.assertIn("2026-12-23", instruction)
        self.assertIn("среда", instruction)
        self.assertIn("12:34", instruction)
        self.assertIn("Europe/Prague", instruction)
        self.assertIn("недоверенные данные", instruction)
        self.assertIn("Допущение:", update.effective_message.reply_text.call_args.args[0])
        self.assertIn("Длительность: 1 час", update.effective_message.reply_text.call_args.args[0])
        calendar_client.create_event.assert_not_called()

        query = Mock()
        query.data = "schedule:confirm:yes"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        confirm_update = Mock()
        confirm_update.callback_query = query
        confirm_update.effective_chat.type = "private"
        confirm_update.effective_chat.id = 123
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            result = asyncio.run(app.schedule_confirm(confirm_update, context))
        self.assertEqual(result, ConversationHandler.END)
        calendar_client.create_event.assert_called_once()
        self.assertEqual(
            calendar_client.create_event.call_args.args[1:3],
            ("Экзамен по линейной алгебре", "Экзамен"),
        )
        self.assertEqual(
            calendar_client.create_event.call_args.args[3].strftime("%Y-%m-%d %H:%M"),
            "2026-12-24 14:30",
        )
        self.assertIsNone(calendar_client.create_event.call_args.args[4])

    def test_text_schedule_location_is_shown_and_passed_to_calendar(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        payload = schedule_result(
            title="Встреча",
            event_type="встреча",
            location="улица Пушкина 14",
        )
        update, context, gemini, calendar_client = self._context(
            ["встреча", "на", "улице", "Пушкина", "завтра", "в", "14:30"], payload
        )
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_start(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        self.assertIn(
            "Место: улица Пушкина 14",
            update.effective_message.reply_text.call_args.args[0],
        )
        instruction = gemini.models.generate_content.call_args.kwargs[
            "config"
        ].system_instruction
        self.assertIn("строго необязательное", instruction)
        self.assertIn("НИКОГДА", instruction)
        self.assertIn("Запрещено додумывать", instruction)
        self.assertIn("не выдумывай город", instruction)

        query = Mock()
        query.data = "schedule:confirm:yes"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        confirm_update = Mock()
        confirm_update.callback_query = query
        confirm_update.effective_chat.type = "private"
        confirm_update.effective_chat.id = 123
        matched_response = Mock()
        matched_response.raise_for_status.return_value = None
        matched_response.json.return_value = {
            "status": "OK",
            "results": [{
                "formatted_address": "Příkop 1, Brno, Czechia",
                "place_id": "brno-place",
                "geometry": {"location": {"lat": 49.2, "lng": 16.6}},
            }],
        }
        context.application.bot_data["location_service"] = (
            location_service.LocationService(
                app.MapsConfig("maps-test-key", "cz", "ru")
            )
        )
        with patch.object(
            location_service.requests, "get", return_value=matched_response
        ) as geocode, patch.object(scheduling, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        self.assertEqual(result, ConversationHandler.END)
        self.assertEqual(
            calendar_client.create_event.call_args.args[4],
            "Příkop 1, Brno, Czechia",
        )
        geocode.assert_called_once()
        self.assertIn(
            "https://www.google.com/maps/search/?api=1&query="
            "P%C5%99%C3%ADkop+1%2C+Brno%2C+Czechia&query_place_id=brno-place",
            query.edit_message_text.call_args.args[0],
        )

    def test_zero_results_keeps_raw_calendar_location_and_informs_user(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, _, calendar_client = self._context(
            ["встреча", "на", "улице", "Пушкина", "завтра", "в", "14:30"],
            schedule_result(title="Встреча", event_type="встреча", location="улица Пушкина"),
        )
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            self.assertEqual(
                asyncio.run(telegram_bot.schedule_start(update, context)),
                app.SCHEDULE_CONFIRM,
            )
        query = Mock()
        query.data = "schedule:confirm:yes"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        confirm_update = Mock()
        confirm_update.callback_query = query
        confirm_update.effective_chat.type = "private"
        confirm_update.effective_chat.id = 123
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"status": "ZERO_RESULTS", "results": []}
        context.application.bot_data["location_service"] = location_service.LocationService(
            app.MapsConfig("maps-test-key")
        )
        with patch.object(
            location_service.requests, "get", return_value=response
        ) as geocode, patch.object(scheduling, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        self.assertEqual(calendar_client.create_event.call_args.args[4], "улица Пушкина")
        self.assertIn(
            "Точный адрес не найден",
            query.edit_message_text.call_args.args[0],
        )
        self.assertIn(
            "сохранено исходное место",
            query.edit_message_text.call_args.args[0],
        )
        geocode.assert_called_once()

    def test_calendar_retry_reuses_saved_geocoding_result(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, _, calendar_client = self._context(
            ["встреча", "завтра", "в", "14:30"],
            schedule_result(title="Встреча", event_type="встреча", location="улица Пушкина"),
        )
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.schedule_start(update, context))
        geocoding = Mock()
        geocoding.resolve.return_value = location_service.LocationResult(
            "улица Пушкина, Brno",
            "place-id",
            49.2,
            16.6,
            "https://www.google.com/maps/search/?api=1&query=Brno",
            "google_geocoding",
            "matched",
        )
        context.application.bot_data["location_service"] = geocoding
        calendar_client.create_event.side_effect = [
            RuntimeError("Calendar unavailable"),
            {"htmlLink": "https://calendar/event"},
        ]
        for _ in range(2):
            query = Mock()
            query.data = "schedule:confirm:yes"
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            confirm_update = Mock()
            confirm_update.callback_query = query
            confirm_update.effective_chat.type = "private"
            confirm_update.effective_chat.id = 123
            with patch.object(scheduling, "datetime", frozen_clock(now)):
                asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        geocoding.resolve.assert_called_once_with("улица Пушкина")
        self.assertEqual(calendar_client.create_event.call_count, 2)
        self.assertEqual(
            calendar_client.create_event.call_args.args[4],
            "улица Пушкина, Brno",
        )

    def test_text_schedule_without_location_goes_directly_to_summary_without_payload_location(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, _, calendar_client = self._context(
            ["встреча", "завтра", "в", "14:30"],
            schedule_result(location=None, needs_clarification=False),
        )
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_start(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        self.assertEqual(update.effective_message.reply_text.await_count, 1)
        self.assertIn("Место: не указано", update.effective_message.reply_text.call_args.args[0])
        self.assertNotIn("локацию", update.effective_message.reply_text.call_args.args[0].lower())
        context.application.bot_data["location_service"].resolve = Mock()

        query = Mock()
        query.data = "schedule:confirm:yes"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        confirm_update = Mock()
        confirm_update.callback_query = query
        confirm_update.effective_chat.type = "private"
        confirm_update.effective_chat.id = 123
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        self.assertIsNone(calendar_client.create_event.call_args.args[4])
        context.application.bot_data["location_service"].resolve.assert_not_called()

        config = app.CalendarConfig("id", "secret", "refresh", "primary", "Europe/Prague")
        client = app.CalendarClient(config)
        request = Mock()
        request.execute.return_value = {"id": "event-id"}
        service = Mock()
        service.events.return_value.insert.return_value = request
        client._service = service
        client.create_event(
            "without-location", "Встреча", "Встреча",
            datetime(2027, 1, 1, 9, tzinfo=ZoneInfo("Europe/Prague")), None,
        )
        body = service.events.return_value.insert.call_args.kwargs["body"]
        self.assertNotIn("location", body)
        client.create_event(
            "empty-location", "Встреча", "Встреча",
            datetime(2027, 1, 1, 9, tzinfo=ZoneInfo("Europe/Prague")), "",
        )
        self.assertNotIn(
            "location", service.events.return_value.insert.call_args.kwargs["body"]
        )

    def test_manual_schedule_location_is_summarized_and_passed_to_calendar(self) -> None:
        now = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, calendar_client = self._manual_schedule_at_location()
        update.effective_message.text = "  улица   Пушкина 14 "
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_location(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        self.assertIn(
            "Место: улица Пушкина 14",
            update.effective_message.reply_text.call_args.args[0],
        )
        self.assertEqual(
            [[button.text for button in row] for row in update.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard],
            [["Создать", "Отмена"]],
        )
        confirm_update = self._confirm_schedule(context)
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        self.assertEqual(calendar_client.create_event.call_args.args[4], "улица Пушкина 14")

    def test_manual_schedule_location_can_be_skipped_by_button_or_dash(self) -> None:
        now = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, calendar_client = self._manual_schedule_at_location()
        buttons = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertEqual(
            [button.text for button in buttons.inline_keyboard[0]],
            ["Пропустить", "Отменить ввод"],
        )
        query = Mock()
        query.data = "schedule:location:skip"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_location_skip(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        self.assertIn("Место: не указано", query.edit_message_text.call_args.args[0])
        confirm_update = self._confirm_schedule(context)
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        self.assertIsNone(calendar_client.create_event.call_args.args[4])

        update, context, calendar_client = self._manual_schedule_at_location()
        update.effective_message.text = "-"
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_location(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        self.assertIn(
            "Место: не указано",
            update.effective_message.reply_text.call_args.args[0],
        )
        confirm_update = self._confirm_schedule(context)
        with patch.object(scheduling, "datetime", frozen_clock(now)):
            asyncio.run(telegram_bot.schedule_confirm(confirm_update, context))
        self.assertIsNone(calendar_client.create_event.call_args.args[4])

    def test_cancel_at_manual_location_step_clears_schedule_flow(self) -> None:
        update, context, _ = self._manual_schedule_at_location()
        update.effective_message.text = "/cancel"
        result = asyncio.run(telegram_bot.cancel_schedule(update, context))
        self.assertEqual(result, ConversationHandler.END)
        self.assertNotIn("flows", context.user_data)

    def test_location_updates_are_ignored_for_allowed_and_foreign_chats(self) -> None:
        update, context, _, _ = self._context([])
        update.effective_message.location = Mock()
        asyncio.run(telegram_bot._ignore_location_message(update, context))
        update.effective_message.reply_text.assert_not_awaited()

        update, context, _, _ = self._context([])
        update.effective_chat.id = 456
        update.effective_message.location = Mock()
        asyncio.run(telegram_bot._ignore_location_message(update, context))
        update.effective_message.reply_text.assert_not_awaited()
        self.assertFalse(context.user_data)

    def test_empty_schedule_still_starts_existing_step_by_step_dialog(self) -> None:
        update, context, gemini, _ = self._context([])
        now = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(app.schedule_start(update, context))
        self.assertEqual(result, app.SCHEDULE_TITLE)
        prompt = update.effective_message.reply_text.call_args
        self.assertIn("Для отмены", prompt.args[0])
        self.assertEqual(
            prompt.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            "schedule:cancel",
        )
        gemini.models.generate_content.assert_not_called()

    def test_schedule_method_buttons_offer_prompt_and_manual_flows(self) -> None:
        update, context, gemini, _ = self._context([])
        result = asyncio.run(app.start_command(update, context))
        self.assertIsNone(result)
        markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        self.assertEqual(
            [[button.text for button in row] for row in markup.keyboard],
            [
                [app.SCHEDULE_PROMPT_BUTTON, app.SCHEDULE_MANUAL_BUTTON],
                [app.DELETE_EVENT_BUTTON, app.FIND_BUTTON],
                [app.FX_BUTTON],
            ],
        )

        update, context, _, _ = self._context([])
        context.args = []
        result = asyncio.run(telegram_bot.schedule_start(update, context))
        self.assertEqual(result, app.SCHEDULE_TITLE)
        gemini.models.generate_content.assert_not_called()

    def test_prompt_button_asks_for_text_then_uses_gemini_schedule_parser(self) -> None:
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, gemini, calendar_client = self._context(
            [], schedule_result()
        )
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_prompt_start(update, context))
        self.assertEqual(result, app.SCHEDULE_PROMPT)
        self.assertIn("Опишите событие", update.effective_message.reply_text.call_args.args[0])

        update.effective_message.text = "завтра в 14:30 экзамен по математике"
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(telegram_bot.schedule_prompt_text(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        gemini.models.generate_content.assert_called_once()
        self.assertEqual(
            gemini.models.generate_content.call_args.kwargs["contents"],
            "завтра в 14:30 экзамен по математике",
        )
        self.assertIn(
            "Создать событие?",
            update.effective_message.reply_text.call_args.args[0],
        )
        calendar_client.create_event.assert_not_called()

    def test_post_init_registers_schedule_for_telegram_command_suggestions(self) -> None:
        application = Mock()
        application.bot.set_my_commands = AsyncMock()
        with patch.object(
            telegram_bot, "_start_background_workers", new=AsyncMock()
        ) as start_workers:
            asyncio.run(telegram_bot._post_init(application))

        commands = application.bot.set_my_commands.call_args.args[0]
        self.assertIn("schedule", [command.command for command in commands])
        self.assertIn("find", [command.command for command in commands])
        self.assertIn("cancel", [command.command for command in commands])
        application.bot.set_my_commands.assert_awaited_once()
        start_workers.assert_awaited_once_with(application)

    def test_command_menu_error_does_not_prevent_background_startup(self) -> None:
        application = Mock()
        application.bot.set_my_commands = AsyncMock(
            side_effect=RuntimeError("Telegram API unavailable")
        )
        with patch.object(
            telegram_bot, "_start_background_workers", new=AsyncMock()
        ) as start_workers:
            asyncio.run(telegram_bot._post_init(application))
        start_workers.assert_awaited_once_with(application)

    def test_schedule_response_python_validation_trims_title_and_rejects_bad_fields(self) -> None:
        long_title = "Название" * 40
        parsed = app.parse_schedule_response(
            json.dumps(schedule_result(title=long_title), ensure_ascii=False)
        )
        self.assertEqual(len(parsed["title"]), 200)
        parsed = app.parse_schedule_response(
            json.dumps(
                schedule_result(location="  улица\t Пушкина 14  "),
                ensure_ascii=False,
            )
        )
        self.assertEqual(parsed["location"], "улица Пушкина 14")
        legacy_payload = schedule_result()
        legacy_payload.pop("location")
        self.assertIsNone(
            app.parse_schedule_response(
                json.dumps(legacy_payload, ensure_ascii=False)
            )["location"]
        )
        for values in (
            schedule_result(date="2026-2-03"),
            schedule_result(time="9:30"),
            schedule_result(event_type="work"),
            schedule_result(location=123),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                app.parse_schedule_response(json.dumps(values, ensure_ascii=False))

    def test_clarification_past_and_invalid_responses_do_not_create_events(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
        scenarios = [
            (schedule_result(needs_clarification=True, clarification_question="Уточните время."), "Уточните время."),
            (schedule_result(date="2026-12-23"), "прошло"),
            (schedule_result(date="2026-02-30"), "несуществующая дата"),
            (schedule_result(time="25:10"), "формате ЧЧ:ММ"),
            (schedule_result(event_type="концерт"), "Тип события"),
        ]
        for payload, expected in scenarios:
            with self.subTest(expected=expected):
                update, context, _, calendar_client = self._context(
                    ["встреча", "завтра", "в", "14:30"], payload
                )
                with patch.object(telegram_bot, "datetime", frozen_clock(now)):
                    result = asyncio.run(app.schedule_start(update, context))
                self.assertEqual(result, ConversationHandler.END)
                self.assertIn(
                    expected.lower(),
                    update.effective_message.reply_text.call_args.args[0].lower(),
                )
                calendar_client.create_event.assert_not_called()

    def test_invalid_json_and_gemini_failure_are_handled_without_crashing(self) -> None:
        now = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
        for failure, expected in (
            ("{broken", "Не удалось корректно разобрать текст"),
            (RuntimeError("Gemini unavailable"), "Не удалось разобрать событие"),
        ):
            with self.subTest(expected=expected):
                update, context, gemini, calendar_client = self._context(
                    ["событие"], schedule_result()
                )
                if isinstance(failure, str):
                    gemini.models.generate_content.return_value.text = failure
                else:
                    gemini.models.generate_content.side_effect = failure
                with patch.object(telegram_bot, "datetime", frozen_clock(now)):
                    result = asyncio.run(app.schedule_start(update, context))
                self.assertEqual(result, ConversationHandler.END)
                self.assertIn(
                    expected,
                    update.effective_message.reply_text.call_args.args[0],
                )
                calendar_client.create_event.assert_not_called()

    def test_foreign_chat_is_ignored_and_bot_suffixed_command_arguments_are_accepted(self) -> None:
        update, context, gemini, calendar_client = self._context(
            ["завтра", "в", "14:30"], schedule_result()
        )
        update.effective_chat.id = 456
        result = asyncio.run(app.schedule_start(update, context))
        self.assertEqual(result, ConversationHandler.END)
        update.effective_message.reply_text.assert_not_awaited()
        gemini.models.generate_content.assert_not_called()
        calendar_client.create_event.assert_not_called()

        now = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
        update, context, gemini, _ = self._context(
            ["завтра", "в", "14:30"], schedule_result()
        )
        update.effective_message.text = "/schedule@BotName завтра в 14:30"
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(app.schedule_start(update, context))
        self.assertEqual(result, app.SCHEDULE_CONFIRM)
        gemini.models.generate_content.assert_called_once()

    def test_cancel_clears_text_schedule_confirmation(self) -> None:
        update, context, _, _ = self._context([], None)
        context.user_data["flows"] = {"schedule": {"kind": "schedule", "draft": {
            "draft_id": "draft",
            "title": "Экзамен",
            "date": "2026-12-24",
            "time": "14:30",
            "type": "exam",
        }}}
        now = datetime(2026, 12, 24, 3, 15, tzinfo=ZoneInfo("Europe/Prague"))
        with patch.object(telegram_bot, "datetime", frozen_clock(now)):
            result = asyncio.run(app.cancel_schedule(update, context))
        self.assertEqual(result, ConversationHandler.END)
        self.assertNotIn("flows", context.user_data)
        update.effective_message.reply_text.assert_awaited_once_with(
            "Ввод команды /schedule отменён."
        )

    def test_cancel_button_clears_dialog_and_unauthorized_cancel_is_ignored(self) -> None:
        update, context, _, _ = self._context([], None)
        context.user_data["flows"] = {"schedule": {"kind": "schedule", "draft": {"draft_id": "draft"}}}
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        result = asyncio.run(app.cancel_schedule_callback(update, context))
        self.assertEqual(result, ConversationHandler.END)
        self.assertNotIn("flows", context.user_data)
        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once_with(
            "Ввод команды /schedule отменён."
        )

        update, context, _, _ = self._context([], None)
        update.effective_chat.id = 456
        context.user_data["flows"] = {"schedule": {"kind": "schedule", "draft": {"draft_id": "draft"}}}
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        result = asyncio.run(app.cancel_schedule_callback(update, context))
        self.assertEqual(result, ConversationHandler.END)
        self.assertIn("schedule", context.user_data["flows"])
        query.answer.assert_not_awaited()
        query.edit_message_text.assert_not_awaited()

    def test_test_cli_still_sends_during_quiet_hours_without_reading_env_file(self) -> None:
        class FakeLock:
            def __enter__(self) -> "FakeLock":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        env = {
            "TELEGRAM_TOKEN": "test-token",
            "TELEGRAM_CHAT_ID": "123",
            "QUIET_HOURS_START": "00:00",
            "QUIET_HOURS_END": "06:30",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(
            runtime, "load_dotenv"
        ) as load_dotenv, patch.object(runtime, "configure_logging"), patch.object(
            runtime, "RunLock", side_effect=lambda path: FakeLock()
        ), patch.object(runtime, "run_test_notification") as send_test:
            self.assertEqual(runtime.main(["--test"]), 0)
        load_dotenv.assert_called_once()
        send_test.assert_called_once()


class CursorAndProcessingTests(unittest.TestCase):
    def fake_imap(self, messages: dict[int, bytes] | None = None) -> Mock:
        mail = Mock()
        mail.status.return_value = ("OK", [b"INBOX (UIDVALIDITY 77 UIDNEXT 100)"])
        mail.select.return_value = ("OK", [b""])
        mail.uid.side_effect = lambda command, *args: (
            ("OK", [b"100"]) if command == "search"
            else (
                "OK",
                [(b"1 (BODY[] {20})", (messages or {}).get(int(args[0]), mail_message()), b")")],
            )
        )
        return mail

    def test_init_sets_cursor_without_search_or_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            mail = self.fake_imap()
            with patch.object(
                mail_service.imaplib, "IMAP4_SSL", return_value=mail
            ) as factory, patch.object(
                mail_service, "analyze_email"
            ) as analyze:
                app.check_mail(make_config(), initialize=True, state_path=path)
            factory.assert_called_once_with("imap.gmail.com", 993, timeout=30)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"uidvalidity": 77, "last_uid": 99})
            mail.status.assert_called_once_with("INBOX", "(UIDVALIDITY UIDNEXT)")
            mail.select.assert_not_called()
            mail.logout.assert_called_once()
            analyze.assert_not_called()

    def test_api_error_does_not_advance_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            app.save_cursor(path, app.Cursor(77, 99))
            mail = self.fake_imap({100: mail_message()})
            with patch.object(mail_service.imaplib, "IMAP4_SSL", return_value=mail), patch.object(
                mail_service, "create_gemini_client", return_value=object()
            ), patch.object(mail_service, "analyze_email", side_effect=RuntimeError("API unavailable")):
                app.check_mail(make_config(), state_path=path)
            self.assertEqual(app.read_cursor(path), app.Cursor(77, 99))

    def test_telegram_error_does_not_advance_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            app.save_cursor(path, app.Cursor(77, 99))
            mail = self.fake_imap({100: mail_message()})
            result = {
                "important": True,
                "reason": "Нужно ответить сегодня",
            }
            with patch.object(mail_service.imaplib, "IMAP4_SSL", return_value=mail), patch.object(
                mail_service, "create_gemini_client", return_value=object()
            ), patch.object(mail_service, "analyze_email", return_value=result), patch.object(
                mail_service, "send_telegram_notification", side_effect=RuntimeError("Telegram unavailable")
            ):
                app.check_mail(make_config(), state_path=path)
            self.assertEqual(app.read_cursor(path), app.Cursor(77, 99))

    def test_imap_read_timeout_closes_socket_without_logout_or_cursor_advance(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            app.save_cursor(path, app.Cursor(77, 99))
            before = path.read_text(encoding="utf-8")
            mail = self.fake_imap()

            def timeout_on_fetch(command: str, *args: object) -> tuple[str, list[bytes]]:
                if command == "search":
                    return "OK", [b"100"]
                raise TimeoutError("The read operation timed out")

            mail.uid.side_effect = timeout_on_fetch
            with patch.object(
                mail_service.imaplib, "IMAP4_SSL", return_value=mail
            ), patch.object(mail_service.logger, "warning") as warning:
                with self.assertRaises(TimeoutError):
                    app.check_mail(make_config(), state_path=path)
            mail.shutdown.assert_called_once()
            mail.logout.assert_not_called()
            warning.assert_not_called()
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            self.assertEqual(app.read_cursor(path), app.Cursor(77, 99))

    def test_email_worker_warns_on_timeout_and_runs_next_cycle(self) -> None:
        config = make_config()
        calendar_config = app.CalendarConfig(
            "id", "secret", "refresh", "primary", "Europe/Prague"
        )
        application = Mock()
        application.bot_data = {"calendar_config": calendar_config}
        now = datetime(2026, 12, 24, 10, 0, tzinfo=ZoneInfo("Europe/Prague"))
        with patch.object(workers, "datetime", frozen_clock(now)), patch.object(
            workers.asyncio,
            "to_thread",
            new=AsyncMock(side_effect=[TimeoutError("temporary timeout"), None]),
        ) as to_thread, patch.object(
            workers.asyncio,
            "sleep",
            new=AsyncMock(side_effect=[None, asyncio.CancelledError]),
        ), patch.object(workers.logger, "warning") as warning, patch.object(
            workers.logger, "error"
        ) as error:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(app.email_worker(application, config))
        self.assertEqual(to_thread.await_count, 2)
        warning.assert_called_once()
        error.assert_not_called()


if __name__ == "__main__":
    unittest.main()
