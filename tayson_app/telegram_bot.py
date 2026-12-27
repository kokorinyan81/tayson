from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from .logging_utils import logger, _safe_error
from .location_service import LocationResult, LocationService
from .mail import create_gemini_client
from .scheduling import (
    EVENT_TYPES,
    EVENT_TYPE_INPUTS,
    analyze_schedule_text,
    normalize_location,
    parse_scheduled_start,
    schedule_usage_hint,
)
from .settings import (
    DEFAULT_CALENDAR_POLL_INTERVAL,
    DEFAULT_EMAIL_POLL_INTERVAL,
    CalendarConfig,
    Config,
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


def _schedule_method_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[SCHEDULE_PROMPT_BUTTON, SCHEDULE_MANUAL_BUTTON]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите способ создания события",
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
    if message and message.location:
        logger.debug("Получена Telegram-геометка; обработка пока не включена")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    if update.effective_message:
        await update.effective_message.reply_text(
            "Привет! Используй /schedule, чтобы добавить событие в Google Calendar. "
            "Выбери способ кнопками ниже. В любой момент ввод можно отменить командой /cancel.",
            reply_markup=_schedule_method_keyboard(),
        )


async def schedule_prompt_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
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
    _clear_schedule_flow(context)
    if update.effective_message:
        await update.effective_message.reply_text("Ввод команды /schedule отменён.")
    return ConversationHandler.END


async def cancel_schedule_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    _clear_schedule_flow(context)
    await query.edit_message_text("Ввод команды /schedule отменён.")
    return ConversationHandler.END


async def _post_init(application: Application) -> None:
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Показать меню"),
            BotCommand("schedule", "Создать событие"),
            BotCommand("cancel", "Отменить ввод"),
        ])
    except Exception as error:
        logger.warning(
            "Не удалось обновить меню команд Telegram: %s", _safe_error(error)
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
    application.bot_data["location_service"] = LocationService(
        maps_config or MapsConfig.from_environment()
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
    application.add_handler(schedule_conversation)
    application.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(
                f"^({SCHEDULE_PROMPT_BUTTON}|{SCHEDULE_MANUAL_BUTTON})$"
            ),
            _schedule_method_hint,
        )
    )
    application.add_handler(CommandHandler("cancel", cancel_schedule))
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
