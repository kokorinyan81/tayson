from __future__ import annotations

import asyncio
import os
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import requests
from telegram.ext import ApplicationHandlerStop

from tayson_app import fx_service, telegram_bot
from tayson_app.find_service import FindResult, RankedPlace
from tayson_app.places_service import MapsConfig, PlaceCandidate, PlacesService
from tayson_app.settings import CalendarConfig, Config, FxConfig


FX_PAYLOAD = {
    "result": "success",
    "time_last_update_utc": "Mon, 28 Dec 2026 12:00:00 +0000",
    "time_next_update_unix": 1_800_000_600,
    "rates": {
        "USD": 1,
        "CZK": 25,
        "EUR": 0.92,
        "UAH": 40,
        "RUB": 90,
        "PLN": 4,
    },
}


def response_with(payload: object = FX_PAYLOAD) -> Mock:
    response = Mock()
    response.raise_for_status = Mock()
    response.json.return_value = payload
    return response


def fx_service_with_rates() -> fx_service.FxService:
    service = fx_service.FxService(FxConfig())
    with patch.object(fx_service.requests, "get", return_value=response_with()):
        service.get_rates()
    return service


class FxInputTests(unittest.TestCase):
    def test_parse_fx_input_forms(self) -> None:
        self.assertEqual(
            fx_service.parse_fx_input("1500 CZK"),
            (Decimal("1500"), "CZK", None),
        )
        self.assertEqual(
            fx_service.parse_fx_input("1500czk"),
            (Decimal("1500"), "CZK", None),
        )
        self.assertEqual(
            fx_service.parse_fx_input("1 500,50 eur"),
            (Decimal("1500.50"), "EUR", None),
        )
        self.assertEqual(
            fx_service.parse_fx_input("50.25 USD"),
            (Decimal("50.25"), "USD", None),
        )
        for text in (
            "1500 CZK UAH",
            "1500 CZK -> RUB",
            "1500 CZK to EUR",
            "1500 CZK в USD",
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    fx_service.parse_fx_input(text),
                    (Decimal("1500"), "CZK", text.split()[-1].upper()),
                )

    def test_parse_fx_input_rejects_invalid_amounts_and_codes_with_examples(self) -> None:
        for text in ("1500", "0 CZK", "-5 EUR", "NaN", "10 US", "10 C2K", ""):
            with self.subTest(text=text), self.assertRaises(fx_service.FxServiceError) as error:
                fx_service.parse_fx_input(text)
            self.assertIn("1500 CZK", str(error.exception))

    def test_formatting_groups_amounts_and_preserves_small_rate_precision(self) -> None:
        self.assertEqual(fx_service.format_amount(Decimal("1234.5")), "1 234.50")
        self.assertEqual(fx_service.format_rate(Decimal("0.04045")), "0.04045")


class FxConversionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = fx_service.FxService(FxConfig())
        self.request = patch.object(
            fx_service.requests, "get", return_value=response_with()
        )
        self.request.start()
        self.addCleanup(self.request.stop)

    def test_cross_currency_conversion_and_identity(self) -> None:
        cases = (
            ("CZK", "UAH", Decimal("1.6")),
            ("CZK", "RUB", Decimal("3.6")),
            ("UAH", "RUB", Decimal("2.25")),
            ("EUR", "CZK", Decimal("25") / Decimal("0.92")),
        )
        for source, target, expected_rate in cases:
            with self.subTest(source=source, target=target):
                result = self.service.convert(Decimal("100"), source, target)
                self.assertAlmostEqual(
                    float(result.direct_rate), float(expected_rate), places=10
                )
                self.assertAlmostEqual(
                    float(result.converted_amount), float(expected_rate * 100), places=8
                )
                self.assertEqual(
                    result.direct_rate * result.inverse_rate,
                    Decimal(1),
                )
                self.assertEqual(result.source_name, "ExchangeRate-API")
                self.assertEqual(result.source_url, "https://www.exchangerate-api.com")
                self.assertFalse(result.is_stale)

        identity = self.service.convert(Decimal("1.2345"), "czk", "CZK")
        self.assertEqual(identity.converted_amount, Decimal("1.2345"))
        self.assertEqual(identity.direct_rate, Decimal(1))
        self.assertEqual(identity.inverse_rate, Decimal(1))

    def test_unknown_currency_and_invalid_amounts_are_rejected(self) -> None:
        with self.assertRaisesRegex(fx_service.FxServiceError, "XYZ"):
            self.service.convert(1, "CZK", "XYZ")
        for amount in (Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("1e20")):
            with self.subTest(amount=amount), self.assertRaises(fx_service.FxServiceError):
                self.service.convert(amount, "CZK", "EUR")


