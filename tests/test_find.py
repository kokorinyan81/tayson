from __future__ import annotations

import asyncio
import json
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from requests import HTTPError, Timeout

from tayson_app import find_service, places_service, telegram_bot
from tayson_app.find_service import FindService
from tayson_app.places_service import PlaceCandidate, PlacesService
from tayson_app.settings import Config, MapsConfig


ALLOWED_FIELD_MASK = (
    "places.id,places.displayName,places.formattedAddress,"
    "places.shortFormattedAddress,places.location,places.googleMapsUri,"
    "places.businessStatus,places.types,places.primaryType,"
    "places.primaryTypeDisplayName"
)


def candidate(
    place_id: str,
    name: str | None = None,
    distance: float = 100,
    status: str | None = "OPERATIONAL",
) -> PlaceCandidate:
    return PlaceCandidate(
        place_id=place_id,
        name=name or place_id,
        address=f"{place_id} street",
        lat=49.2,
        lng=16.6,
        distance_m=distance,
        google_maps_uri=f"https://www.google.com/maps/place/{place_id}",
        business_status=status,
        types=("store",),
        primary_type="hardware_store",
        primary_type_label="Магазин инструментов",
    )


def place_payload(
    place_id: str = "p1",
    *,
    name: str = "Магазин",
    lat: float = 49.2,
    lng: float = 16.6,
    status: str = "OPERATIONAL",
    uri: str = "https://www.google.com/maps/place/p1",
) -> dict[str, object]:
    return {
        "id": place_id,
        "displayName": {"text": name},
        "formattedAddress": "Большая улица 1",
        "shortFormattedAddress": "Улица 1",
        "location": {"latitude": lat, "longitude": lng},
        "googleMapsUri": uri,
        "businessStatus": status,
        "types": ["store", "hardware_store"],
        "primaryType": "hardware_store",
        "primaryTypeDisplayName": {"text": "Магазин инструментов"},
    }


def http_response(places: list[dict[str, object]]) -> Mock:
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"places": places}
    return response


def plan_json(**overrides: object) -> str:
    plan: dict[str, object] = {
        "specialty_query": "železářství",
        "mass_market_query": "Action",
        "city_budget_query": "OBI",
        "budget_price_range": "~40–90 Kč",
        "mid_price_range": "~100–250 Kč",
        "price_unit": "1 ks",
        "is_too_vague": False,
        "clarification_question": "",
        "general_note": "Обычно это продают в хозяйственных магазинах.",
    }
    if overrides.get("is_too_vague") is True:
        for key in (
            "specialty_query",
            "mass_market_query",
            "city_budget_query",
            "budget_price_range",
            "mid_price_range",
            "price_unit",
        ):
            plan[key] = None
    plan.update(overrides)
    return json.dumps(plan, ensure_ascii=False)


def rank_json(selected: list[dict[str, object]], note: str = "") -> str:
    roles = ("nearest", "near_budget", "balanced", "city_budget")
    selected_with_roles = []
    for index, item in enumerate(selected):
        ranked = dict(item)
        ranked.setdefault("role", roles[index % len(roles)])
        selected_with_roles.append(ranked)
    return json.dumps(
        {"selected": selected_with_roles, "overall_note": note}, ensure_ascii=False
    )


class PlacesServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = MapsConfig("maps-secret", "cz", "ru")
        self.service = PlacesService(self.config, "Europe/Prague")

    def test_text_search_uses_only_pro_mask_and_correct_location_bias(self) -> None:
        response = http_response([place_payload()])
        with patch.object(places_service.requests, "post", return_value=response) as post:
            result = self.service.search_text("železářství", 49.195, 16.607)
        self.assertEqual(places_service.PLACES_FIELD_MASK, ALLOWED_FIELD_MASK)
        self.assertNotIn(" ", places_service.PLACES_FIELD_MASK)
        for forbidden in (
            "places.rating", "places.userRatingCount",
            "places.regularOpeningHours", "places.currentOpeningHours",
            "places.priceLevel", "places.priceRange", "places.websiteUri",
            "places.reviews",
        ):
            self.assertNotIn(forbidden, places_service.PLACES_FIELD_MASK)
        self.assertEqual(result.status, "ok")
        request = post.call_args
        self.assertEqual(request.args[0], places_service.PLACES_SEARCH_URL)
        self.assertEqual(request.kwargs["headers"]["X-Goog-FieldMask"], ALLOWED_FIELD_MASK)
        self.assertEqual(
            request.kwargs["json"]["locationBias"]["circle"],
            {
                "center": {"latitude": 49.195, "longitude": 16.607},
                "radius": 5000.0,
            },
        )
        self.assertEqual(request.kwargs["json"]["regionCode"], "CZ")
        self.assertEqual(request.kwargs["json"]["pageSize"], 10)

    def test_closed_permanently_is_filtered_temporary_is_marked_and_sorted(self) -> None:
        response = http_response([
            place_payload("closed", status="CLOSED_PERMANENTLY", lat=49.21),
            place_payload("far", lat=49.3),
            place_payload("temporary", status="CLOSED_TEMPORARILY", lat=49.201),
            place_payload("temporary", status="OPERATIONAL", lat=49.2),
        ])
        with patch.object(places_service.requests, "post", return_value=response):
            result = self.service.search_text("store", 49.2, 16.6)
        self.assertEqual([item.place_id for item in result.candidates], ["temporary", "far"])
        self.assertEqual(result.candidates[0].business_status, "CLOSED_TEMPORARILY")
        from tayson_app.find_service import FindResult, RankedPlace

        self.assertIn(
            "Временно закрыто",
            telegram_bot._format_find_results(FindResult(
                "ok", (RankedPlace(result.candidates[0], "цена неизвестна", "Комментарий."),)
            )),
        )

    def test_haversine_distance(self) -> None:
        self.assertAlmostEqual(
            places_service.haversine_distance_m(0, 0, 0, 1), 111_194.9, delta=1
        )
        self.assertEqual(places_service.haversine_distance_m(49, 16, 49, 16), 0)

    def test_missing_api_key_and_failures_do_not_retry(self) -> None:
        missing_key = PlacesService(MapsConfig(), "Europe/Prague")
        with patch.object(places_service.requests, "post") as post:
            self.assertEqual(missing_key.search_text("shops", 49, 16).status, "disabled")
        post.assert_not_called()

        for failure in (
            HTTPError("429 rate limit"),
            HTTPError("503 service unavailable"),
            Timeout("timed out"),
        ):
            with self.subTest(failure=type(failure).__name__):
                response = Mock()
                response.raise_for_status.side_effect = failure
                with patch.object(
                    places_service.requests, "post", return_value=response
                ) as post:
                    result = self.service.search_text(str(failure), 49, 16)
                self.assertEqual(result.status, "unavailable")
                post.assert_called_once()

    def test_cache_uses_rounded_coordinates_and_normalized_query(self) -> None:
        response = http_response([place_payload()])
        with patch.object(places_service.requests, "post", return_value=response) as post:
            first = self.service.search_text("  Hardware  Store ", 49.2001, 16.6001)
            second = self.service.search_text("hardware store", 49.2002, 16.6002)
        self.assertEqual(first, second)
        post.assert_called_once()

    def test_cache_key_distinguishes_local_and_city_radii(self) -> None:
        response = http_response([place_payload()])
        with patch.object(places_service.requests, "post", return_value=response) as post:
            local = self.service.search_text("hardware", 49.2, 16.6)
            city = self.service.search_text(
                "hardware", 49.2, 16.6, radius_meters=20000
            )
        self.assertEqual(local.status, "ok")
        self.assertEqual(city.status, "ok")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [call.kwargs["json"]["locationBias"]["circle"]["radius"] for call in post.call_args_list],
            [5000.0, 20000.0],
        )

    def test_daily_limit_blocks_new_uncached_search_but_cache_is_free(self) -> None:
        service = PlacesService(
            MapsConfig("key", "cz", "ru", find_daily_limit=1),
            "Europe/Prague",
        )
        with patch.object(
            places_service.requests, "post", return_value=http_response([place_payload()])
        ) as post:
            first = service.search_text("same", 49.2, 16.6)
            cached = service.search_text("same", 49.2, 16.6)
            blocked = service.search_text("different", 49.2, 16.6)
        self.assertEqual(first.status, "ok")
        self.assertEqual(cached.status, "ok")
        self.assertEqual(blocked.status, "daily_limit")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(service.daily_count, 1)

    def test_maps_url_fallback_is_encoded_and_temporary_places_are_retained(self) -> None:
        payload = place_payload("id/with spaces", name="A & B")
        payload.pop("googleMapsUri")
        response = http_response([payload])
        with patch.object(places_service.requests, "post", return_value=response):
            found = self.service.search_text("store", 49.2, 16.6).candidates[0]
        self.assertEqual(
            found.google_maps_uri,
            "https://www.google.com/maps/search/?api=1&query=A+%26+B&"
            "query_place_id=id%2Fwith+spaces",
        )


