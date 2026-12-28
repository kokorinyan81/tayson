from __future__ import annotations

import asyncio
import html
import json
import math
import re
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from .logging_utils import logger, _safe_error
from .calendar_service import CalendarEvent
from .location_service import LocationResult, LocationService
from .mail import create_gemini_client
from .find_service import FindResult, FindService
from .fx_service import (
    FxService,
    FxServiceError,
    annotate_czk_prices_with_eur,
    format_amount,
    format_rate,
    parse_fx_input,
)
from .places_service import PlaceCandidate, PlacesService
from .scheduling import (
    EVENT_TYPES,
    EVENT_TYPE_INPUTS,
    analyze_schedule_text,
    analyze_delete_text,
    filter_events_for_delete,
    normalize_location,
    parse_scheduled_start,
    schedule_usage_hint,
)
from .settings import (
    DEFAULT_CALENDAR_POLL_INTERVAL,
    DEFAULT_EMAIL_POLL_INTERVAL,
    CalendarConfig,
    Config,
    FxConfig,
    MapsConfig,
    _poll_interval,
)
from .workers import _start_background_workers, _stop_background_workers

(
    SCHEDULE_TITLE,
    SCHEDULE_DATE,
    SCHEDULE_TIME,
    SCHEDULE_TYPE,
    SCHEDULE_LOCATION,
    SCHEDULE_CONFIRM,
    SCHEDULE_PROMPT,
) = range(7)
SCHEDULE_PROMPT_BUTTON = "🧠 По описанию"
SCHEDULE_MANUAL_BUTTON = "✍️ Вручную"
DELETE_EVENT_BUTTON = "🗑 Удалить событие"
FIND_BUTTON = "Find"
FX_BUTTON = "Обмен"
FIND_LOCATION_BUTTON = "Отправить локацию"
FIND_MANUAL_BUTTON = "Ввести вручную"
FX_FLOW_TTL_SECONDS = 300
FX_TARGET_CURRENCIES = ("CZK", "EUR", "USD", "UAH", "RUB")
FX_STALE_SESSION_MESSAGE = "Сессия обмена устарела, нажмите «Обмен» или отправьте /fx."


def _schedule_method_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [SCHEDULE_PROMPT_BUTTON, SCHEDULE_MANUAL_BUTTON],
            [DELETE_EVENT_BUTTON, FIND_BUTTON],
            [FX_BUTTON],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите действие",
    )

def _authorized_private_chat(update: Update, config: Config) -> bool:
    chat = update.effective_chat
    try:
        allowed_chat_id = int(config.telegram_chat_id)
    except ValueError:
        logger.error("TELEGRAM_CHAT_ID должен быть числом")
        return False
    return bool(chat and chat.type == "private" and chat.id == allowed_chat_id)


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Отменить ввод", callback_data="schedule:cancel")]]
    )


def _schedule_flow(context: ContextTypes.DEFAULT_TYPE) -> dict[str, object]:
    flows = context.user_data.setdefault("flows", {})
    flow = flows.setdefault("schedule", {"kind": "schedule"})
    return flow


def _schedule_draft(context: ContextTypes.DEFAULT_TYPE) -> dict[str, object] | None:
    flows = context.user_data.get("flows")
    flow = flows.get("schedule") if isinstance(flows, dict) else None
    draft = flow.get("draft") if isinstance(flow, dict) else None
    return draft if isinstance(draft, dict) else None


def _set_schedule_draft(
    context: ContextTypes.DEFAULT_TYPE, draft: dict[str, object]
) -> None:
    _schedule_flow(context)["draft"] = draft


def _clear_schedule_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    flows = context.user_data.get("flows")
    if isinstance(flows, dict):
        flows.pop("schedule", None)
        if not flows:
            context.user_data.pop("flows", None)


def _delete_flow(context: ContextTypes.DEFAULT_TYPE) -> dict[str, object] | None:
    flows = context.user_data.get("flows")
    flow = flows.get("delete") if isinstance(flows, dict) else None
    return flow if isinstance(flow, dict) else None


def _clear_delete_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    flows = context.user_data.get("flows")
    if isinstance(flows, dict):
        flows.pop("delete", None)
        if not flows:
            context.user_data.pop("flows", None)


def _clear_find_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    flows = context.user_data.get("flows")
    if isinstance(flows, dict):
        flows.pop("find", None)
        if not flows:
            context.user_data.pop("flows", None)


def _clear_fx_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    flows = context.user_data.get("flows")
    if isinstance(flows, dict):
        flows.pop("fx", None)
        if not flows:
            context.user_data.pop("flows", None)


def _find_flow(context: ContextTypes.DEFAULT_TYPE) -> dict[str, object] | None:
    flows = context.user_data.get("flows")
    flow = flows.get("find") if isinstance(flows, dict) else None
    return flow if isinstance(flow, dict) and flow.get("flow") == "find" else None


def _store_delete_events(
    context: ContextTypes.DEFAULT_TYPE, events: list[CalendarEvent]
) -> str:
    token = uuid.uuid4().hex[:16]
    flows = context.user_data.setdefault("flows", {})
    flows["delete"] = {
        "kind": "delete",
        "token": token,
        "events": events[:15],
        "deleting": False,
    }
    return token


def _delete_event_button_label(event: CalendarEvent) -> str:
    if event.is_all_day:
        when = event.start.strftime("%d.%m (весь день)")
    else:
        when = event.start.strftime("%d.%m %H:%M")
    title = event.summary.replace("\n", " ").strip()
    return f"{when} — {title}"[:64]


def _delete_selection_keyboard(
    events: list[CalendarEvent], token: str
) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(
            _delete_event_button_label(event),
            callback_data=f"del:p:{token}:{index}",
        )]
        for index, event in enumerate(events[:15])
    ]
    buttons.append([InlineKeyboardButton("Отмена", callback_data="del:c:" + token)])
    return InlineKeyboardMarkup(buttons)


def _delete_confirmation(event: CalendarEvent, timezone_name: str) -> str:
    if event.is_all_day:
        when = f"{event.start:%d.%m.%Y} (весь день)"
    else:
        when = f"{event.start:%d.%m.%Y %H:%M} ({timezone_name})"
    text = f"Удалить событие?\nНазвание: {event.summary}\nДата и время: {when}"
    if event.location:
        text += f"\nМесто: {event.location}"
    if event.is_recurring:
        text += "\nЭто повторяющееся событие — будет удалена только эта запись."
    return text


