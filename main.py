from __future__ import annotations

import asyncio
import logging
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from storage import Database

from aiohttp import web
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, Update, User
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("news_moderation_bot")


def load_local_env(path: str = ".env") -> None:
    """Load a simple .env file without overriding existing environment values."""
    env_file = Path(path)
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_id: int
    channel_id: str
    database_path: str
    port: int

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("BOT_TOKEN", "").strip()
        admin_raw = os.getenv("ADMIN_ID", "").strip()
        channel = os.getenv("CHANNEL_ID", "@school34p").strip()
        db_path = os.getenv("DATABASE_PATH", "./data/news_bot.sqlite3").strip()
        port_raw = os.getenv("PORT", "10000").strip()

        if not token:
            raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
        if not admin_raw:
            raise RuntimeError("Не задана переменная окружения ADMIN_ID")
        if not channel:
            raise RuntimeError("Не задана переменная окружения CHANNEL_ID")

        try:
            admin_id = int(admin_raw)
            port = int(port_raw)
        except ValueError as exc:
            raise RuntimeError("ADMIN_ID и PORT должны быть числами") from exc

        return cls(
            bot_token=token,
            admin_id=admin_id,
            channel_id=channel,
            database_path=db_path,
            port=port,
        )




def start_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton("📰 Отправить новость")],
        [KeyboardButton("🗑 Удаление поста про себя")],
    ]
    if is_admin:
        rows.append([KeyboardButton("🛠 Админ панель")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def draft_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton("📨 Отправить"), KeyboardButton("Отмена")]],
        resize_keyboard=True,
        is_persistent=True,
    )


def admin_panel_keyboard(submissions: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"📰 №{item['id']} — {item['user_name'][:24]}", callback_data=f"open:{item['id']}")]
        for item in submissions
    ]
    rows.extend([
        [InlineKeyboardButton("🚫 Список забаненных", callback_data="admin_bans")],
        [InlineKeyboardButton("🗑 Заявки на удаление постов", callback_data="admin_deletions")],
        [InlineKeyboardButton("🔄 Обновить новости", callback_data="admin_panel")],
    ])
    return InlineKeyboardMarkup(rows)


def deletion_review_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Принять заявку", callback_data=f"delapprove:{request_id}")],
        [InlineKeyboardButton("❌ Отклонить", callback_data=f"delreject:{request_id}")],
    ])


def moderation_keyboard(submission_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Одобрить и выложить", callback_data=f"approve:{submission_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ Отклонить", callback_data=f"reject:{submission_id}"
                ),
                InlineKeyboardButton(
                    "🚫 Забанить", callback_data=f"ban:{submission_id}"
                ),
            ],
        ]
    )


def submission_card_text(submission: dict[str, Any]) -> str:
    username = (
        f"@{submission['username']}" if submission.get("username") else "не указан"
    )
    date_text = submission.get("created_at", "")
    return (
        f"📰 Новая заявка №{submission['id']}\n\n"
        f"👤 Автор: {submission['user_name']} ({username})\n"
        f"🆔 ID: {submission['user_id']}\n"
        f"🕒 Получено: {date_text}\n\n"
        "Выберите действие:"
    )


async def copy_message_group(
    bot: Bot,
    target_chat_id: int | str,
    source_chat_id: int | str,
    message_ids: list[int],
) -> list[int]:
    """Copy one message or an album and return destination message IDs."""
    if not message_ids:
        raise ValueError("У заявки нет сообщений для копирования")

    if len(message_ids) == 1:
        copied = await bot.copy_message(
            chat_id=target_chat_id,
            from_chat_id=source_chat_id,
            message_id=message_ids[0],
        )
        return [copied.message_id]

    copied_items = await bot.copy_messages(
        chat_id=target_chat_id,
        from_chat_id=source_chat_id,
        message_ids=message_ids,
    )
    return [item.message_id for item in copied_items]


