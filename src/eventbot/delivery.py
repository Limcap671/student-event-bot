import asyncio
import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from .db import Event, Registration, dirty, now, utc

ANSWERS = {"yes": "Приду", "late": "Опоздаю", "no": "Не смогу прийти", "unknown": "Пока не знаю"}
log = logging.getLogger(__name__)


def keyboard(registration_id: int):
    buttons = [[InlineKeyboardButton(text=label, callback_data=f"r:{registration_id}:{code}")]
               for code, label in ANSWERS.items()]
    buttons.append([InlineKeyboardButton(text="Есть вопрос", callback_data=f"r:{registration_id}:question")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def due(row, event, timestamp):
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
        date = utc(event.starts_at).astimezone(ZoneInfo(zone)).strftime("%d.%m.%Y %H:%M")
        text = f"Придёшь на мероприятие «{event.title}»?\nНачало: {date} ({zone}).\nОтвет можно изменить до начала."
    error, delay, blocked = None, None, False
    try:
        await bot.send_message(chat_id, text, reply_markup=keyboard(row_id))
    except TelegramRetryAfter as exc:
        delay, error = max(1, exc.retry_after), "Ограничение Telegram; повтор запланирован"
    except TelegramForbiddenError:
        blocked, error = True, "Бот заблокирован или чат недоступен"
    except TelegramAPIError:
        delay, error = 300, "Ошибка Telegram; повтор через 5 минут"
    with factory.begin() as session:
        row = session.get(Registration, row_id)
        row.delivery_error = error
        row.blocked = blocked
        row.next_attempt_at = now() + timedelta(seconds=delay) if delay else None
        if error is None:
            row.last_sent_at = now()
            row.sends += 1
        dirty(session)
    if delay and delay != 300:
        # Respect Telegram's global flood-wait, not just this recipient's retry.
        await asyncio.sleep(delay)


async def delivery_loop(bot, factory, settings):
    while True:
        try:
            await send_one(bot, factory, settings.timezone)
        except Exception as exc:
            log.error("Delivery cycle failed (%s)", type(exc).__name__)
        await asyncio.sleep(1)


async def sync_loop(factory, sheets, sheet_lock):
    while True:
        try:
            async with sheet_lock:
                await asyncio.to_thread(sheets.sync, factory)
        except Exception as exc:
            log.error("Sheets sync failed (%s); retry in 30s", type(exc).__name__)
        await asyncio.sleep(30)


async def worker(bot, factory, sheets, settings, sheet_lock):
    # A slow Google request must not pause the Telegram delivery schedule.
    async with asyncio.TaskGroup() as group:
        group.create_task(delivery_loop(bot, factory, settings))
        group.create_task(sync_loop(factory, sheets, sheet_lock))