def _delete_confirmation_keyboard(token: str, index: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Удалить", callback_data=f"del:y:{token}:{index}"),
        InlineKeyboardButton("Отмена", callback_data=f"del:c:{token}"),
    ]])


async def _delete_confirmation_callback(
    query: Any,
    flow: dict[str, object],
    index: int,
    timezone_name: str,
) -> None:
    events = flow.get("events")
    if not isinstance(events, list) or not 0 <= index < len(events):
        raise ValueError("Некорректный индекс события удаления")
    event = events[index]
    await query.edit_message_text(
        _delete_confirmation(event, timezone_name),
        reply_markup=_delete_confirmation_keyboard(str(flow["token"]), index),
    )


def _location_prompt_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Пропустить", callback_data="schedule:location:skip"),
        InlineKeyboardButton("Отменить ввод", callback_data="schedule:cancel"),
    ]])


def _confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Создать", callback_data="schedule:confirm:yes"),
        InlineKeyboardButton("Отмена", callback_data="schedule:confirm:no"),
    ]])


def _schedule_summary(
    draft: dict[str, object], starts_at: datetime, timezone_name: str
) -> str:
    location = draft.get("location") or "не указано"
    text = (
        f"Создать событие?\nНазвание: {draft['title']}\n"
        f"Тип: {EVENT_TYPES[str(draft['type'])]}\n"
        f"Начало: {starts_at.strftime('%Y-%m-%d %H:%M')} ({timezone_name})\n"
        f"Место: {location}\n"
        "Длительность: 1 час"
    )
    if draft.get("assumption_note"):
        text += f"\nДопущение: {draft['assumption_note']}"
    return text


async def _ignore_location_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    message = update.effective_message
    if message is None or message.location is None:
        return
    flow = _find_flow(context)
    if flow is None or flow.get("stage") != "choice":
        return
    logger.info("Получена геопозиция Telegram")
    places: PlacesService | None = context.application.bot_data.get("places_service")
    if places is None:
        return
    if not places.config.api_key:
        await message.reply_text(
            "Поиск мест пока не настроен: добавьте GOOGLE_MAPS_API_KEY и включите Places API (New).",
            reply_markup=_schedule_method_keyboard(),
        )
        return
    try:
        lat = float(message.location.latitude)
        lng = float(message.location.longitude)
    except (TypeError, ValueError, AttributeError):
        await message.reply_text("Не удалось прочитать координаты. Попробуйте отправить геопозицию ещё раз.")
        return
    if not (
        math.isfinite(lat)
        and math.isfinite(lng)
        and -90 <= lat <= 90
        and -180 <= lng <= 180
    ):
        await message.reply_text("Получена некорректная геопозиция. Попробуйте ещё раз.")
        return
    accuracy_value = getattr(message.location, "horizontal_accuracy", None)
    try:
        accuracy = float(accuracy_value) if accuracy_value is not None else None
    except (TypeError, ValueError):
        accuracy = None
    if accuracy is not None and (not math.isfinite(accuracy) or accuracy < 0):
        accuracy = None
    flow.update({"lat": lat, "lng": lng, "accuracy": accuracy, "stage": "item"})
    await _ask_find_item(message, accuracy)


def _find_choice_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(FIND_LOCATION_BUTTON, request_location=True),
                FIND_MANUAL_BUTTON,
            ]
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="Выберите способ",
    )


async def _ask_find_item(
    message: Any, accuracy: float | None
) -> None:
    if accuracy is None:
        prompt = (
            "Локация получена. Что ищем поблизости? Напишите название товара или услуги "
            "(например: отвертка)."
        )
    else:
        prompt = (
            f"Локация получена (±{accuracy:g} м). Что ищем поблизости? "
            "Напишите название товара или услуги (например: отвертка)."
        )
    if accuracy is not None and accuracy > 500:
        prompt += (
            "\nДля более точного поиска включите «Точная геопозиция» в настройках iPhone: "
            "Настройки → Конфиденциальность и безопасность → Службы геолокации → Telegram."
        )
    await message.reply_text(prompt, reply_markup=_find_cancel_keyboard())


async def find_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    _clear_fx_flow(context)
    _clear_schedule_flow(context)
    _clear_delete_flow(context)
    _clear_find_flow(context)
    places: PlacesService = context.application.bot_data["places_service"]
    if not places.config.api_key:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Поиск мест пока не настроен: добавьте GOOGLE_MAPS_API_KEY и включите Places API (New).",
                reply_markup=_schedule_method_keyboard(),
            )
        return
    context.user_data.setdefault("flows", {})["find"] = {
        "flow": "find",
        "stage": "choice",
        "created_at": datetime.now().timestamp(),
    }
    if update.effective_message:
        await update.effective_message.reply_text(
            "Как указать место для поиска?",
            reply_markup=_find_choice_keyboard(),
        )


def _find_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Отмена", callback_data="find:cancel")]]
    )


def _distance_label(distance_m: float) -> str:
    if distance_m < 1000:
        return f"{round(distance_m):.0f} м"
    return f"{distance_m / 1000:.1f} км"