class FxCacheTests(unittest.TestCase):
    def test_cache_hit_ttl_stale_fallback_and_single_attempt(self) -> None:
        now = [1_700_000_000.0]
        service = fx_service.FxService(
            FxConfig(cache_ttl_seconds=60),
            clock=lambda: now[0],
        )
        response = response_with({
            **FX_PAYLOAD,
            "time_next_update_unix": int(now[0]) + 600,
        })
        with patch.object(fx_service.requests, "get", return_value=response) as get:
            initial = service.convert(1, "CZK", "EUR")
            cached = service.convert(1, "CZK", "EUR")
            self.assertFalse(initial.is_stale)
            self.assertFalse(cached.is_stale)
            get.assert_called_once()
            get.assert_called_once_with(FxConfig().api_url, timeout=6)

            now[0] += 61
            get.side_effect = requests.ConnectionError("offline")
            stale = service.convert(1, "CZK", "EUR")
            self.assertTrue(stale.is_stale)
            self.assertEqual(stale.updated_at, initial.updated_at)
            self.assertEqual(get.call_count, 2)

    def test_empty_cache_failure_is_clear_and_does_not_retry(self) -> None:
        service = fx_service.FxService(FxConfig())
        with patch.object(
            fx_service.requests, "get", side_effect=requests.Timeout("offline")
        ) as get, self.assertRaisesRegex(fx_service.FxServiceError, "недоступны"):
            service.convert(1, "CZK", "EUR")
        get.assert_called_once()

    def test_http_error_uses_stale_rates_without_retrying(self) -> None:
        service = fx_service.FxService(FxConfig())
        good = response_with()
        expired_response = response_with()
        expired_response.raise_for_status.side_effect = requests.HTTPError("server error")
        with patch.object(
            fx_service.requests,
            "get",
            side_effect=[good, expired_response],
        ) as get:
            service.convert(1, "CZK", "EUR")
            service._cache = fx_service.RateSnapshot(
                service._cache.rates, service._cache.updated_at, 0
            )
            stale = service.convert(1, "CZK", "EUR")
        self.assertTrue(stale.is_stale)
        self.assertEqual(get.call_count, 2)

    def test_invalid_http_json_or_payload_uses_stale_cache_or_errors_cold(self) -> None:
        service = fx_service.FxService(FxConfig())
        good = response_with()
        bad = response_with({"result": "error"})
        with patch.object(
            fx_service.requests, "get", side_effect=[good, bad]
        ) as get:
            service.convert(1, "CZK", "EUR")
            service.clear_cache()
            with self.assertRaises(fx_service.FxServiceError):
                service.convert(1, "CZK", "EUR")
            self.assertEqual(get.call_count, 2)

        service.clear_cache()
        with patch.object(fx_service.requests, "get", return_value=good) as get:
            service.convert(1, "CZK", "EUR")
            service._cache = fx_service.RateSnapshot(
                service._cache.rates, service._cache.updated_at, 0
            )
            get.return_value = response_with()
            get.return_value.json.side_effect = ValueError("invalid json")
            stale = service.convert(1, "CZK", "EUR")
            self.assertTrue(stale.is_stale)
            get.assert_called()


class FxAnnotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = fx_service.FxService(FxConfig())
        self.http = patch.object(
            fx_service.requests, "get", return_value=response_with()
        )
        self.http.start()
        self.addCleanup(self.http.stop)

    def test_annotation_preserves_comparison_units_and_formats_ranges(self) -> None:
        self.assertEqual(
            fx_service.annotate_czk_prices_with_eur("~40–90 Kč за 100 г", self.service),
            "~40–90 Kč (~1.47–3.31 €) за 100 г",
        )
        self.assertEqual(
            fx_service.annotate_czk_prices_with_eur("~120 Kč / шт.", self.service),
            "~120 Kč (≈ 4.42 €) / шт.",
        )
        self.assertEqual(
            fx_service.annotate_czk_prices_with_eur("1 200 Kč за 1 кг", self.service),
            "1 200 Kč (≈ 44.16 €) за 1 кг",
        )
        self.assertEqual(
            fx_service.annotate_czk_prices_with_eur("45,50 CZK за 100 г", self.service),
            "45,50 CZK (≈ 1.67 €) за 100 г",
        )

    def test_annotation_does_not_duplicate_eur_and_survives_api_failure(self) -> None:
        unchanged = "~40 Kč (≈ 1.47 EUR) за 100 г"
        with patch.object(fx_service.requests, "get") as get:
            self.assertEqual(
                fx_service.annotate_czk_prices_with_eur(unchanged, self.service),
                unchanged,
            )
            get.assert_not_called()

        empty_service = fx_service.FxService(FxConfig())
        with patch.object(
            fx_service.requests, "get", side_effect=requests.ConnectionError("offline")
        ):
            original = "~40–90 Kč за 100 г"
            self.assertEqual(
                fx_service.annotate_czk_prices_with_eur(original, empty_service),
                original,
            )