class FindServiceTests(unittest.TestCase):
    @staticmethod
    def _gemini(*answers: str) -> Mock:
        client = Mock()
        client.models.generate_content.side_effect = [
            Mock(text=answer) for answer in answers
        ]
        return client

    def test_plan_prompt_has_no_coordinates_and_vague_request_skips_places(self) -> None:
        client = self._gemini(plan_json(is_too_vague=True, clarification_question="Что именно?"))
        places = PlacesService(MapsConfig("key"), "Europe/Prague")
        service = FindService(places, client, "gemini-3.5-flash-lite")
        with patch.object(places_service.requests, "post") as post:
            result = service.find("что-то", 49.1951, 16.6068)
        call = client.models.generate_content.call_args.kwargs
        self.assertEqual(call["contents"], "что-то")
        self.assertIn("cz", call["config"].system_instruction)
        self.assertIn("русском", call["config"].system_instruction)
        self.assertIn("100 g", call["config"].system_instruction)
        self.assertIn("ценой именно за эту единицу", call["config"].system_instruction)
        self.assertNotIn("49.1951", str(call))
        self.assertNotIn("16.6068", str(call))
        self.assertEqual(result.status, "clarification")
        post.assert_not_called()

    def test_regular_plan_requires_both_price_ranges(self) -> None:
        payload = json.loads(plan_json())
        payload["budget_price_range"] = None
        with self.assertRaises(ValueError):
            find_service.parse_find_plan(json.dumps(payload))

    def test_invalid_regular_plan_does_not_skip_required_price_contract(self) -> None:
        client = self._gemini(plan_json(budget_price_range=None))
        service = FindService(
            PlacesService(MapsConfig("key"), "Europe/Prague"), client, "model"
        )
        with patch.object(places_service.requests, "post") as post:
            result = service.find("отвертка", 49.2, 16.6)
        self.assertEqual(result.status, "planning_error")
        post.assert_not_called()

    def test_three_queries_return_four_unique_roles_and_price_fallbacks(self) -> None:
        client = self._gemini(
            plan_json(
                specialty_query="výtvarné potřeby",
                mass_market_query="Pepco",
                city_budget_query="Action",
                price_unit="100 g",
            ),
            rank_json([
                {"role": "nearest", "index": 0, "price_hint": "", "comment": "Близко."},
                {"role": "near_budget", "index": 1, "price_hint": "", "comment": "Доступно."},
                {"role": "balanced", "index": 2, "price_hint": "", "comment": "Профильный выбор."},
                {"role": "city_budget", "index": 3, "price_hint": "", "comment": "Бюджетно."},
            ]),
        )
        config = MapsConfig("key", find_radius_meters=5000, find_city_radius_meters=20000)
        service = FindService(
            PlacesService(config, "Europe/Prague"),
            client,
            "gemini-3.5-flash-lite",
        )
        responses = [
            http_response([
                place_payload("nearest", name="Closest", lat=49.2001),
                place_payload("balanced", name="Art shop", lat=49.21),
            ]),
            http_response([place_payload("budget", name="Pepco", lat=49.202)]),
            http_response([place_payload("city", name="Action", lat=49.3)]),
        ]
        with patch.object(places_service.requests, "post", side_effect=responses) as post:
            result = service.find("глина для лепки", 49.2, 16.6)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(
            [call.kwargs["json"]["textQuery"] for call in post.call_args_list],
            ["výtvarné potřeby", "Pepco", "Action"],
        )
        self.assertEqual(
            [call.kwargs["json"]["locationBias"]["circle"]["radius"] for call in post.call_args_list],
            [5000.0, 5000.0, 20000.0],
        )
        self.assertEqual(
            [place.role for place in result.places],
            ["nearest", "near_budget", "balanced", "city_budget"],
        )
        self.assertEqual(
            [place.candidate.place_id for place in result.places],
            ["nearest", "budget", "balanced", "city"],
        )
        self.assertEqual(
            result.places[1].price_hint, "~40–90 Kč за 100 г, дискаунтер"
        )
        self.assertEqual(
            result.places[2].price_hint, "~100–250 Kč за 100 г, средний сегмент"
        )
        rank_contents = client.models.generate_content.call_args_list[1].kwargs["contents"]
        self.assertNotIn("latitude", rank_contents)
        self.assertNotIn("longitude", rank_contents)
        self.assertIn('"price_unit":"100 g"', rank_contents)
        for request in post.call_args_list:
            self.assertEqual(
                request.kwargs["headers"]["X-Goog-FieldMask"], ALLOWED_FIELD_MASK
            )

    def test_identical_query_and_radius_pairs_are_deduplicated(self) -> None:
        client = self._gemini(
            plan_json(
                specialty_query="Action",
                mass_market_query=" action ",
                city_budget_query="ACTION",
            ),
            rank_json([{"role": "nearest", "index": 0, "price_hint": "", "comment": "Есть."}]),
        )
        service = FindService(
            PlacesService(MapsConfig("key"), "Europe/Prague"),
            client,
            "model",
        )
        with patch.object(places_service.requests, "post", return_value=http_response([
            place_payload("action", name="Action")
        ])) as post:
            result = service.find("дрель", 49.2, 16.6)
        self.assertEqual(result.status, "ok")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [call.kwargs["json"]["locationBias"]["circle"]["radius"] for call in post.call_args_list],
            [5000.0, 20000.0],
        )

    def test_fewer_than_four_unique_places_are_shown_without_duplicates(self) -> None:
        client = self._gemini(
            plan_json(),
            rank_json([
                {"role": "nearest", "index": 0, "price_hint": "", "comment": "Близко."},
                {"role": "near_budget", "index": 0, "price_hint": "", "comment": "Бюджетно."},
                {"role": "balanced", "index": 0, "price_hint": "", "comment": "Баланс."},
                {"role": "city_budget", "index": 0, "price_hint": "", "comment": "По городу."},
            ]),
        )
        service = FindService(
            PlacesService(MapsConfig("key"), "Europe/Prague"), client, "model"
        )
        same_place = http_response([place_payload("shared", name="One store")])
        with patch.object(
            places_service.requests,
            "post",
            side_effect=[same_place, http_response([]), http_response([])],
        ):
            result = service.find("глина", 49.2, 16.6)
        self.assertEqual(len(result.places), 1)
        self.assertEqual(result.places[0].candidate.place_id, "shared")
        self.assertEqual(result.places[0].role, "nearest")

    def test_no_places_skips_ranking_gemini_call(self) -> None:
        client = self._gemini(plan_json())
        service = FindService(
            PlacesService(MapsConfig("key"), "Europe/Prague"),
            client,
            "model",
        )
        with patch.object(
            places_service.requests, "post",
            side_effect=[http_response([]), http_response([]), http_response([])],
        ) as post:
            result = service.find("something", 49.2, 16.6)
        self.assertEqual(result.status, "not_found")
        self.assertEqual(post.call_count, 3)
        client.models.generate_content.assert_called_once()

    def test_ranker_rejects_duplicate_place_ids_and_respects_slot_limit(self) -> None:
        places = [candidate(str(index), distance=index * 20) for index in range(6)]
        sources = {
            place.place_id: {"specialty", "mass_market", "city_budget"}
            for place in places
        }
        client = self._gemini(
            rank_json([
                {"role": "nearest", "index": 0, "price_hint": "", "comment": "Ближайший."},
                {"role": "near_budget", "index": 0, "price_hint": "", "comment": "Повтор."},
                {"role": "balanced", "index": 1, "price_hint": "", "comment": "Баланс."},
                {"role": "city_budget", "index": 2, "price_hint": "", "comment": "Город."},
            ]),
        )
        ranked, _ = find_service.rank_find_results(
            "инструмент",
            places,
            "~40–90 Kč",
            "~100–250 Kč",
            "1 ks",
            2,
            candidate_sources=sources,
            local_radius_meters=1000,
            city_radius_meters=2000,
            client=client,
            model="model",
        )
        self.assertEqual(
            [item.candidate.place_id for item in ranked], ["0", "1"]
        )
        self.assertEqual(ranked[0].role, "nearest")

    def test_planner_or_rank_failure_falls_back_without_inventing_price(self) -> None:
        client = Mock()
        client.models.generate_content.side_effect = RuntimeError("Gemini unavailable")
        service = FindService(PlacesService(MapsConfig("key"), "Europe/Prague"), client, "model")
        with patch.object(
            places_service.requests,
            "post",
            return_value=http_response([place_payload("near", lat=49.2001)]),
        ) as post:
            result = service.find("шуруповерт", 49.2, 16.6)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(
            [item.candidate.place_id for item in result.places], ["near"]
        )
        self.assertEqual(result.places[0].price_hint, "")
        self.assertEqual(post.call_args.kwargs["json"]["textQuery"], "шуруповерт")

    def test_rank_failure_uses_plan_price_range(self) -> None:
        client = self._gemini(plan_json(), "{broken")
        service = FindService(
            PlacesService(MapsConfig("key"), "Europe/Prague"), client, "model"
        )
        with patch.object(
            places_service.requests,
            "post",
            side_effect=[
                http_response([place_payload("specialty", name="Art shop")]),
                http_response([]),
                http_response([]),
            ],
        ):
            result = service.find("глина для лепки", 49.2, 16.6)
        self.assertEqual(len(result.places), 1)
        self.assertEqual(
            result.places[0].price_hint,
            "~100–250 Kč за штуку, средний сегмент",
        )