def _format_find_results(
    result: FindResult,
    fx_service: FxService | None = None,
    *,
    show_eur: bool = True,
) -> str:
    if not result.places:
        return "Рядом подходящих мест не найдено."
    sections: list[str] = []
    role_labels = {
        "nearest": "Ближайший",
        "near_budget": "Самый бюджетный рядом",
        "balanced": "Баланс (средний вариант)",
        "city_budget": "Самый бюджетный по городу",
    }
    has_price = False
    for index, ranked in enumerate(result.places[:4], start=1):
        candidate: PlaceCandidate = ranked.candidate
        name = html.escape(candidate.name)
        address = html.escape(candidate.address)
        distance = html.escape(_distance_label(candidate.distance_m))
        comment = html.escape(ranked.comment)
        uri = html.escape(candidate.google_maps_uri, quote=True)
        role_label = html.escape(role_labels.get(ranked.role, "Подходящий вариант"))
        distance_note = f"{distance} — по городу" if ranked.role == "city_budget" else distance
        status_note = (
            "\n   Временно закрыто — проверьте статус в Google Maps."
            if candidate.business_status == "CLOSED_TEMPORARILY"
            else ""
        )
        price_line = ""
        if ranked.price_hint:
            has_price = True
            price_hint = ranked.price_hint
            if show_eur and fx_service is not None:
                price_hint = annotate_czk_prices_with_eur(price_hint, fx_service)
            price_line = f"Цена: {html.escape(price_hint)}\n"
        sections.append(
            f'{index}. <b>{role_label}</b>: <b>{name}</b> — {distance_note}\n'
            f"{address}{status_note}\n{price_line}{comment}\n"
            f'<a href="{uri}">Открыть в Google Maps</a>'
        )
    if result.overall_note:
        sections.append(html.escape(result.overall_note))
    if result.general_note:
        sections.append(html.escape(result.general_note))
    if has_price:
        sections.append(
            "Цены приблизительные за указанную единицу сравнения и по сегменту "
            "магазина; цена упаковки, наличие и точный ценник могут отличаться — "
            "проверьте их в магазине или по ссылке."
        )
    return "\n\n".join(sections)


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    _clear_fx_flow(context)
    _clear_find_flow(context)
    if update.effective_message:
        await update.effective_message.reply_text(
            "Telegram не прикрепляет геопозицию к текстовой команде. Нажмите Find "
            "на клавиатуре, затем выберите отправку геопозиции или ввод адреса.",
            reply_markup=_schedule_method_keyboard(),
        )


async def find_cancel_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    _clear_find_flow(context)
    await query.edit_message_text("Поиск мест отменён.")


async def find_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    flow = _find_flow(context)
    message = update.effective_message
    if flow is None or message is None or not message.text:
        return
    try:
        created_at = float(flow.get("created_at", 0))
    except (TypeError, ValueError):
        created_at = 0
    if datetime.now().timestamp() - created_at > 300:
        _clear_find_flow(context)
        await message.reply_text("Время ожидания истекло. Нажмите кнопку Find и начните поиск заново.")
        return
    item_text = message.text.strip()
    stage = flow.get("stage")
    if stage == "choice":
        if item_text == FIND_MANUAL_BUTTON:
            flow["stage"] = "address"
            await message.reply_text(
                "Введите адрес или название района/города (например: Zlicin).",
                reply_markup=_find_cancel_keyboard(),
            )
        else:
            await message.reply_text(
                "Выберите «Отправить локацию» или «Ввести вручную».",
                reply_markup=_find_choice_keyboard(),
            )
        return
    if stage == "address":
        maps: MapsConfig = context.application.bot_data["places_service"].config
        if not maps.api_key:
            _clear_find_flow(context)
            await message.reply_text("Поиск адреса пока не настроен: отсутствует GOOGLE_MAPS_API_KEY.")
            return
        try:
            location_result: LocationResult = await asyncio.to_thread(
                context.application.bot_data["location_service"].resolve,
                item_text,
            )
        except Exception as error:
            logger.error("Не удалось определить адрес для /find: %s", _safe_error(error))
            location_result = LocationResult(
                item_text, None, None, None, None, "google_geocoding", "unavailable"
            )
        if (
            location_result.status != "matched"
            or location_result.lat is None
            or location_result.lng is None
            or not math.isfinite(location_result.lat)
            or not math.isfinite(location_result.lng)
            or not -90 <= location_result.lat <= 90
            or not -180 <= location_result.lng <= 180
        ):
            await message.reply_text(
                "Не удалось определить это место. Попробуйте другой адрес или название "
                "района/города.",
                reply_markup=_find_cancel_keyboard(),
            )
            return
        flow.update({
            "lat": location_result.lat,
            "lng": location_result.lng,
            "stage": "item",
        })
        await message.reply_text(
            f"Место найдено: {location_result.formatted_address}. "
            "Что ищем поблизости? Напишите название товара или услуги.",
            reply_markup=_find_cancel_keyboard(),
        )
        return
    if stage != "item":
        _clear_find_flow(context)
        await message.reply_text("Сценарий поиска истёк. Нажмите Find, чтобы начать заново.")
        return
    if not item_text:
        await message.reply_text("Напишите, что найти поблизости.")
        return
    try:
        lat, lng = float(flow["lat"]), float(flow["lng"])
    except (KeyError, TypeError, ValueError):
        _clear_find_flow(context)
        await message.reply_text("Сессия поиска повреждена. Нажмите кнопку Find заново.")
        return
    config: Config = context.application.bot_data["config"]
    client = context.application.bot_data.get("gemini_client")
    if client is None:
        try:
            client = create_gemini_client(config)
        except Exception as error:
            logger.error("Не удалось создать Gemini-клиент для /find: %s", _safe_error(error, config))
            _clear_find_flow(context)
            await message.reply_text("Поиск сейчас недоступен. Попробуйте позже.")
            return
        context.application.bot_data["gemini_client"] = client
    find_service = FindService(
        context.application.bot_data["places_service"], client, config.gemini_model
    )
    try:
        result = await asyncio.to_thread(find_service.find, item_text, lat, lng)
    except Exception as error:
        logger.error("Ошибка поиска мест: %s", _safe_error(error, config))
        result = FindResult("unavailable")
    finally:
        _clear_find_flow(context)

    messages = {
        "disabled": "Поиск мест пока не настроен. Проверьте GOOGLE_MAPS_API_KEY и Places API (New).",
        "daily_limit": "Дневной лимит поиска мест исчерпан. Попробуйте завтра.",
        "unavailable": "Сервис поиска мест временно недоступен. Попробуйте позже.",
        "planning_error": "Не удалось подготовить план поиска. Попробуйте позже.",
        "not_found": "Рядом подходящих мест не найдено.",
    }
    if result.status == "clarification":
        await message.reply_text(result.clarification_question)
    elif result.status in messages:
        await message.reply_text(messages[result.status])
    else:
        rendered = await asyncio.to_thread(
            _format_find_results,
            result,
            context.application.bot_data.get("fx_service"),
            show_eur=getattr(
                context.application.bot_data.get("fx_config"),
                "show_eur_in_find",
                True,
            ),
        )
        await message.reply_text(
            rendered,
            parse_mode="HTML",
        )