class FxSettingsTests(unittest.TestCase):
    def test_fx_defaults_and_optional_values(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(FxConfig.from_environment(), FxConfig())
        with patch.dict(
            os.environ,
            {
                "FX_API_URL": "http://localhost/rates",
                "FX_CACHE_TTL_SECONDS": "60",
                "FX_SHOW_EUR_IN_FIND": "false",
            },
            clear=True,
        ):
            self.assertEqual(
                FxConfig.from_environment(),
                FxConfig("http://localhost/rates", 60, False),
            )

    def test_fx_settings_reject_invalid_values(self) -> None:
        for env in (
            {"FX_API_URL": "ftp://example.test/rates"},
            {"FX_API_URL": "https:///missing-host"},
            {"FX_CACHE_TTL_SECONDS": "59"},
            {"FX_CACHE_TTL_SECONDS": "six"},
            {"FX_SHOW_EUR_IN_FIND": "maybe"},
        ):
            with patch.dict(os.environ, env, clear=True), self.subTest(env=env):
                with self.assertRaises(ValueError):
                    FxConfig.from_environment()


def make_config() -> Config:
    return Config("gemini", "", "", "token", "123")


def make_fx_context(args: list[str] | None = None) -> tuple[Mock, Mock, Mock]:
    update = Mock()
    update.effective_chat.type = "private"
    update.effective_chat.id = 123
    update.effective_message.text = ""
    update.effective_message.reply_text = AsyncMock()
    update.callback_query = None
    context = Mock()
    context.args = args or []
    context.user_data = {}
    service = Mock()
    service.convert.return_value = fx_service.FxConversion(
        Decimal("2400.00"),
        Decimal("1.6"),
        Decimal("0.625"),
        "2026-12-28 12:00 UTC",
        "ExchangeRate-API",
        "https://www.exchangerate-api.com",
        False,
    )
    context.application.bot_data = {
        "config": make_config(),
        "fx_config": FxConfig(),
        "fx_service": service,
        "calendar_config": CalendarConfig("id", "secret", "refresh", "primary", "Europe/Prague"),
        "calendar_client": Mock(),
        "places_service": PlacesService(MapsConfig(), "Europe/Prague"),
    }
    return update, context, service


def callback_update(update: Mock, data: str) -> Mock:
    query = Mock()
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    update.callback_query = query
    return query


class FxTelegramTests(unittest.TestCase):
    def test_fx_text_dispatch_stops_other_text_conversations_only_during_fx(self) -> None:
        update, context, _ = make_fx_context()
        context.user_data["flows"] = {
            "fx": {
                "flow": "fx",
                "stage": "input",
                "created_at": datetime.now().timestamp(),
            }
        }
        update.effective_message.text = "not an amount"
        with self.assertRaises(ApplicationHandlerStop):
            asyncio.run(telegram_bot._fx_text_dispatch(update, context))
        self.assertEqual(
            update.effective_message.reply_text.call_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data,
            "fx:c",
        )
        update.effective_message.text = telegram_bot.FIND_BUTTON
        asyncio.run(telegram_bot._fx_text_dispatch(update, context))
        self.assertIn("fx", context.user_data["flows"])

    def test_startup_menu_and_start_share_exchange_button(self) -> None:
        update, context, _ = make_fx_context()
        asyncio.run(telegram_bot.start_command(update, context))
        markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        menu_labels = [
            getattr(button, "text", button)
            for row in markup.keyboard
            for button in row
        ]
        self.assertIn(telegram_bot.FX_BUTTON, menu_labels)
        self.assertTrue(
            all(
                label in menu_labels
                for label in (
                    telegram_bot.SCHEDULE_PROMPT_BUTTON,
                    telegram_bot.SCHEDULE_MANUAL_BUTTON,
                    telegram_bot.DELETE_EVENT_BUTTON,
                    telegram_bot.FIND_BUTTON,
                )
            )
        )

        application = Mock()
        application.bot_data = {"config": make_config()}
        application.bot.set_my_commands = AsyncMock()
        application.bot.send_message = AsyncMock()
        with patch.object(
            telegram_bot, "_start_background_workers", new=AsyncMock()
        ):
            asyncio.run(telegram_bot._post_init(application))
        commands = application.bot.set_my_commands.call_args.args[0]
        self.assertIn("fx", [command.command for command in commands])
        startup_menu = application.bot.send_message.call_args.kwargs["reply_markup"]
        self.assertIn(
            telegram_bot.FX_BUTTON,
            [
                getattr(button, "text", button)
                for row in startup_menu.keyboard
                for button in row
            ],
        )

    def test_two_step_exchange_filters_source_and_reuses_amount(self) -> None:
        update, context, service = make_fx_context()
        asyncio.run(telegram_bot.fx_start(update, context))
        update.effective_message.text = "1500 CZK"
        asyncio.run(telegram_bot.fx_text(update, context))
        flow = context.user_data["flows"]["fx"]
        self.assertEqual((flow["amount"], flow["from_code"]), ("1500", "CZK"))

        target_markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        target_buttons = [
            button
            for row in target_markup.inline_keyboard
            for button in row
        ]
        self.assertNotIn("CZK", [button.text for button in target_buttons])
        self.assertTrue(
            all(len(button.callback_data.encode("utf-8")) <= 64 for button in target_buttons)
        )

        query = callback_update(update, "fx:t:UAH")
        asyncio.run(telegram_bot.fx_callback(update, context))
        response = query.edit_message_text.call_args
        self.assertIn("<b>1 500.00 CZK ≈ 2 400.00 UAH</b>", response.args[0])
        self.assertIn("1 UAH = 0.625 CZK", response.args[0])
        self.assertIn("ExchangeRate-API", response.args[0])
        self.assertIn("Справочный курс без комиссии и спреда банка.", response.args[0])
        self.assertEqual(response.kwargs["parse_mode"], "HTML")
        service.convert.assert_called_once_with(Decimal("1500"), "CZK", "UAH")

        result_markup = response.kwargs["reply_markup"]
        result_buttons = [
            button for row in result_markup.inline_keyboard for button in row
        ]
        self.assertEqual(result_buttons[0].callback_data, "fx:again")
        self.assertTrue(
            all(len(button.callback_data.encode("utf-8")) <= 64 for button in result_buttons)
        )
        query = callback_update(update, "fx:again")
        asyncio.run(telegram_bot.fx_callback(update, context))
        again_markup = query.edit_message_text.call_args.kwargs["reply_markup"]
        again_codes = [
            button.text for row in again_markup.inline_keyboard for button in row
        ]
        self.assertNotIn("CZK", again_codes)
        self.assertEqual(context.user_data["flows"]["fx"]["amount"], "1500")

    def test_single_line_command_converts_immediately(self) -> None:
        update, context, service = make_fx_context(["1500", "CZK", "RUB"])
        asyncio.run(telegram_bot.fx_command(update, context))
        service.convert.assert_called_once_with(Decimal("1500"), "CZK", "RUB")
        self.assertIn(
            "1 500.00 CZK",
            update.effective_message.reply_text.call_args.args[0],
        )
        self.assertEqual(
            update.effective_message.reply_text.call_args.kwargs["parse_mode"],
            "HTML",
        )

    def test_command_two_step_and_manual_target_code(self) -> None:
        update, context, service = make_fx_context(["1500", "CZK"])
        asyncio.run(telegram_bot.fx_command(update, context))
        self.assertEqual(context.user_data["flows"]["fx"]["stage"], "target")
        update.effective_message.text = "PLN"
        asyncio.run(telegram_bot.fx_text(update, context))
        service.convert.assert_called_once_with(Decimal("1500"), "CZK", "PLN")

        update, context, service = make_fx_context()
        context.user_data["flows"] = {
            "fx": {
                "flow": "fx",
                "stage": "input",
                "created_at": datetime.now().timestamp(),
            }
        }
        update.effective_message.text = "1500 CZK RUB"
        asyncio.run(telegram_bot.fx_text(update, context))
        service.convert.assert_called_once_with(Decimal("1500"), "CZK", "RUB")

    def test_stale_callback_cancel_and_foreign_chat(self) -> None:
        update, context, service = make_fx_context()
        context.user_data["flows"] = {
            "fx": {
                "flow": "fx",
                "stage": "target",
                "amount": "1",
                "from_code": "CZK",
                "created_at": datetime.now().timestamp() - 301,
            }
        }
        query = callback_update(update, "fx:t:UAH")
        asyncio.run(telegram_bot.fx_callback(update, context))
        self.assertIn("Сессия обмена устарела", query.edit_message_text.call_args.args[0])
        service.convert.assert_not_called()

        context.user_data["flows"] = {
            "fx": {"flow": "fx", "stage": "input", "created_at": datetime.now().timestamp()}
        }
        callback_update(update, "fx:c")
        asyncio.run(telegram_bot.fx_callback(update, context))
        self.assertNotIn("flows", context.user_data)

        context.user_data["flows"] = {
            "fx": {"flow": "fx", "stage": "input", "created_at": datetime.now().timestamp()}
        }
        asyncio.run(telegram_bot.cancel_schedule(update, context))
        self.assertNotIn("flows", context.user_data)
        self.assertEqual(
            update.effective_message.reply_text.call_args.args[0],
            "Обмен отменён.",
        )

        context.user_data["flows"] = {
            "fx": {"flow": "fx", "stage": "input", "created_at": datetime.now().timestamp()}
        }
        update.effective_chat.id = 456
        update.effective_message.reply_text.reset_mock()
        asyncio.run(telegram_bot.fx_command(update, context))
        self.assertIn("fx", context.user_data["flows"])
        update.effective_message.reply_text.assert_not_awaited()

    def test_fx_does_not_wait_for_quiet_hours_and_menu_commands_clear_flow(self) -> None:
        update, context, _ = make_fx_context()
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                fixed = datetime(2026, 12, 28, 3, 0)
                return fixed if tz is None else fixed.replace(tzinfo=tz)  # type: ignore[arg-type]

        with patch.object(telegram_bot, "datetime", FrozenDateTime):
            asyncio.run(telegram_bot.fx_command(update, context))
        self.assertIn("fx", context.user_data["flows"])

        context.user_data["flows"]["fx"]["created_at"] = datetime.now().timestamp()
        asyncio.run(telegram_bot.start_command(update, context))
        self.assertNotIn("fx", context.user_data.get("flows", {}))

        context.args = []
        context.user_data = {
            "flows": {
                "fx": {
                    "flow": "fx",
                    "stage": "input",
                    "created_at": datetime.now().timestamp(),
                }
            }
        }
        asyncio.run(telegram_bot.schedule_start(update, context))
        self.assertNotIn("fx", context.user_data.get("flows", {}))

        context.user_data = {
            "flows": {
                "fx": {
                    "flow": "fx",
                    "stage": "input",
                    "created_at": datetime.now().timestamp(),
                }
            }
        }
        context.application.bot_data["calendar_client"].list_events_in_range.return_value = []
        asyncio.run(telegram_bot.delete_start(update, context))
        self.assertNotIn("fx", context.user_data.get("flows", {}))

        context.user_data = {
            "flows": {
                "fx": {
                    "flow": "fx",
                    "stage": "input",
                    "created_at": datetime.now().timestamp(),
                }
            }
        }
        update.effective_message.text = telegram_bot.FIND_BUTTON
        asyncio.run(telegram_bot._fx_text_dispatch(update, context))
        asyncio.run(telegram_bot.find_start(update, context))
        self.assertNotIn("fx", context.user_data.get("flows", {}))

    def test_find_rendering_can_disable_eur_annotation(self) -> None:
        candidate = PlaceCandidate(
            "place",
            "Магазин",
            "Адрес",
            49.2,
            16.6,
            100,
            "https://maps.example",
            None,
            (),
            None,
            None,
        )
        result = FindResult(
            "ok",
            (RankedPlace(candidate, "~40–90 Kč за 100 г", "Подходит."),),
        )
        service = Mock()
        rendered = telegram_bot._format_find_results(
            result, service, show_eur=False
        )
        self.assertIn("~40–90 Kč за 100 г", rendered)
        service.convert.assert_not_called()


if __name__ == "__main__":
    unittest.main()