class FindTelegramTests(unittest.TestCase):
    def setUp(self) -> None:
        self.update = Mock()
        self.update.effective_chat.type = "private"
        self.update.effective_chat.id = 123
        self.update.effective_message.text = ""
        self.update.effective_message.reply_text = AsyncMock()
        self.context = Mock()
        self.context.user_data = {}
        self.context.args = []
        self.context.application.bot_data = {
            "config": Config("gemini-key", "", "", "telegram", "123"),
            "calendar_config": Mock(timezone_name="Europe/Prague"),
            "places_service": PlacesService(
                MapsConfig("maps-key"), "Europe/Prague"
            ),
            "calendar_client": Mock(),
            "gemini_client": Mock(),
        }

    def test_start_keyboard_has_location_request_and_find_command_reminds(self) -> None:
        asyncio.run(telegram_bot.start_command(self.update, self.context))
        markup = self.update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        button = next(
            button for row in markup.keyboard for button in row
            if getattr(button, "text", button) == "Find"
        )
        self.assertEqual(button.text, "Find")
        self.assertIsNone(button.request_location)
        self.update.effective_message.text = "Find"
        asyncio.run(telegram_bot.find_start(self.update, self.context))
        choices = self.update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        location_button = choices.keyboard[0][0]
        self.assertEqual(location_button.text, "Отправить локацию")
        self.assertTrue(location_button.request_location)
        self.assertEqual(choices.keyboard[0][1].text, "Ввести вручную")
        self.update.effective_message.text = "/find@BotName"
        asyncio.run(telegram_bot.find_command(self.update, self.context))
        self.assertIn(
            "не прикрепляет геопозицию",
            self.update.effective_message.reply_text.call_args.args[0],
        )

    def test_location_starts_find_without_logging_coordinates_and_warns_on_low_accuracy(self) -> None:
        location = Mock()
        location.latitude = 49.1951
        location.longitude = 16.6068
        location.horizontal_accuracy = 600
        self.update.effective_message.location = location
        self.context.user_data["flows"] = {
            "find": {"flow": "find", "stage": "choice", "created_at": datetime.now().timestamp()}
        }
        with patch.object(telegram_bot.logger, "info") as log:
            asyncio.run(telegram_bot._ignore_location_message(self.update, self.context))
        flow = self.context.user_data["flows"]["find"]
        self.assertEqual(flow["flow"], "find")
        self.assertEqual((flow["lat"], flow["lng"]), (49.1951, 16.6068))
        self.assertEqual(flow["accuracy"], 600)
        log.assert_called_once_with("Получена геопозиция Telegram")
        self.assertNotIn("49.1951", str(log.call_args))
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("±600 м", prompt)
        self.assertIn("Точная геопозиция", prompt)
        markup = self.update.effective_message.reply_text.call_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "find:cancel")

    def test_missing_key_and_foreign_chat_do_not_store_find_flow(self) -> None:
        self.context.application.bot_data["places_service"] = PlacesService(
            MapsConfig(), "Europe/Prague"
        )
        self.update.effective_message.text = "Find"
        asyncio.run(telegram_bot.find_start(self.update, self.context))
        self.assertNotIn("flows", self.context.user_data)
        self.assertIn("не настроен", self.update.effective_message.reply_text.call_args.args[0])

        self.context.user_data.clear()
        self.context.application.bot_data["places_service"] = PlacesService(
            MapsConfig("key"), "Europe/Prague"
        )
        self.update.effective_chat.id = 456
        self.update.effective_message.location = Mock(latitude=49, longitude=16)
        self.context.user_data["flows"] = {
            "find": {"flow": "find", "stage": "choice"}
        }
        self.update.effective_message.reply_text.reset_mock()
        asyncio.run(telegram_bot._ignore_location_message(self.update, self.context))
        self.assertIn("find", self.context.user_data["flows"])
        self.update.effective_message.reply_text.assert_not_awaited()

    def test_invalid_coordinates_are_rejected(self) -> None:
        self.update.effective_message.location = Mock(latitude=91, longitude=16)
        self.context.user_data["flows"] = {
            "find": {"flow": "find", "stage": "choice", "created_at": datetime.now().timestamp()}
        }
        asyncio.run(telegram_bot._ignore_location_message(self.update, self.context))
        self.assertEqual(self.context.user_data["flows"]["find"]["stage"], "choice")
        self.assertIn("некорректная", self.update.effective_message.reply_text.call_args.args[0])

    def test_find_text_expires_ttl_and_cancel_or_switch_clears_flow(self) -> None:
        class Clock(datetime):
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                return datetime(2026, 12, 24, 3, 0, tzinfo=ZoneInfo("Europe/Prague"))

        self.context.user_data["flows"] = {
            "find": {"flow": "find", "lat": 49.2, "lng": 16.6, "created_at": 1}
        }
        self.update.effective_message.text = "отвертка"
        with patch.object(telegram_bot, "datetime", Clock):
            asyncio.run(telegram_bot.find_text(self.update, self.context))
        self.assertNotIn("flows", self.context.user_data)
        self.assertIn("истекло", self.update.effective_message.reply_text.call_args.args[0])

        self.context.user_data["flows"] = {"find": {"flow": "find"}}
        self.update.effective_message.text = "/cancel"
        asyncio.run(telegram_bot.cancel_schedule(self.update, self.context))
        self.assertNotIn("flows", self.context.user_data)

        for switch in ("start", "schedule", "delete"):
            self.context.user_data["flows"] = {"find": {"flow": "find"}}
            self.update.effective_message.text = ""
            if switch == "start":
                asyncio.run(telegram_bot.start_command(self.update, self.context))
            elif switch == "schedule":
                asyncio.run(telegram_bot.schedule_start(self.update, self.context))
            else:
                self.context.application.bot_data["calendar_client"].list_events_in_range.return_value = []
                asyncio.run(telegram_bot.delete_start(self.update, self.context))
            self.assertNotIn("find", self.context.user_data.get("flows", {}), switch)

    def test_inline_cancel_clears_flow_and_find_runs_during_quiet_hours(self) -> None:
        query = Mock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        self.update.callback_query = query
        self.context.user_data["flows"] = {"find": {"flow": "find"}}
        asyncio.run(telegram_bot.find_cancel_callback(self.update, self.context))
        self.assertNotIn("flows", self.context.user_data)

        self.context.user_data["flows"] = {
            "find": {
                "flow": "find",
                "stage": "item",
                "lat": 49.2,
                "lng": 16.6,
                "created_at": datetime.now().timestamp(),
            }
        }
        self.update.effective_message.text = "что-то"
        self.context.application.bot_data["gemini_client"].models.generate_content.return_value.text = (
            plan_json(is_too_vague=True, clarification_question="Что именно?")
        )
        with patch.object(
            telegram_bot, "datetime",
            type("Clock", (datetime,), {
                "now": classmethod(lambda cls, tz=None: datetime(2026, 12, 24, 3, 0))
            }),
        ):
            asyncio.run(telegram_bot.find_text(self.update, self.context))
        self.assertEqual(self.update.effective_message.reply_text.call_args.args[0], "Что именно?")

    def test_find_text_sends_results_and_clears_active_flow(self) -> None:
        from tayson_app.find_service import FindResult, RankedPlace

        result = FindResult(
            "ok",
            (RankedPlace(candidate("local"), "~80–350 Kč", "Есть нужный ассортимент."),),
        )
        service = Mock()
        service.find.return_value = result
        self.context.application.bot_data["places_service"] = service
        self.context.user_data["flows"] = {
            "find": {
                "flow": "find",
                "stage": "item",
                "lat": 49.2,
                "lng": 16.6,
                "created_at": datetime.now().timestamp(),
            }
        }
        self.update.effective_message.text = "отвертка"
        with patch.object(telegram_bot, "FindService", return_value=service):
            asyncio.run(telegram_bot.find_text(self.update, self.context))
        service.find.assert_called_once_with("отвертка", 49.2, 16.6)
        self.assertNotIn("flows", self.context.user_data)
        self.assertIn(
            '<a href="https://www.google.com/maps/place/local">Открыть в Google Maps</a>',
            self.update.effective_message.reply_text.call_args.args[0],
        )

    def test_manual_address_geocodes_then_searches_using_resolved_coordinates(self) -> None:
        from tayson_app.location_service import LocationResult
        from tayson_app.find_service import FindResult, RankedPlace

        self.update.effective_message.text = "Find"
        asyncio.run(telegram_bot.find_start(self.update, self.context))
        self.assertEqual(self.context.user_data["flows"]["find"]["stage"], "choice")

        self.update.effective_message.text = "Ввести вручную"
        asyncio.run(telegram_bot.find_text(self.update, self.context))
        self.assertEqual(self.context.user_data["flows"]["find"]["stage"], "address")

        geocoder = Mock()
        geocoder.resolve.return_value = LocationResult(
            "Zličín, Praha", "place-id", 50.055, 14.290, None,
            "google_geocoding", "matched",
        )
        self.context.application.bot_data["location_service"] = geocoder
        self.update.effective_message.text = "zlicin"
        asyncio.run(telegram_bot.find_text(self.update, self.context))
        geocoder.resolve.assert_called_once_with("zlicin")
        self.assertEqual(self.context.user_data["flows"]["find"]["stage"], "item")
        self.assertIn("Zličín, Praha", self.update.effective_message.reply_text.call_args.args[0])

        places = Mock()
        self.context.application.bot_data["places_service"] = places
        places.config = MapsConfig("maps-key")
        places.find.return_value = FindResult(
            "ok", (RankedPlace(candidate("shop"), "~100 Kč", "Магазин рядом."),)
        )
        self.update.effective_message.text = "отвертка"
        with patch.object(telegram_bot, "FindService", return_value=places):
            asyncio.run(telegram_bot.find_text(self.update, self.context))
        places.find.assert_called_once_with("отвертка", 50.055, 14.290)
        self.assertNotIn("flows", self.context.user_data)

    def test_manual_address_without_geocode_match_keeps_address_prompt_active(self) -> None:
        from tayson_app.location_service import LocationResult

        self.context.user_data["flows"] = {
            "find": {
                "flow": "find",
                "stage": "address",
                "created_at": datetime.now().timestamp(),
            }
        }
        geocoder = Mock()
        geocoder.resolve.return_value = LocationResult(
            "zlicin", None, None, None, None, "google_geocoding", "zero_results"
        )
        self.context.application.bot_data["location_service"] = geocoder
        self.update.effective_message.text = "zlicin"
        asyncio.run(telegram_bot.find_text(self.update, self.context))
        self.assertEqual(self.context.user_data["flows"]["find"]["stage"], "address")
        self.assertIn("Не удалось определить", self.update.effective_message.reply_text.call_args.args[0])

    def test_html_output_escapes_external_fields(self) -> None:
        from tayson_app.find_service import FindResult, RankedPlace

        place = candidate("id&", "<Tool & wrench_>")
        result = FindResult(
            "ok",
            (RankedPlace(place, "price < 3 & 4", "A < B & C"),),
        )
        rendered = telegram_bot._format_find_results(result)
        self.assertIn("&lt;Tool &amp; wrench_&gt;", rendered)
        self.assertIn("price &lt; 3 &amp; 4", rendered)
        self.assertIn("A &lt; B &amp; C", rendered)
        self.assertIn("id&amp;", rendered)
        self.assertIn("_", rendered)
        self.assertIn("проверьте их в магазине или по ссылке", rendered)
        self.assertNotIn("ориентир по цене не определён", rendered)

    def test_city_budget_slot_shows_role_distance_and_single_price_note(self) -> None:
        from tayson_app.find_service import FindResult, RankedPlace

        result = FindResult(
            "ok",
            (
                RankedPlace(
                    candidate("city", distance=8400),
                    "~40–90 Kč, дискаунтер",
                    "Бюджетный вариант.",
                    "city_budget",
                ),
            ),
        )
        rendered = telegram_bot._format_find_results(result)
        self.assertIn("Самый бюджетный по городу", rendered)
        self.assertIn("8.4 км — по городу", rendered)
        self.assertEqual(rendered.count("Цены приблизительные"), 1)

        no_price = telegram_bot._format_find_results(
            FindResult("ok", (RankedPlace(candidate("no-price"), "", "Вариант."),))
        )
        self.assertNotIn("Цена:", no_price)
        self.assertNotIn("Цены приблизительные", no_price)

    def test_price_hint_adds_eur_after_kc_without_changing_comparison_unit(self) -> None:
        from tayson_app.find_service import FindResult, RankedPlace
        from tayson_app.fx_service import FxService
        from tayson_app.settings import FxConfig

        result = FindResult(
            "ok",
            (
                RankedPlace(
                    candidate("eur-price"),
                    "~40–90 Kč за 100 г",
                    "Цена за стандартную единицу.",
                ),
            ),
        )
        response = Mock()
        response.raise_for_status = Mock()
        response.json.return_value = {
            "result": "success",
            "rates": {"USD": 1, "CZK": 25, "EUR": 0.92},
            "time_last_update_utc": "Mon, 28 Dec 2026 12:00:00 +0000",
            "time_next_update_unix": 1_800_000_600,
        }
        service = FxService(FxConfig())
        with patch("tayson_app.fx_service.requests.get", return_value=response):
            rendered = telegram_bot._format_find_results(result, service)
        self.assertIn(
            "~40–90 Kč (~1.47–3.31 €) за 100 г",
            rendered,
        )