def _get_fx_flow(context: ContextTypes.DEFAULT_TYPE) -> dict[str, object] | None:
    flows = context.user_data.get("flows")
    flow = flows.get("fx") if isinstance(flows, dict) else None
    if not isinstance(flow, dict) or flow.get("flow") != "fx":
        return None
    try:
        created_at = float(flow.get("created_at", 0))
    except (TypeError, ValueError):
        created_at = 0
    if datetime.now().timestamp() - created_at >= FX_FLOW_TTL_SECONDS:
        _clear_fx_flow(context)
        return None
    return flow


def _touch_fx_flow(flow: dict[str, object]) -> None:
    flow["created_at"] = datetime.now().timestamp()


def _fx_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Отмена", callback_data="fx:c")]]
    )


def _fx_target_keyboard(source: str) -> InlineKeyboardMarkup:
    targets = [code for code in FX_TARGET_CURRENCIES if code != source]
    rows = [
        [
            InlineKeyboardButton(code, callback_data=f"fx:t:{code}")
            for code in targets[index:index + 2]
        ]
        for index in range(0, len(targets), 2)
    ]
    rows.append([InlineKeyboardButton("Отмена", callback_data="fx:c")])
    return InlineKeyboardMarkup(rows)


def _fx_result_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("В другую валюту", callback_data="fx:again"),
            InlineKeyboardButton("Закрыть", callback_data="fx:c"),
        ]]
    )


def _fx_service(context: ContextTypes.DEFAULT_TYPE) -> FxService:
    service = context.application.bot_data.get("fx_service")
    if service is not None and callable(getattr(service, "convert", None)):
        return service
    service = FxService(context.application.bot_data.get("fx_config"))
    context.application.bot_data["fx_service"] = service
    return service


async def _fx_prompt_input(message: Any) -> None:
    await message.reply_text(
        "Введите сумму и код валюты (например: `1500 CZK` или `50 EUR`). "
        "Можно сразу в одну строку: `1500 CZK UAH`.",
        parse_mode="Markdown",
        reply_markup=_fx_cancel_keyboard(),
    )


async def _fx_prompt_targets(message: Any, flow: dict[str, object]) -> None:
    source = str(flow["from_code"])
    await message.reply_text(
        f"Выберите целевую валюту для {html.escape(source)} или введите любой "
        "3-буквенный код вручную (например, PLN, GBP, HUF, RON, CHF).",
        parse_mode="HTML",
        reply_markup=_fx_target_keyboard(source),
    )


def _store_fx_input(
    context: ContextTypes.DEFAULT_TYPE,
    amount: Decimal,
    from_code: str,
) -> dict[str, object]:
    flows = context.user_data.setdefault("flows", {})
    flow: dict[str, object] = {
        "flow": "fx",
        "stage": "target",
        "amount": str(amount),
        "from_code": from_code,
        "created_at": datetime.now().timestamp(),
    }
    flows["fx"] = flow
    return flow


async def _show_fx_conversion(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    target: str,
) -> None:
    flow = _get_fx_flow(context)
    if flow is None:
        query = update.callback_query
        if query is not None:
            await query.edit_message_text(FX_STALE_SESSION_MESSAGE)
        elif update.effective_message:
            await update.effective_message.reply_text(FX_STALE_SESSION_MESSAGE)
        return
    try:
        amount = Decimal(str(flow["amount"]))
        source = str(flow["from_code"])
        result = await asyncio.to_thread(
            _fx_service(context).convert, amount, source, target
        )
    except FxServiceError as error:
        flow["stage"] = "target"
        _touch_fx_flow(flow)
        message = update.effective_message
        query = update.callback_query
        text = html.escape(str(error))
        markup = _fx_target_keyboard(str(flow.get("from_code", "")))
        if query is not None:
            await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=markup
            )
        elif message is not None:
            await message.reply_text(text, parse_mode="HTML", reply_markup=markup)
        return
    except (KeyError, InvalidOperation, ValueError):
        _clear_fx_flow(context)
        query = update.callback_query
        if query is not None:
            await query.edit_message_text(FX_STALE_SESSION_MESSAGE)
        elif update.effective_message:
            await update.effective_message.reply_text(FX_STALE_SESSION_MESSAGE)
        return

    flow["stage"] = "result"
    _touch_fx_flow(flow)
    stale_note = (
        " (из кэша, обновление временно недоступно)" if result.is_stale else ""
    )
    response = (
        f"<b>{format_amount(amount)} {html.escape(source)} ≈ "
        f"{format_amount(result.converted_amount)} {html.escape(target)}</b>\n"
        f"Курс: 1 {html.escape(source)} = {format_rate(result.direct_rate)} "
        f"{html.escape(target)} · 1 {html.escape(target)} = "
        f"{format_rate(result.inverse_rate)} {html.escape(source)}\n"
        f'Источник: <a href="{html.escape(result.source_url, quote=True)}">'
        f"{html.escape(result.source_name)}</a> · данные на "
        f"{html.escape(result.updated_at)}{stale_note}\n"
        "Справочный курс без комиссии и спреда банка."
    )
    query = update.callback_query
    if query is not None:
        await query.edit_message_text(
            response,
            parse_mode="HTML",
            reply_markup=_fx_result_keyboard(),
        )
    elif update.effective_message:
        await update.effective_message.reply_text(
            response,
            parse_mode="HTML",
            reply_markup=_fx_result_keyboard(),
        )


async def _process_fx_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    input_text: str,
) -> None:
    try:
        amount, source, target = parse_fx_input(input_text)
    except FxServiceError as error:
        if update.effective_message:
            await update.effective_message.reply_text(
                str(error),
                reply_markup=_fx_cancel_keyboard(),
            )
        return
    flow = _store_fx_input(context, amount, source)
    if target is None:
        if update.effective_message:
            await _fx_prompt_targets(update.effective_message, flow)
        return
    await _show_fx_conversion(update, context, target)


async def fx_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    _clear_fx_flow(context)
    _clear_find_flow(context)
    _clear_schedule_flow(context)
    _clear_delete_flow(context)
    context.user_data.setdefault("flows", {})["fx"] = {
        "flow": "fx",
        "stage": "input",
        "created_at": datetime.now().timestamp(),
    }
    if update.effective_message:
        await _fx_prompt_input(update.effective_message)


async def fx_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    _clear_fx_flow(context)
    _clear_find_flow(context)
    _clear_schedule_flow(context)
    _clear_delete_flow(context)
    arguments = getattr(context, "args", []) or []
    if not arguments:
        await fx_start(update, context)
        return
    context.user_data.setdefault("flows", {})["fx"] = {
        "flow": "fx",
        "stage": "input",
        "created_at": datetime.now().timestamp(),
    }
    await _process_fx_input(update, context, " ".join(arguments))