async def send_admin_submission(
    application: Application, submission_id: int
) -> None:
    config: Config = application.bot_data["config"]
    db: Database = application.bot_data["db"]
    submission = await db.get_submission(submission_id)
    if submission is None or submission["status"] != "pending":
        return

    preview_ids: list[int] = []
    try:
        preview_ids = await copy_message_group(
            application.bot,
            config.admin_id,
            submission["user_id"],
            submission["message_ids"],
        )
        await db.save_admin_preview_ids(submission_id, preview_ids)
    except TelegramError:
        logger.exception("Не удалось показать администратору заявку №%s", submission_id)
        try:
            await application.bot.send_message(
                chat_id=config.admin_id,
                text=(
                    f"⚠️ Не получилось скопировать содержимое заявки №{submission_id}. "
                    "Возможно, исходное сообщение недоступно или его тип нельзя копировать."
                ),
            )
        except TelegramError:
            logger.exception("Не удалось отправить администратору предупреждение")

    try:
        card = await application.bot.send_message(
            chat_id=config.admin_id,
            text=submission_card_text(submission),
            reply_markup=moderation_keyboard(submission_id),
        )
        await db.save_admin_message_id(submission_id, card.message_id)
    except TelegramError:
        logger.exception("Не удалось отправить карточку заявки №%s", submission_id)


async def notify_user(
    application: Application, user_id: int, text: str
) -> None:
    try:
        await application.bot.send_message(
            chat_id=user_id,
            text=text,
            reply_markup=start_keyboard(user_id == application.bot_data["config"].admin_id),
        )
    except TelegramError:
        logger.info("Не удалось уведомить пользователя %s", user_id)


async def finish_submission(
    application: Application, user: User, message_ids: list[int]
) -> None:
    db: Database = application.bot_data["db"]

    if await db.is_banned(user.id):
        await notify_user(application, user.id, "🚫 Вы не можете отправлять новости: доступ к боту заблокирован.")
        return

    submission_id = await db.create_submission(user, sorted(message_ids))
    config: Config = application.bot_data["config"]
    try:
        await application.bot.send_message(
            chat_id=config.admin_id,
            text=f"📥 Поступила новая новость №{submission_id}. Открой «Админ панель», чтобы посмотреть и обработать заявку.",
            reply_markup=start_keyboard(True),
        )
    except TelegramError:
        logger.exception("Не удалось уведомить администратора о новой заявке")
    await notify_user(
        application,
        user.id,
        f"✅ Ваша новость принята на проверку. Номер заявки: {submission_id}.\n"
        "После решения администратора я сообщу результат.",
    )
    logger.info("Создана заявка №%s от пользователя %s", submission_id, user.id)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    db: Database = context.application.bot_data["db"]
    ban = await db.get_ban(user.id)
    if ban:
        await message.reply_text(
            "🚫 Доступ к боту заблокирован.\nПричина: " + ban["reason"]
        )
        return

    context.application.bot_data["awaiting_users"].discard(user.id)
    cancel_user_album_buffers(context.application, user.id)
    context.application.bot_data["drafts"].pop(user.id, None)
    await message.reply_text(
        "Привет! Здесь можно предложить новость для публикации в канале "
        "@school34p.\n\nНажми кнопку ниже и отправь материал. "
        "Заявка появится у администратора и будет опубликована только после одобрения.",
        reply_markup=start_keyboard(user.id == context.application.bot_data["config"].admin_id),
    )
    if user.id == context.application.bot_data["config"].admin_id:
        await restore_pending_notifications(context.application)


async def submit_news_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    user = query.from_user
    db: Database = context.application.bot_data["db"]
    if await db.is_banned(user.id):
        await query.answer("Доступ к боту заблокирован.", show_alert=True)
        return

    await query.answer()
    if query.message:
        await begin_submission(update, context)


