import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, Mock, patch

import tayson_mail as app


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
        parsed = app.BytesParser(policy=app.default).parsebytes(message.as_bytes())
        self.assertEqual(app.extract_text(parsed), "Plain text")

    def test_extract_text_cleans_html_and_truncates(self) -> None:
        message = EmailMessage()
        message.set_content(
            "<html><style>.x { color:red }</style><script>alert(1)</script>"
            "<body><p>Hello&nbsp;world</p></body></html>",
            subtype="html",
        )
        parsed = app.BytesParser(policy=app.default).parsebytes(message.as_bytes())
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
        with patch.object(app.requests, "post", return_value=response) as post:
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
        dst_start = datetime(2027, 3, 28, 1, 30, tzinfo=ZoneInfo("Europe/Prague"))
        client.create_event("dst-draft", "Встреча", "Встреча", dst_start)
        dst_body = service.events.return_value.insert.call_args.kwargs["body"]
        self.assertEqual(dst_body["end"]["dateTime"], "2027-03-28T03:30:00+02:00")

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
        context.user_data = {"schedule_draft": draft}
        context.application.bot_data = {
            "calendar_config": calendar_config,
            "calendar_client": calendar_client,
        }

        result = asyncio.run(app.schedule_confirm(update, context))

        self.assertEqual(result, app.ConversationHandler.END)
        calendar_client.create_event.assert_called_once()
        query.answer.assert_awaited_once()
        query.edit_message_text.assert_awaited_once_with(
            "Событие добавлено: https://calendar/event"
        )
        self.assertNotIn("schedule_draft", context.user_data)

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
            with patch.object(app.imaplib, "IMAP4_SSL", return_value=mail), patch.object(
                app, "analyze_email"
            ) as analyze:
                app.check_mail(make_config(), initialize=True, state_path=path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"uidvalidity": 77, "last_uid": 99})
            mail.status.assert_called_once_with("INBOX", "(UIDVALIDITY UIDNEXT)")
            mail.select.assert_not_called()
            analyze.assert_not_called()

    def test_api_error_does_not_advance_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            app.save_cursor(path, app.Cursor(77, 99))
            mail = self.fake_imap({100: mail_message()})
            with patch.object(app.imaplib, "IMAP4_SSL", return_value=mail), patch.object(
                app, "create_gemini_client", return_value=object()
            ), patch.object(app, "analyze_email", side_effect=RuntimeError("API unavailable")):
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
            with patch.object(app.imaplib, "IMAP4_SSL", return_value=mail), patch.object(
                app, "create_gemini_client", return_value=object()
            ), patch.object(app, "analyze_email", return_value=result), patch.object(
                app, "send_telegram_notification", side_effect=RuntimeError("Telegram unavailable")
            ):
                app.check_mail(make_config(), state_path=path)
            self.assertEqual(app.read_cursor(path), app.Cursor(77, 99))


if __name__ == "__main__":
    unittest.main()