async def fx_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    message = update.effective_message
    flow = _get_fx_flow(context)
    if message is None or not message.text:
        return
    if flow is None:
        await message.reply_text(FX_STALE_SESSION_MESSAGE)
        return
    text = message.text.strip()
    if flow.get("stage") == "input":
        _touch_fx_flow(flow)
        await _process_fx_input(update, context, text)
        return
    if flow.get("stage") == "target":
        if not re.fullmatch(r"[A-Za-z]{3}", text):
            _touch_fx_flow(flow)
            await message.reply_text(
                "Введите целевой код из трёх латинских букв (например, EUR или PLN) "
                "или нажмите кнопку валюты.",
                reply_markup=_fx_target_keyboard(str(flow["from_code"])),
            )
            return
        _touch_fx_flow(flow)
        await _show_fx_conversion(update, context, text.upper())
        return
    await message.reply_text(
        "Нажмите «В другую валюту» или начните новый обмен кнопкой «Обмен»."
    )


async def _fx_text_dispatch(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    if message is not None and message.text in {
        FX_BUTTON,
        FIND_BUTTON,
        DELETE_EVENT_BUTTON,
        SCHEDULE_PROMPT_BUTTON,
        SCHEDULE_MANUAL_BUTTON,
    }:
        return
    flows = context.user_data.get("flows")
    flow = flows.get("fx") if isinstance(flows, dict) else None
    if isinstance(flow, dict) and flow.get("flow") == "fx":
        await fx_text(update, context)
        raise ApplicationHandlerStop


async def fx_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    flow = _get_fx_flow(context)
    if flow is None:
        await query.edit_message_text(FX_STALE_SESSION_MESSAGE)
        return
    callback_data = query.data or ""
    if callback_data == "fx:c":
        _clear_fx_flow(context)
        await query.edit_message_text("Обмен закрыт.")
        return
    if callback_data == "fx:again":
        if flow.get("stage") not in {"result", "target"}:
            _clear_fx_flow(context)
            await query.edit_message_text(FX_STALE_SESSION_MESSAGE)
            return
        flow["stage"] = "target"
        _touch_fx_flow(flow)
        source = str(flow.get("from_code", ""))
        await query.edit_message_text(
            f"Выберите целевую валюту для {html.escape(source)} или введите любой "
            "3-буквенный код вручную (например, PLN, GBP, HUF, RON, CHF).",
            parse_mode="HTML",
            reply_markup=_fx_target_keyboard(source),
        )
        return
    match = re.fullmatch(r"fx:t:([A-Za-z]{3})", callback_data)
    if match is None or flow.get("stage") != "target":
        await query.edit_message_text(FX_STALE_SESSION_MESSAGE)
        return
    _touch_fx_flow(flow)
    await _show_fx_conversion(update, context, match.group(1).upper())


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    _clear_fx_flow(context)
    _clear_find_flow(context)
    if update.effective_message:
        await update.effective_message.reply_text(
            "Привет! Используй /schedule, чтобы добавить событие, или /delete, чтобы удалить его. "
            "Выбери действие кнопками ниже. В любой момент ввод можно отменить командой /cancel.",
            reply_markup=_schedule_method_keyboard(),
        )


async def schedule_prompt_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    _clear_fx_flow(context)
    _clear_find_flow(context)
    _clear_schedule_flow(context)
    if update.effective_message:
        await update.effective_message.reply_text(
            "Опишите событие обычным текстом: что, когда и во сколько. "
            "Например: «завтра в 14:30 экзамен по линейной алгебре». "
            "Для отмены отправьте /cancel.",
            reply_markup=_cancel_keyboard(),
        )
    return SCHEDULE_PROMPT


async def schedule_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    _clear_fx_flow(context)
    _clear_find_flow(context)
    arguments = getattr(context, "args", []) or []
    event_text = " ".join(arguments).strip()
    if event_text:
        return await _schedule_from_text(update, context, event_text)

    _set_schedule_draft(
        context, {"draft_id": uuid.uuid4().hex, "location": None}
    )
    if update.effective_message:
        await update.effective_message.reply_text(
            "Как назвать событие? Для отмены отправьте /cancel или нажмите кнопку.",
            reply_markup=_cancel_keyboard(),
        )
    return SCHEDULE_TITLE


async def schedule_prompt_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    event_text = (
        update.effective_message.text.strip()
        if update.effective_message and update.effective_message.text
        else ""
    )
    if not event_text:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Напишите описание события или отправьте /cancel.",
                reply_markup=_cancel_keyboard(),
            )
        return SCHEDULE_PROMPT
    return await _schedule_from_text(update, context, event_text)


async def _schedule_from_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_text: str
) -> int:
    _clear_schedule_flow(context)
    config: Config = context.application.bot_data["config"]
    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    zone = ZoneInfo(calendar_config.timezone_name)
    now = datetime.now(zone)
    try:
        client = context.application.bot_data.get("gemini_client")
        if client is None:
            client = create_gemini_client(config)
            context.application.bot_data["gemini_client"] = client
        parsed = await asyncio.to_thread(
            analyze_schedule_text,
            client,
            config.gemini_model,
            event_text,
            now,
            calendar_config.timezone_name,
        )
    except (json.JSONDecodeError, ValueError) as error:
        logger.error("Некорректный разбор /schedule от Gemini: %s", _safe_error(error, config))
        if update.effective_message:
            await update.effective_message.reply_text(
                f"Не удалось корректно разобрать текст: {error}. {schedule_usage_hint()}"
            )
        return ConversationHandler.END
    except Exception as error:
        logger.error("Не удалось разобрать /schedule через Gemini: %s", _safe_error(error, config))
        if update.effective_message:
            await update.effective_message.reply_text(
                "Не удалось разобрать событие. Попробуйте ещё раз или введите /schedule без текста."
            )
        return ConversationHandler.END

    if parsed["needs_clarification"]:
        question = parsed["clarification_question"].strip() or "Уточните название, дату и время события."
        if update.effective_message:
            await update.effective_message.reply_text(f"{question}\n{schedule_usage_hint()}")
        return ConversationHandler.END

    try:
        starts_at = parse_scheduled_start(
            parsed["date"], parsed["time"], calendar_config.timezone_name, now=now
        )
    except ValueError as error:
        if update.effective_message:
            await update.effective_message.reply_text(
                f"{error} Уточните дату или год и отправьте команду снова. {schedule_usage_hint()}"
            )
        return ConversationHandler.END

    event_type = EVENT_TYPE_INPUTS[parsed["event_type"].lower()]
    draft = {
        "draft_id": uuid.uuid4().hex,
        "title": parsed["title"],
        "date": parsed["date"],
        "time": parsed["time"],
        "type": event_type,
        "location": parsed["location"],
    }
    assumption_note = parsed["assumption_note"].strip()
    if assumption_note:
        draft["assumption_note"] = assumption_note
    _set_schedule_draft(context, draft)
    text = _schedule_summary(draft, starts_at, zone.key)
    if update.effective_message:
        await update.effective_message.reply_text(
            text, reply_markup=_confirmation_keyboard()
        )
    return SCHEDULE_CONFIRM