def cancel_user_album_buffers(application: Application, user_id: int) -> None:
    buffers: dict[tuple[int, str], dict[str, Any]] = application.bot_data["album_buffers"]
    for key, buffer in list(buffers.items()):
        if key[0] == user_id:
            task = buffer.get("task")
            if task is not None:
                task.cancel()
            buffers.pop(key, None)


async def cancel_submit_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    context.application.bot_data["awaiting_users"].discard(query.from_user.id)
    cancel_user_album_buffers(context.application, query.from_user.id)
    context.application.bot_data["drafts"].pop(query.from_user.id, None)
    await query.answer("Отправка отменена.")
    if query.message:
        await query.message.reply_text(
            "Отправка новости отменена.", reply_markup=start_keyboard(query.from_user.id == context.application.bot_data["config"].admin_id)
        )


async def handle_user_content(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or message.chat.type != "private":
        return

    text_value = (message.text or "").strip()
    if text_value == "📰 Отправить новость":
        await begin_submission(update, context)
        return
    if text_value == "📨 Отправить":
        await submit_draft_from_message(update, context)
        return
    if text_value == "Отмена":
        await cancel_draft_from_message(update, context)
        return
    if text_value == "🛠 Админ панель" and user.id == context.application.bot_data["config"].admin_id:
        await show_admin_panel(update, context)
        return
    if text_value == "🗑 Удаление поста про себя":
        db = context.application.bot_data["db"]
        if await db.is_banned(user.id):
            await message.reply_text("🚫 Вы не можете отправлять заявки: доступ к боту заблокирован.")
            return
        context.application.bot_data["awaiting_users"].discard(user.id)
        context.application.bot_data["drafts"].pop(user.id, None)
        cancel_user_album_buffers(context.application, user.id)
        context.user_data["deletion_request_step"] = "link"
        context.user_data.pop("deletion_post_url", None)
        await message.reply_text("Пришли ссылку на пост в Telegram, который нужно удалить.\nНапример: https://t.me/school34p/123")
        return

    deletion_step = context.user_data.get("deletion_request_step")
    if deletion_step:
        if not text_value:
            await message.reply_text("Отправь ссылку или причину обычным текстовым сообщением.")
            return
        if deletion_step == "link":
            import re
            if not re.match(r"^https?://t\.me/(?:c/)?[A-Za-z0-9_+-]+/\d+(?:\?.*)?$", text_value):
                await message.reply_text("Нужна ссылка вида https://t.me/channel/123. Попробуй ещё раз.")
                return
            context.user_data["deletion_post_url"] = text_value
            context.user_data["deletion_request_step"] = "reason"
            await message.reply_text("Теперь напиши, почему эту публикацию нужно удалить.")
            return
        if deletion_step == "reason":
            db = context.application.bot_data["db"]
            post_url = context.user_data.pop("deletion_post_url")
            context.user_data.pop("deletion_request_step", None)
            request_id = await db.create_deletion_request(user, post_url, text_value)
            config = context.application.bot_data["config"]
            await context.bot.send_message(
                chat_id=config.admin_id,
                text=(
                    f"🗑 Заявка на удаление поста №{request_id}\n\n"
                    f"👤 Автор: {user.full_name} (@{user.username or 'не указан'})\\n"
                    f"🆔 ID: {user.id}\n"
                    f"🔗 Ссылка: {post_url}\n"
                    f"📝 Причина: {text_value}"
                ),
                reply_markup=deletion_review_keyboard(request_id),
                disable_web_page_preview=True,
            )
            await message.reply_text("✅ Заявка отправлена администратору на рассмотрение.",
                                     reply_markup=start_keyboard(user.id == context.application.bot_data["config"].admin_id))
            return

    db: Database = context.application.bot_data["db"]
    if await db.is_banned(user.id):
        await message.reply_text("🚫 Вы не можете отправлять новости: доступ к боту заблокирован.")
        return

    awaiting_users: set[int] = context.application.bot_data["awaiting_users"]
    if user.id not in awaiting_users:
        await message.reply_text(
            "Чтобы предложить новость, нажми кнопку «Отправить новость».",
            reply_markup=start_keyboard(user.id == context.application.bot_data["config"].admin_id),
        )
        return

    drafts: dict[int, list[int]] = context.application.bot_data["drafts"]
    current_draft = drafts.setdefault(user.id, [])
    if len(current_draft) >= 100:
        await message.reply_text(
            "В одной заявке можно отправить не более 100 сообщений. Нажми «Отправить».",
            reply_markup=draft_keyboard(),
        )
        return

    media_group_id = message.media_group_id
    if media_group_id:
        key = (user.id, media_group_id)
        buffers: dict[tuple[int, str], dict[str, Any]] = context.application.bot_data[
            "album_buffers"
        ]
        buffer = buffers.setdefault(
            key, {"user": user, "message_ids": [], "task": None}
        )
        if message.message_id not in buffer["message_ids"]:
            buffer["message_ids"].append(message.message_id)
        old_task = buffer.get("task")
        if old_task is not None:
            old_task.cancel()
        buffer["task"] = asyncio.create_task(
            flush_album(context.application, key)
        )
        return

    if message.message_id not in current_draft:
        current_draft.append(message.message_id)
        current_draft.sort()
    await message.reply_text(
        f"✅ Материал добавлен в заявку ({len(current_draft)} сообщ.). "
        "Можешь отправить ещё материалы или нажать «Отправить».",
        reply_markup=draft_keyboard(),
    )


async def flush_album(
    application: Application, key: tuple[int, str]
) -> None:
    try:
        await asyncio.sleep(1.4)
        buffers: dict[tuple[int, str], dict[str, Any]] = application.bot_data[
            "album_buffers"
        ]
        buffer = buffers.pop(key, None)
        if not buffer:
            return
        user: User = buffer["user"]
        if user.id not in application.bot_data["awaiting_users"]:
            return
        drafts: dict[int, list[int]] = application.bot_data["drafts"]
        draft = drafts.setdefault(user.id, [])
        for message_id in buffer["message_ids"]:
            if message_id not in draft and len(draft) < 100:
                draft.append(message_id)
        draft.sort()
        await application.bot.send_message(
            chat_id=user.id,
            text=f"✅ Альбом добавлен в заявку ({len(draft)} сообщ.). Можешь отправить ещё материалы или завершить отправку.",
            reply_markup=draft_keyboard(),
        )
    except asyncio.CancelledError:
        return
    except Exception:
        logger.exception("Ошибка при обработке альбома")


async def finish_submit_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    user = query.from_user
    db: Database = context.application.bot_data["db"]
    if await db.is_banned(user.id):
        await query.answer("Доступ к боту заблокирован.", show_alert=True)
        return
    if user.id not in context.application.bot_data["awaiting_users"]:
        await query.answer("Сначала нажми «Отправить новость».", show_alert=True)
        return

    # Include any album messages whose short grouping timer has not fired yet.
    buffers: dict[tuple[int, str], dict[str, Any]] = context.application.bot_data["album_buffers"]
    drafts: dict[int, list[int]] = context.application.bot_data["drafts"]
    draft = drafts.setdefault(user.id, [])
    for key, buffer in list(buffers.items()):
        if key[0] == user.id:
            task = buffer.get("task")
            if task is not None:
                task.cancel()
            for message_id in buffer["message_ids"]:
                if message_id not in draft and len(draft) < 100:
                    draft.append(message_id)
            buffers.pop(key, None)

    draft = sorted(set(draft))
    if not draft:
        await query.answer("Сначала отправь текст или медиафайл.", show_alert=True)
        return

    context.application.bot_data["awaiting_users"].discard(user.id)
    drafts.pop(user.id, None)
    await query.answer("Отправляю заявку администратору…")
    await finish_submission(context.application, user, draft)
    if query.message:
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except TelegramError:
            pass


async def begin_submission(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    db: Database = context.application.bot_data["db"]
    if await db.is_banned(user.id):
        await message.reply_text("🚫 Доступ к боту заблокирован.")
        return
    context.application.bot_data["awaiting_users"].add(user.id)
    context.application.bot_data["drafts"][user.id] = []
    await message.reply_text(
        "✉️ Отправь новость: текст, фото, видео, голосовое или файл. Можно отправить несколько сообщений.\n\nКогда закончишь, нажми «Отправить».",
        reply_markup=draft_keyboard(),
    )


async def submit_draft_from_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    if user.id not in context.application.bot_data["awaiting_users"]:
        await message.reply_text("Сначала нажми «Отправить новость».", reply_markup=start_keyboard(user.id == context.application.bot_data["config"].admin_id))
        return
    buffers = context.application.bot_data["album_buffers"]
    draft = context.application.bot_data["drafts"].setdefault(user.id, [])
    for key, buffer in list(buffers.items()):
        if key[0] == user.id:
            task = buffer.get("task")
            if task:
                task.cancel()
            for mid in buffer["message_ids"]:
                if mid not in draft and len(draft) < 100:
                    draft.append(mid)
            buffers.pop(key, None)
    draft = sorted(set(draft))
    if not draft:
        await message.reply_text("Сначала отправь текст или медиафайл.", reply_markup=draft_keyboard())
        return
    context.application.bot_data["awaiting_users"].discard(user.id)
    context.application.bot_data["drafts"].pop(user.id, None)
    await finish_submission(context.application, user, draft)
    await message.reply_text("Заявка отправлена на рассмотрение.", reply_markup=start_keyboard(user.id == context.application.bot_data["config"].admin_id))


async def cancel_draft_from_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    context.application.bot_data["awaiting_users"].discard(user.id)
    cancel_user_album_buffers(context.application, user.id)
    context.application.bot_data["drafts"].pop(user.id, None)
    await message.reply_text("Отправка новости отменена.", reply_markup=start_keyboard(user.id == context.application.bot_data["config"].admin_id))


async def show_admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    db: Database = context.application.bot_data["db"]
    items = await db.list_pending()
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        f"📥 Новости на модерации: {len(items)}. Выбери раздел:",
        reply_markup=admin_panel_keyboard(items),
    )


async def admin_panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if query.from_user.id != context.application.bot_data["config"].admin_id:
        await query.answer("Только для администратора", show_alert=True)
        return
    items = await context.application.bot_data["db"].list_pending()
    await query.answer()
    await query.edit_message_text(
        f"📥 Новости на модерации: {len(items)}. Выбери раздел:",
        reply_markup=admin_panel_keyboard(items),
    )


async def admin_bans_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if query.from_user.id != context.application.bot_data["config"].admin_id:
        await query.answer("Только для администратора.", show_alert=True)
        return
    bans = await context.application.bot_data["db"].list_bans()
    await query.answer()
    lines = ["🚫 Забаненные пользователи:"]
    if not bans:
        lines.append("Список пуст.")
    else:
        for ban in bans[:100]:
            lines.append(f"• ID {ban['user_id']} — {ban['reason']}")
        if len(bans) > 100:
            lines.append(f"… и ещё {len(bans)-100}")
    await query.edit_message_text(
        "\\n".join(lines),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Назад", callback_data="admin_panel")]]),
    )


async def admin_deletions_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if query.from_user.id != context.application.bot_data["config"].admin_id:
        await query.answer("Только для администратора.", show_alert=True)
        return
    items = await context.application.bot_data["db"].list_pending_deletion_requests()
    await query.answer()
    if not items:
        await query.edit_message_text(
            "🗑 Заявок на удаление постов пока нет.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Назад", callback_data="admin_panel")]]),
        )
        return
    lines = ["🗑 Заявки на удаление постов:"]
    rows = []
    for item in items[:50]:
        lines.append(f"№{item['id']} — {item['user_name']} (ID {item['user_id']})")
        rows.append([InlineKeyboardButton(f"Открыть заявку №{item['id']}", callback_data=f"delopen:{item['id']}")])
    rows.append([InlineKeyboardButton("🔙 Назад", callback_data="admin_panel")])
    await query.edit_message_text("\\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


async def deletion_request_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    if query.from_user.id != context.application.bot_data["config"].admin_id:
        await query.answer("Только для администратора.", show_alert=True)
        return
    action, raw_id = query.data.split(":", 1)
    request_id = int(raw_id)
    db = context.application.bot_data["db"]
    item = await db.get_deletion_request(request_id)
    if not item:
        await query.answer("Заявка не найдена.", show_alert=True)
        return
    if action == "delopen":
        await query.answer()
        await query.edit_message_text(
            f"🗑 Заявка №{request_id}\\n👤 {item['user_name']} (ID {item['user_id']})\\n"
            f"🔗 {item['post_url']}\\n📝 Причина: {item['reason']}\\n\\n"
            "После принятия заявки администратор должен удалить публикацию вручную в канале.",
            reply_markup=deletion_review_keyboard(request_id),
            disable_web_page_preview=True,
        )
        return
    if item["status"] != "pending":
        await query.answer("Заявка уже обработана.", show_alert=True)
        return
    new_status = "approved" if action == "delapprove" else "rejected"
    if not await db.set_deletion_request_status(request_id, new_status):
        await query.answer("Заявка уже обработана.", show_alert=True)
        return
    await query.answer("Решение сохранено.")
    if action == "delapprove":
        admin_text = "Заявка принята. Удали публикацию вручную в канале."
        user_text = "✅ Администратор принял заявку. Удаление публикации будет выполнено администратором канала."
    else:
        admin_text = "Заявка отклонена."
        user_text = "❌ Администратор отклонил заявку на удаление публикации."
    await notify_user(context.application, item["user_id"], user_text)
    await query.edit_message_text(admin_text, reply_markup=None)


async def open_submission_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    if query.from_user.id != context.application.bot_data["config"].admin_id:
        await query.answer("Только для администратора", show_alert=True)
        return
    try:
        submission_id = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer("Некорректная заявка", show_alert=True)
        return
    db: Database = context.application.bot_data["db"]
    item = await db.get_submission(submission_id)
    if item is None or item["status"] != "pending":
        await query.answer("Заявка уже обработана или не найдена", show_alert=True)
        return
    await query.answer()
    await copy_message_group(context.bot, context.application.bot_data["config"].admin_id, item["user_id"], item["message_ids"])
    await context.bot.send_message(chat_id=context.application.bot_data["config"].admin_id, text=submission_card_text(item), reply_markup=moderation_keyboard(submission_id))


async def moderate_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return

    config: Config = context.application.bot_data["config"]
    db: Database = context.application.bot_data["db"]
    if query.from_user.id != config.admin_id:
        await query.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return

    try:
        action, raw_id = query.data.split(":", maxsplit=1)
        submission_id = int(raw_id)
    except (ValueError, TypeError):
        await query.answer("Некорректная заявка.", show_alert=True)
        return

    submission = await db.get_submission(submission_id)
    if submission is None:
        await query.answer("Заявка не найдена.", show_alert=True)
        return

    if action == "approve":
        claimed = await db.change_status_if_pending(submission_id, "publishing")
        if not claimed:
            await query.answer("Эта заявка уже обработана.", show_alert=True)
            return

        await query.answer("Публикую новость…")
        source_ids = submission["admin_preview_ids"] or submission["message_ids"]
        source_chat = config.admin_id if submission["admin_preview_ids"] else submission["user_id"]
        try:
            await copy_message_group(
                context.bot,
                config.channel_id,
                source_chat,
                source_ids,
            )
        except TelegramError as exc:
            await db.set_status(submission_id, "pending")
            logger.exception("Ошибка публикации заявки №%s", submission_id)
            try:
                await context.bot.send_message(
                    chat_id=config.admin_id,
                    text=(
                        f"⚠️ Не удалось опубликовать заявку №{submission_id}.\n"
                        f"Проверь, что бот — администратор канала с правом публикации.\n"
                        f"Ошибка: {str(exc)[:500]}"
                    ),
                )
            except TelegramError:
                logger.exception("Не удалось сообщить администратору об ошибке")
            return

        await db.set_status(submission_id, "approved")
        await notify_user(
            context.application,
            submission["user_id"],
            f"🎉 Твоя новость №{submission_id} одобрена и опубликована в канале @school34p!",
        )
        await update_admin_card(query, f"✅ Заявка №{submission_id} опубликована.")
        return

    if action == "reject":
        changed = await db.change_status_if_pending(submission_id, "rejected")
        if not changed:
            await query.answer("Эта заявка уже обработана.", show_alert=True)
            return
        await query.answer("Заявка отклонена.")
        await notify_user(
            context.application,
            submission["user_id"],
            f"❌ К сожалению, новость №{submission_id} не прошла модерацию.",
        )
        await update_admin_card(query, f"❌ Заявка №{submission_id} отклонена.")
        return

    if action == "ban":
        changed = await db.change_status_if_pending(submission_id, "rejected")
        if not changed:
            await query.answer("Эта заявка уже обработана.", show_alert=True)
            return
        await db.add_ban(
            submission["user_id"],
            f"Заблокирован администратором по заявке №{submission_id}",
            config.admin_id,
        )
        await query.answer("Пользователь заблокирован.", show_alert=True)
        await notify_user(
            context.application,
            submission["user_id"],
            "🚫 Администратор заблокировал вам доступ к боту. Новые заявки отправлять нельзя.",
        )
        await update_admin_card(
            query,
            f"🚫 Пользователь {submission['user_id']} заблокирован. Заявка №{submission_id} отклонена.",
        )
        return

    await query.answer("Неизвестное действие.", show_alert=True)


async def update_admin_card(query: Any, text: str) -> None:
    if query.message is None:
        return
    try:
        await query.edit_message_text(text=text, reply_markup=None)
    except TelegramError:
        logger.exception("Не удалось обновить карточку модерации")


async def ensure_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    config: Config = context.application.bot_data["config"]
    user = update.effective_user
    if user is None or user.id != config.admin_id:
        if update.effective_message:
            await update.effective_message.reply_text("Команда доступна только администратору.")
        return False
    return True


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    if not context.args:
        await message.reply_text("Использование: /ban USER_ID [причина]")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await message.reply_text("USER_ID должен быть числом.")
        return
    reason = " ".join(context.args[1:]).strip() or "Заблокирован администратором"
    db: Database = context.application.bot_data["db"]
    await db.add_ban(target_id, reason, update.effective_user.id)
    await message.reply_text(f"🚫 Пользователь {target_id} заблокирован. Причина: {reason}")
    await notify_user(context.application, target_id, f"🚫 Доступ к боту заблокирован. Причина: {reason}")


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    message = update.effective_message
    if message is None:
        return
    if not context.args:
        await message.reply_text("Использование: /unban USER_ID")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await message.reply_text("USER_ID должен быть числом.")
        return
    db: Database = context.application.bot_data["db"]
    removed = await db.remove_ban(target_id)
    await message.reply_text(
        f"✅ Пользователь {target_id} разблокирован."
        if removed
        else f"Пользователь {target_id} не найден в списке банов."
    )


async def pending_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    db: Database = context.application.bot_data["db"]
    count = await db.count_pending()
    if update.effective_message:
        await update.effective_message.reply_text(f"📥 Заявок ожидают модерации: {count}")


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user and update.effective_message:
        await update.effective_message.reply_text(f"Твой Telegram ID: {user.id}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    config: Config = context.application.bot_data["config"]
    if user.id == config.admin_id:
        await update.effective_message.reply_text(
            "Команды администратора:\n"
            "/pending — количество заявок на проверке\n"
            "/ban USER_ID [причина] — заблокировать пользователя\n"
            "/unban USER_ID — снять блокировку\n"
            "/myid — узнать свой Telegram ID"
        )
    else:
        await update.effective_message.reply_text(
            "Нажми «Отправить новость», отправь материал и дождись решения администратора.\n"
            "/myid — узнать свой Telegram ID"
        )


async def health_handler(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "service": "news-moderation-bot"})


async def start_health_server(port: int) -> web.AppRunner:
    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    web_app.router.add_get("/health", health_handler)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    logger.info("HTTP health server запущен на порту %s", port)
    return runner


async def restore_pending_notifications(application: Application) -> None:
    db: Database = application.bot_data["db"]
    count = await db.count_pending()
    if count:
        config: Config = application.bot_data["config"]
        try:
            await application.bot.send_message(
                chat_id=config.admin_id,
                text=f"📥 После перезапуска осталось новостей на модерации: {count}. Открой «Админ панель».",
                reply_markup=start_keyboard(True),
            )
        except TelegramError:
            logger.info("Не удалось отправить администратору уведомление о pending заявках")


async def main() -> None:
    load_local_env()
    config = Config.from_env()
    db = Database(config.database_path)
    await db.connect()

    application = Application.builder().token(config.bot_token).build()
    application.bot_data["config"] = config
    application.bot_data["db"] = db
    application.bot_data["awaiting_users"] = set()
    application.bot_data["drafts"] = {}
    application.bot_data["album_buffers"] = {}

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("myid", myid_command))
    application.add_handler(CommandHandler("ban", ban_command))
    application.add_handler(CommandHandler("unban", unban_command))
    application.add_handler(CommandHandler("pending", pending_command))
    application.add_handler(CallbackQueryHandler(submit_news_callback, pattern=r"^submit_news$"))
    application.add_handler(CallbackQueryHandler(admin_panel_callback, pattern=r"^admin_panel$"))
    application.add_handler(CallbackQueryHandler(admin_bans_callback, pattern=r"^admin_bans$"))
    application.add_handler(CallbackQueryHandler(admin_deletions_callback, pattern=r"^admin_deletions$"))
    application.add_handler(CallbackQueryHandler(deletion_request_callback, pattern=r"^(delopen|delapprove|delreject):\d+$"))
    application.add_handler(CallbackQueryHandler(open_submission_callback, pattern=r"^open:\d+$"))
    application.add_handler(CallbackQueryHandler(cancel_submit_callback, pattern=r"^cancel_submit$"))
    application.add_handler(CallbackQueryHandler(finish_submit_callback, pattern=r"^finish_submit$"))
    application.add_handler(
        CallbackQueryHandler(moderate_callback, pattern=r"^(approve|reject|ban):\d+$")
    )
    application.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, handle_user_content)
    )

    await application.initialize()
    await application.start()
    if application.updater is None:
        raise RuntimeError("Не удалось запустить Telegram polling updater")
    await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    runner = await start_health_server(config.port)
    logger.info("Бот запущен. Канал публикации: %s", config.channel_id)

    try:
        await restore_pending_notifications(application)
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError):
                pass
        await stop_event.wait()
    finally:
        # Stop any delayed album flush tasks cleanly.
        buffers: dict[tuple[int, str], dict[str, Any]] = application.bot_data["album_buffers"]
        for buffer in buffers.values():
            task = buffer.get("task")
            if task is not None:
                task.cancel()
        await runner.cleanup()
        if application.updater and application.updater.running:
            await application.updater.stop()
        if application.running:
            await application.stop()
        await application.shutdown()
        await db.close()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
