from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
from .mail import create_gemini_client
from .scheduling import (
    EVENT_TYPES,
    EVENT_TYPE_INPUTS,
    analyze_schedule_text,
    parse_scheduled_start,
    schedule_usage_hint,
)
from .settings import (
    DEFAULT_CALENDAR_POLL_INTERVAL,
    DEFAULT_EMAIL_POLL_INTERVAL,
    CalendarConfig,
    Config,
    _poll_interval,
)
from .workers import _start_background_workers, _stop_background_workers

SCHEDULE_TITLE, SCHEDULE_DATE, SCHEDULE_TIME, SCHEDULE_TYPE, SCHEDULE_CONFIRM = range(5)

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


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return
    if update.effective_message:
        await update.effective_message.reply_text(
            "Привет! Используй /schedule, чтобы добавить событие в Google Calendar. "
            "В любой момент ввод можно отменить командой /cancel."
        )

async def schedule_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    arguments = getattr(context, "args", []) or []
    event_text = " ".join(arguments).strip()
    if event_text:
        context.user_data.pop("schedule_draft", None)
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
        }
        assumption_note = parsed["assumption_note"].strip()
        if assumption_note:
            draft["assumption_note"] = assumption_note
        context.user_data["schedule_draft"] = draft
        text = (
            f"Создать событие?\nНазвание: {draft['title']}\n"
            f"Тип: {EVENT_TYPES[event_type]}\n"
            f"Начало: {starts_at.strftime('%Y-%m-%d %H:%M')} ({zone.key})\n"
            "Длительность: 1 час"
        )
        if assumption_note:
            text += f"\nДопущение: {assumption_note}"
        buttons = [[
            InlineKeyboardButton("Создать", callback_data="schedule:confirm:yes"),
            InlineKeyboardButton("Отмена", callback_data="schedule:confirm:no"),
        ]]
        if update.effective_message:
            await update.effective_message.reply_text(
                text, reply_markup=InlineKeyboardMarkup(buttons)
            )
        return SCHEDULE_CONFIRM

    context.user_data["schedule_draft"] = {"draft_id": uuid.uuid4().hex}
    if update.effective_message:
        await update.effective_message.reply_text(
            "Как назвать событие? Для отмены отправьте /cancel или нажмите кнопку.",
            reply_markup=_cancel_keyboard(),
        )
    return SCHEDULE_TITLE

async def schedule_title(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    title = (update.effective_message.text or "").strip() if update.effective_message else ""
    if not title or len(title) > 200:
        if update.effective_message:
            await update.effective_message.reply_text(
                "Введите название длиной от 1 до 200 символов. Для отмены отправьте /cancel.",
                reply_markup=_cancel_keyboard(),
            )
        return SCHEDULE_TITLE
    context.user_data["schedule_draft"]["title"] = title
    await update.effective_message.reply_text(
        "Введите дату в формате ГГГГ-ММ-ДД. Для отмены отправьте /cancel.",
        reply_markup=_cancel_keyboard(),
    )
    return SCHEDULE_DATE

async def schedule_date(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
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
    context.user_data["schedule_draft"]["date"] = parsed.isoformat()
    await update.effective_message.reply_text(
        "Введите время в формате ЧЧ:ММ (24-часовой формат). Для отмены отправьте /cancel.",
        reply_markup=_cancel_keyboard(),
    )
    return SCHEDULE_TIME

async def schedule_time(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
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
    context.user_data["schedule_draft"]["time"] = parsed.strftime("%H:%M")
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
    query = update.callback_query
    await query.answer()
    event_type = query.data.rsplit(":", 1)[-1]
    if event_type not in EVENT_TYPES:
        await query.edit_message_text("Неизвестный тип. Запустите /schedule заново.")
        return ConversationHandler.END
    draft = context.user_data["schedule_draft"]
    draft["type"] = event_type
    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    try:
        starts_at = parse_scheduled_start(
            draft["date"], draft["time"], calendar_config.timezone_name
        )
    except ValueError as error:
        await query.edit_message_text(f"{error} Начните заново: /schedule")
        return ConversationHandler.END
    event_zone = ZoneInfo(calendar_config.timezone_name)
    text = (
        f"Создать событие?\nНазвание: {draft['title']}\n"
        f"Тип: {EVENT_TYPES[event_type]}\n"
        f"Начало: {starts_at.strftime('%Y-%m-%d %H:%M')} ({event_zone.key})\n"
        "Длительность: 1 час"
    )
    if draft.get("assumption_note"):
        text += f"\nДопущение: {draft['assumption_note']}"
    buttons = [[
        InlineKeyboardButton("Создать", callback_data="schedule:confirm:yes"),
        InlineKeyboardButton("Отмена", callback_data="schedule:confirm:no"),
    ]]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    return SCHEDULE_CONFIRM

async def schedule_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    if query.data != "schedule:confirm:yes":
        context.user_data.pop("schedule_draft", None)
        await query.edit_message_text("Создание события отменено.")
        return ConversationHandler.END

    draft = context.user_data.get("schedule_draft")
    if not draft:
        await query.edit_message_text("Сессия истекла. Запустите /schedule заново.")
        return ConversationHandler.END
    calendar_config: CalendarConfig = context.application.bot_data["calendar_config"]
    try:
        starts_at = parse_scheduled_start(
            draft["date"], draft["time"], calendar_config.timezone_name
        )
    except ValueError as error:
        context.user_data.pop("schedule_draft", None)
        await query.edit_message_text(f"{error} Запустите /schedule заново.")
        return ConversationHandler.END
    try:
        event = await asyncio.to_thread(
            context.application.bot_data["calendar_client"].create_event,
            draft["draft_id"],
            draft["title"],
            EVENT_TYPES[draft["type"]],
            starts_at,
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
    context.user_data.pop("schedule_draft", None)
    await query.edit_message_text(
        f"Событие добавлено: {event.get('htmlLink', draft['title'])}"
    )
    return ConversationHandler.END

async def cancel_schedule(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if not _authorized_private_chat(update, context.application.bot_data["config"]):
        return ConversationHandler.END
    context.user_data.pop("schedule_draft", None)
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
    context.user_data.pop("schedule_draft", None)
    await query.edit_message_text("Ввод команды /schedule отменён.")
    return ConversationHandler.END


def create_telegram_application(config: Config, calendar_config: CalendarConfig) -> Application:
    _poll_interval("EMAIL_POLL_INTERVAL_SECONDS", DEFAULT_EMAIL_POLL_INTERVAL, 60)
    _poll_interval("CALENDAR_POLL_INTERVAL_SECONDS", DEFAULT_CALENDAR_POLL_INTERVAL, 30)
    application = (
        Application.builder()
        .token(config.telegram_token)
        .concurrent_updates(False)
        .post_init(_start_background_workers)
        .post_shutdown(_stop_background_workers)
        .build()
    )
    application.bot_data["config"] = config
    application.bot_data["calendar_config"] = calendar_config
    schedule_conversation = ConversationHandler(
        entry_points=[CommandHandler("schedule", schedule_start)],
        states={
            SCHEDULE_TYPE: [
                CallbackQueryHandler(schedule_type, pattern=r"^schedule:type:"),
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
    application.add_handler(CommandHandler("cancel", cancel_schedule))
    return application