async def schedule_title(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    title = (update.effective_message.text or "").strip() if update.effective_message else ""
    if not title or len(title) > 200:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Введите название длиной от 1 до 200 символов. Для отмены отправьте /cancel.",
                reply_markup=_cancel_keyboard(),
            )
        return SCHEDULE_TITLE
    draft = _schedule_draft(context)
    if draft is None:
        return ConversationHandler.END
    draft["title"] = title
    await update.effective_message.reply_text(
        "Введите дату в формате ГГГГ-ММ-ДД. Для отмены отправьте /cancel.",
        reply_markup=_cancel_keyboard(),
    )
    return SCHEDULE_DATE

async def schedule_date(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip() if update.effective_message else ""
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Неверная дата. Используйте формат ГГГГ-ММ-ДД. Для отмены отправьте /cancel.",
                reply_markup=_cancel_keyboard(),
            )
        return SCHEDULE_DATE
    draft = _schedule_draft(context)
    if draft is None:
        return ConversationHandler.END
    draft["date"] = parsed.isoformat()
    await update.effective_message.reply_text(
        "Введите время в формате ЧЧ:ММ (24-часовой формат). Для отмены отправьте /cancel.",
        reply_markup=_cancel_keyboard(),
    )
    return SCHEDULE_TIME

async def schedule_time(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    value = (update.effective_message.text or "").strip() if update.effective_message else ""
    try:
        parsed = time.fromisoformat(value)
        if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
            raise ValueError
    except ValueError:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Неверное время. Используйте формат ЧЧ:ММ. Для отмены отправьте /cancel.",
                reply_markup=_cancel_keyboard(),
            )
        return SCHEDULE_TIME
    draft = _schedule_draft(context)
    if draft is None:
        return ConversationHandler.END
    draft["time"] = parsed.strftime("%H:%M")
    buttons = [
        [
            InlineKeyboardButton("Экзамен", callback_data="schedule:type:exam"),
            InlineKeyboardButton("Встреча", callback_data="schedule:type:meeting"),
        ],
        [
            InlineKeyboardButton("Личное", callback_data="schedule:type:personal"),
            InlineKeyboardButton("Другое", callback_data="schedule:type:other"),
        ],
        [InlineKeyboardButton("Отменить ввод", callback_data="schedule:cancel")],
    ]
    await update.effective_message.reply_text(
        "Выберите тип события:", reply_markup=InlineKeyboardMarkup(buttons)
    )
    return SCHEDULE_TYPE

async def schedule_type(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    event_type = query.data.rsplit(":", 1)[-1]
    if event_type not in EVENT_TYPES:
        await query.edit_message_text("Неизвестный тип. Запустите /schedule заново.")
        return ConversationHandler.END
    draft = _schedule_draft(context)
    if draft is None:
        await query.edit_message_text("Сессия истекла. Запустите /schedule заново.")
        return ConversationHandler.END
    draft["type"] = event_type
    draft["location"] = None
    await query.edit_message_text(
        "Укажите локацию/адрес (необязательно) или нажмите «Пропустить».",
        reply_markup=_location_prompt_keyboard(),
    )
    return SCHEDULE_LOCATION


async def _finish_manual_schedule(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    use_callback: bool,
) -> int:
    draft = _schedule_draft(context)
    if draft is None:
        return ConversationHandler.END
    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    try:
        starts_at = parse_scheduled_start(
            str(draft["date"]), str(draft["time"]), calendar_config.timezone_name
        )
    except ValueError as error:
        if use_callback:
            await update.callback_query.edit_message_text(f"{error} Начните заново: /schedule")
        elif update.effective_message:
            await update.effective_message.reply_text(f"{error} Начните заново: /schedule")
        _clear_schedule_flow(context)
        return ConversationHandler.END
    summary = _schedule_summary(draft, starts_at, calendar_config.timezone_name)
    if use_callback:
        await update.callback_query.edit_message_text(
            summary, reply_markup=_confirmation_keyboard()
        )
    elif update.effective_message:
        await update.effective_message.reply_text(
            summary, reply_markup=_confirmation_keyboard()
        )
    return SCHEDULE_CONFIRM


async def schedule_location(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    value = update.effective_message.text if update.effective_message else None
    try:
        location = normalize_location(value)
    except ValueError as error:
        if update.effective_message:
            await update.effective_message.reply_text(
                f"{error} Укажите другое место или нажмите «Пропустить».",
                reply_markup=_location_prompt_keyboard(),
            )
        return SCHEDULE_LOCATION
    draft = _schedule_draft(context)
    if draft is None:
        return ConversationHandler.END
    draft["location"] = location
    return await _finish_manual_schedule(update, context, use_callback=False)


async def schedule_location_skip(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    draft = _schedule_draft(context)
    if draft is None:
        await query.edit_message_text("Сессия истекла. Запустите /schedule заново.")
        return ConversationHandler.END
    draft["location"] = None
    return await _finish_manual_schedule(update, context, use_callback=True)

async def schedule_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    if query.data != "schedule:confirm:yes":
        _clear_schedule_flow(context)
        await query.edit_message_text("Создание события отменено.")
        return ConversationHandler.END

    draft = _schedule_draft(context)
    if not draft:
        await query.edit_message_text("Сессия истекла. Запустите /schedule заново.")
        return ConversationHandler.END
    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    try:
        starts_at = parse_scheduled_start(
            draft["date"], draft["time"], calendar_config.timezone_name
        )
    except ValueError as error:
        _clear_schedule_flow(context)
        await query.edit_message_text(f"{error} Запустите /schedule заново.")
        return ConversationHandler.END
    location_result: LocationResult | None = None
    location_value = draft.get("location")
    raw_location = normalize_location(
        location_value if isinstance(location_value, str) else None
    )
    calendar_location = raw_location
    if raw_location:
        stored_resolution = draft.get("location_resolution")
        if isinstance(stored_resolution, LocationResult):
            location_result = stored_resolution
        else:
            location_service: LocationService = context.application.bot_data[
                "location_service"
            ]
            location_result = await asyncio.to_thread(
                location_service.resolve, raw_location
            )
            draft["location_resolution"] = location_result
        calendar_location = location_result.formatted_address
    try:
        event = await asyncio.to_thread(
            context.application.bot_data["calendar_client"].create_event,
            draft["draft_id"],
            draft["title"],
            EVENT_TYPES[draft["type"]],
            starts_at,
            calendar_location,
        )
    except Exception as error:
        logger.error("Не удалось создать событие Google Calendar: %s", _safe_error(error))
        await query.edit_message_text(
            "Не удалось создать событие. Можно повторить создание или отменить.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Повторить", callback_data="schedule:confirm:yes"),
                InlineKeyboardButton("Отмена", callback_data="schedule:confirm:no"),
            ]]),
        )
        return SCHEDULE_CONFIRM
    _clear_schedule_flow(context)
    confirmation = f"Событие добавлено: {event.get('htmlLink', draft['title'])}"
    if location_result and location_result.status == "matched" and location_result.maps_url:
        confirmation += f"\nКарта: {location_result.maps_url}"
    elif location_result and location_result.status == "zero_results":
        confirmation += "\nТочный адрес не найден; сохранено исходное место."
    elif location_result and location_result.status == "invalid_request":
        confirmation += "\nНе удалось проверить адрес; сохранено исходное место."
    elif location_result and location_result.status in {"disabled", "unavailable"}:
        confirmation += "\nГеокодирование недоступно; сохранено исходное место."
    await query.edit_message_text(
        confirmation
    )
    return ConversationHandler.END

