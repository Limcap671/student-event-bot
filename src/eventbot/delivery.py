import asyncio
import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from .sheets import SheetConfigurationError
from googleapiclient.errors import HttpError
from google.auth.exceptions import GoogleAuthError
from httplib2 import HttpLib2Error

from .db import Event, Registration, dirty, now, utc
from .registration import quiet, transaction
from .diagnostics import Incident, retry_database

ANSWERS = {"yes": "Приду", "late": "Опоздаю", "no": "Не смогу прийти", "unknown": "Пока не знаю"}
ANSWER_EMOJI = {"yes": "✅", "late": "🕒", "no": "❌", "unknown": "🤔"}
log = logging.getLogger(__name__)
telegram = Incident(log, "Telegram reminder delivery")


def keyboard(registration_id: int, generation=1, token=0):
    buttons = [[InlineKeyboardButton(text=f"{ANSWER_EMOJI[code]} {label}", callback_data=f"r:{registration_id}:{code}:{generation}:{token}")]
               for code, label in ANSWERS.items()]
    buttons.append([InlineKeyboardButton(text="💬 Есть вопрос", callback_data=f"r:{registration_id}:question:{generation}:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def due(row, event, timestamp):
    if quiet(timestamp) or row.status != "main":
        return False
    if not event.enabled or not row.telegram_id or row.response or row.blocked:
        return False
    start = utc(event.starts_at)
    if timestamp >= start or timestamp < start - timedelta(days=event.days_before):
        return False
    if row.next_attempt_at and timestamp < utc(row.next_attempt_at):
        return False
    if row.sends >= 1 + event.max_reminders:
        return False
    return not row.last_sent_at or timestamp >= utc(row.last_sent_at) + timedelta(hours=event.reminder_hours)


async def send_one(bot, factory, zone: str):
    timestamp = now()
    with factory() as session:
        candidate = next(((r, e) for r, e in session.execute(
            select(Registration, Event).join(Event).where(
                Event.enabled.is_(True), Registration.response.is_(None),
                Registration.telegram_id.is_not(None), Registration.blocked.is_(False)).order_by(
                Registration.last_sent_at.asc().nullsfirst(), Registration.id)) if due(r, e, timestamp)), None)
        if candidate is None:
            return
        row, event = candidate
        row_id, chat_id = row.id, row.telegram_id
        generation, token = row.generation, row.offer_token
        date = utc(event.starts_at).astimezone(ZoneInfo(zone)).strftime("%d.%m.%Y %H:%M")
        text = f"Придёшь на мероприятие «{event.title}»?\nНачало: {date} ({zone}).\nУправление участием до начала: /my."
    error, delay, blocked = None, None, False
    flood_wait = False
    failure = None
    try:
        await bot.send_message(chat_id, text, reply_markup=keyboard(row_id, generation, token))
    except TelegramRetryAfter as exc:
        failure = exc
        flood_wait = True
        delay, error = max(1, exc.retry_after), "Ограничение Telegram; повтор запланирован"
    except TelegramForbiddenError as exc:
        failure = exc
        blocked, error = True, "Бот заблокирован или чат недоступен"
    except TelegramAPIError as exc:
        failure = exc
        delay, error = 300, "Ошибка Telegram; повтор через 5 минут"
    with factory.begin() as session:
        row = session.get(Registration, row_id)
        if row.generation != generation or row.offer_token != token or row.status != "main":
            return
        row.delivery_error = error
        row.blocked = blocked
        row.next_attempt_at = now() + timedelta(seconds=delay) if delay else None
        if error is None:
            row.last_sent_at = now()
            row.sends += 1
        dirty(session)
    if failure:
        telegram.failed(failure, delay=delay)
        if blocked:
            log.warning("Telegram reminder delivery refused; chat blocked")
    else:
        telegram.restored()
        log.info("Telegram reminder sent")
    if flood_wait:
        # Respect Telegram's global flood-wait, not just this recipient's retry.
        await asyncio.sleep(delay)


async def delivery_loop(bot, factory, settings):
    from .reserve_delivery import cycle
    db = Incident(log, "Database connection (delivery)")
    async def tick():
        await cycle(bot, factory, settings.admins)
        await send_one(bot, factory, settings.timezone)
    while True:
        await retry_database(tick, db)
        await asyncio.sleep(1)


async def sync_loop(factory, sheets, sheet_lock):
    db = Incident(log, "Database connection (Sheets sync)")
    google = Incident(log, "Google Sheets sync")
    async def tick():
        async with sheet_lock:
            return await asyncio.to_thread(sheets.sync, factory)
    while True:
        try:
            uploaded = await retry_database(tick, db)
        except (HttpError, GoogleAuthError, HttpLib2Error, OSError, SheetConfigurationError) as exc:
            google.failed(exc, delay=30)
        else:
            if uploaded:
                google.restored()
        await asyncio.sleep(30)


async def worker(bot, factory, sheets, settings, sheet_lock):
    # A slow Google request must not pause the Telegram delivery schedule.
    async with asyncio.TaskGroup() as group:
        group.create_task(delivery_loop(bot, factory, settings))
        group.create_task(sync_loop(factory, sheets, sheet_lock))