class FindSettingsTests(unittest.TestCase):
    def test_defaults_validation_and_result_clamping(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                MapsConfig.from_environment(),
                MapsConfig("", "cz", "ru", 5000, 4, 30, 1800, 20000),
            )
        with patch.dict(
            os.environ,
            {
                "FIND_RADIUS_METERS": "50000",
                "FIND_CITY_RADIUS_METERS": "50000",
                "FIND_MAX_RESULTS": "99",
                "FIND_DAILY_LIMIT": "1",
                "FIND_CACHE_TTL_SECONDS": "0",
            },
            clear=True,
        ):
            config = MapsConfig.from_environment()
        self.assertEqual(config.find_max_results, 4)
        self.assertEqual(config.find_radius_meters, 50000)
        self.assertEqual(config.find_city_radius_meters, 50000)
        self.assertEqual(config.find_daily_limit, 1)
        self.assertEqual(config.find_cache_ttl_seconds, 0)
        for variable, value in (
            ("FIND_RADIUS_METERS", "99"),
            ("FIND_RADIUS_METERS", "50001"),
            ("FIND_CITY_RADIUS_METERS", "999"),
            ("FIND_CITY_RADIUS_METERS", "50001"),
            ("FIND_DAILY_LIMIT", "0"),
            ("FIND_CACHE_TTL_SECONDS", "-1"),
        ):
            with patch.dict(os.environ, {variable: value}, clear=True):
                with self.subTest(variable=variable), self.assertRaises(ValueError):
                    MapsConfig.from_environment()
        with patch.dict(
            os.environ,
            {"FIND_RADIUS_METERS": "10000", "FIND_CITY_RADIUS_METERS": "5000"},
            clear=True,
        ), self.assertRaisesRegex(ValueError, "не меньше FIND_RADIUS_METERS"):
            MapsConfig.from_environment()
        with patch.dict(
            os.environ,
            {"FIND_RADIUS_METERS": "3500", "FIND_CITY_RADIUS_METERS": "12500"},
            clear=True,
        ):
            config = MapsConfig.from_environment()
        self.assertEqual(config.find_radius_meters, 3500)
        self.assertEqual(config.find_city_radius_meters, 12500)


if __name__ == "__main__":
    unittest.main()