async def cancel_schedule(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    was_delete = _delete_flow(context) is not None
    was_fx = _get_fx_flow(context) is not None
    _clear_find_flow(context)
    _clear_fx_flow(context)
    _clear_schedule_flow(context)
    _clear_delete_flow(context)
    if update.effective_message:
        message = (
            "Удаление отменено."
            if was_delete
            else "Обмен отменён."
            if was_fx
            else "Ввод команды /schedule отменён."
        )
        await update.effective_message.reply_text(message)
    return ConversationHandler.END


async def cancel_schedule_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    _clear_find_flow(context)
    _clear_schedule_flow(context)
    await query.edit_message_text("Ввод команды /schedule отменён.")
    return ConversationHandler.END


async def delete_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    _clear_fx_flow(context)
    _clear_find_flow(context)
    _clear_delete_flow(context)
    message = update.effective_message
    if message is None:
        return
    arguments = getattr(context, "args", []) or []
    query_text = " ".join(arguments).strip()
    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    zone = ZoneInfo(calendar_config.timezone_name)
    now = datetime.now(zone)
    client = context.application.bot_data["calendar_client"]

    if not query_text:
        try:
            events = await asyncio.to_thread(
                client.list_events_in_range,
                now,
                now + timedelta(days=30),
                15,
            )
        except Exception as error:
            logger.error("Не удалось загрузить события для /delete: %s", _safe_error(error))
            await message.reply_text("Не удалось загрузить события календаря. Попробуйте позже.")
            return
        events = events[:15]
        if not events:
            await message.reply_text("Ближайших событий не найдено.")
            return
        token = _store_delete_events(context, events)
        await message.reply_text(
            "Выберите событие для удаления. Можно также отправить /delete <текст> для поиска.",
            reply_markup=_delete_selection_keyboard(events, token),
        )
        return

    config: Config = context.application.bot_data["config"]
    try:
        gemini = context.application.bot_data.get("gemini_client")
        if gemini is None:
            gemini = create_gemini_client(config)
            context.application.bot_data["gemini_client"] = gemini
        query_spec = await asyncio.to_thread(
            analyze_delete_text,
            gemini,
            config.gemini_model,
            query_text,
            now,
            calendar_config.timezone_name,
        )
    except Exception as error:
        logger.error("Не удалось разобрать запрос /delete через Gemini: %s", _safe_error(error, config))
        await message.reply_text(
            "Не удалось разобрать запрос. Уточните текст или используйте /delete без текста."
        )
        return
    if query_spec.needs_clarification:
        question = query_spec.clarification_question or "Уточните, какое событие нужно найти."
        await message.reply_text(
            f"{question}\nУточните текст или используйте /delete без текста."
        )
        return

    try:
        events = await asyncio.to_thread(
            client.list_events_in_range,
            query_spec.time_min,
            query_spec.time_max,
            2500,
        )
        matches = filter_events_for_delete(events, query_spec)[:15]
    except Exception as error:
        logger.error("Не удалось найти события для /delete: %s", _safe_error(error, config))
        await message.reply_text("Не удалось загрузить события календаря. Попробуйте позже.")
        return
    if not matches:
        await message.reply_text(
            "Подходящих событий не найдено. Попробуйте уточнить запрос или отправьте /delete без текста."
        )
        return

    token = _store_delete_events(context, matches)
    if len(matches) == 1:
        await message.reply_text(
            _delete_confirmation(matches[0], calendar_config.timezone_name),
            reply_markup=_delete_confirmation_keyboard(token, 0),
        )
    else:
        await message.reply_text(
            "Найдено несколько событий. Выберите нужное:",
            reply_markup=_delete_selection_keyboard(matches, token),
        )


async def delete_menu_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await delete_start(update, context)


async def delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    parts = (query.data or "").split(":")
    flow = _delete_flow(context)
    token = str(flow.get("token")) if flow else ""
    if flow is None or len(parts) < 3 or parts[2] != token:
        await query.edit_message_text("Список устарел, отправьте /delete заново")
        return

    if parts[1] == "c":
        _clear_delete_flow(context)
        await query.edit_message_text("Удаление отменено.")
        return

    if len(parts) != 4 or parts[1] not in {"p", "y"}:
        await query.edit_message_text("Список устарел, отправьте /delete заново")
        return
    try:
        index = int(parts[3])
        events = flow.get("events")
        if not isinstance(events, list) or not 0 <= index < len(events):
            raise ValueError
    except ValueError:
        await query.edit_message_text("Список устарел, отправьте /delete заново")
        return

    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    if parts[1] == "p":
        await _delete_confirmation_callback(
            query, flow, index, calendar_config.timezone_name
        )
        return

    if flow.get("deleting"):
        await query.edit_message_text("Удаление уже выполняется.")
        return
    flow["deleting"] = True
    event: CalendarEvent = events[index]
    try:
        status = await asyncio.to_thread(
            context.application.bot_data["calendar_client"].delete_event,
            event.event_id,
        )
    except Exception as error:
        flow["deleting"] = False
        logger.error("Не удалось удалить событие Google Calendar: %s", _safe_error(error))
        await query.edit_message_text(
            "Не удалось удалить событие. Попробуйте ещё раз или отмените действие.",
            reply_markup=_delete_confirmation_keyboard(token, index),
        )
        return
    _clear_delete_flow(context)
    if status == "already_deleted":
        await query.edit_message_text("Событие уже было удалено ранее.")
    else:
        await query.edit_message_text("Событие удалено.")


async def _post_init(application: Application) -> None:
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Показать меню"),
            BotCommand("schedule", "Создать событие"),
            BotCommand("find", "Найти места рядом"),
            BotCommand("fx", "Обмен валют"),
            BotCommand("delete", "Удалить событие"),
            BotCommand("cancel", "Отменить ввод"),
        ])
    except Exception as error:
        logger.warning(
            "Не удалось обновить меню команд Telegram: %s", _safe_error(error)
        )
    config = application.bot_data.get("config")
    if isinstance(config, Config):
        try:
            chat_id = int(config.telegram_chat_id)
        except ValueError:
            logger.error("TELEGRAM_CHAT_ID должен быть числом")
        else:
            try:
                await application.bot.send_message(
                    chat_id=chat_id,
                    text="Бот запущен. Выберите действие:",
                    reply_markup=_schedule_method_keyboard(),
                )
            except Exception as error:
                logger.warning(
                    "Не удалось показать меню Telegram при запуске: %s",
                    _safe_error(error, config),
                )
    await _start_background_workers(application)


def create_telegram_application(
    config: Config,
    calendar_config: CalendarConfig,
    maps_config: MapsConfig | None = None,
) -> Application:
    _poll_interval("EMAIL_POLL_INTERVAL_SECONDS", DEFAULT_EMAIL_POLL_INTERVAL, 60)
    _poll_interval("CALENDAR_POLL_INTERVAL_SECONDS", DEFAULT_CALENDAR_POLL_INTERVAL, 30)
    application = (
        Application.builder()
        .token(config.telegram_token)
        .concurrent_updates(False)
        .post_init(_post_init)
        .post_shutdown(_stop_background_workers)
        .build()
    )
    application.bot_data["config"] = config
    application.bot_data["calendar_config"] = calendar_config
    fx_config = FxConfig.from_environment()
    application.bot_data["fx_config"] = fx_config
    application.bot_data["fx_service"] = FxService(fx_config)
    maps = maps_config or MapsConfig.from_environment()
    application.bot_data["location_service"] = LocationService(maps)
    application.bot_data["places_service"] = PlacesService(
        maps, calendar_config.timezone_name
    )
    application.add_handler(
        MessageHandler(filters.LOCATION, _ignore_location_message)
    )
    schedule_conversation = ConversationHandler(
        entry_points=[
            CommandHandler("schedule", schedule_start),
            MessageHandler(
                filters.Regex(f"^{SCHEDULE_PROMPT_BUTTON}$"), schedule_prompt_start
            ),
            MessageHandler(
                filters.Regex(f"^{SCHEDULE_MANUAL_BUTTON}$"), schedule_start
            ),
        ],
        states={
            SCHEDULE_PROMPT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_prompt_text),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
            SCHEDULE_TYPE: [
                CallbackQueryHandler(schedule_type, pattern=r"^schedule:type:"),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
            SCHEDULE_LOCATION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_location),
                CallbackQueryHandler(
                    schedule_location_skip, pattern=r"^schedule:location:skip$"
                ),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
            SCHEDULE_CONFIRM: [
                CallbackQueryHandler(schedule_confirm, pattern=r"^schedule:confirm:"),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
            SCHEDULE_TITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_title),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
            SCHEDULE_DATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_date),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
            SCHEDULE_TIME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_time),
                CallbackQueryHandler(cancel_schedule_callback, pattern=r"^schedule:cancel$"),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_schedule)],
        allow_reentry=True,
        per_chat=True,
        per_user=True,
    )
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("find", find_command))
    application.add_handler(CommandHandler("fx", fx_command))
    application.add_handler(
        MessageHandler(filters.Regex(f"^{FX_BUTTON}$"), fx_start)
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _fx_text_dispatch),
        group=-1,
    )
    application.add_handler(
        MessageHandler(filters.Regex(f"^{FIND_BUTTON}$"), find_start)
    )
    application.add_handler(
        MessageHandler(filters.Regex(f"^{DELETE_EVENT_BUTTON}$"), delete_menu_start)
    )
    application.add_handler(schedule_conversation)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, find_text))
    application.add_handler(CommandHandler("delete", delete_start))
    application.add_handler(CallbackQueryHandler(delete_callback, pattern=r"^del:"))
    application.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(
                f"^({SCHEDULE_PROMPT_BUTTON}|{SCHEDULE_MANUAL_BUTTON})$"
            ),
            _schedule_method_hint,
        )
    )
    application.add_handler(CommandHandler("cancel", cancel_schedule))
    application.add_handler(CallbackQueryHandler(fx_callback, pattern=r"^fx:"))
    application.add_handler(CallbackQueryHandler(find_cancel_callback, pattern=r"^find:cancel$"))
    return application


async def _schedule_method_hint(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    if update.effective_message:
        await update.effective_message.reply_text(
            "Используйте кнопки в чате или команду /schedule.",
            reply_markup=_schedule_method_keyboard(),
        )
