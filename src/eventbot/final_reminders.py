"""Final reminders share the published room and the room-change sender with PR #1."""
import asyncio
import logging
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import or_, select

from . import rooms
from .db import Event, FinalDelivery, FinalSchedule, Registration, RoomAssignment, dirty, now, utc
from .registration import MOSCOW, quiet, transaction

log = logging.getLogger(__name__)
ESKIZ_START = datetime(2026, 12, 4, 19, 30, tzinfo=MOSCOW)
ESKIZ_SEND = datetime(2026, 12, 3, 18, tzinfo=MOSCOW)


def is_eskiz(event):
    return event.id == 3 and event.title == "Эскиз" and utc(event.starts_at) == ESKIZ_START


def special_note(event):
    if is_eskiz(event):
        return ("⏰ Постарайся прийти на 10–15 минут раньше, чтобы мы успели всё организовать и начать вовремя.\n\n"
                "🪩 Будем рады, если поддержишь атмосферу 90-х! По возможности приходи в одежде или "
                "с аксессуарами в стиле 90-х. Но это совсем необязательно — главное, что ты с нами!")
    return ""


def message_text(event, room, zone):
    start = utc(event.starts_at).astimezone(ZoneInfo(zone))
    location = f"📍 <b>Твоя аудитория: {escape(room)}</b>" if room else "📍 Аудиторию сообщим отдельно"
    details = (f"📅 <b>Дата:</b> {start.day} {rooms.MONTHS[start.month - 1]}\n"
               f"🕢 <b>Время:</b> {start:%H:%M}\n{location}")
    paragraphs = [f"🎉 <b>Уже совсем скоро «{escape(event.title)}»!</b>",
                  "Напоминаем, что ждём тебя на мероприятии!", details, special_note(event), "До встречи! ❤️"]
    return "\n\n".join(filter(None, paragraphs))


def schedule_for(session, event):
    schedule = session.get(FinalSchedule, event.id)
    if schedule is None:
        schedule = FinalSchedule(event_id=event.id, send_at=utc(ESKIZ_SEND) if is_eskiz(event) else None)
        session.add(schedule)
    return schedule


def has_final(session, row):
    receipt = session.get(FinalDelivery, row.id)
    return row.status == "main" and row.response in rooms.CONFIRMED and receipt and receipt.sent_at


async def deliver(bot, factory, zone):
    stamp = now()
    if quiet(stamp):
        return
    with transaction(factory) as session:
        event = session.get(Event, 3)
        if event and is_eskiz(event):
            schedule_for(session, event)
        row = session.scalar(select(Registration).join(Event).join(FinalSchedule)
            .outerjoin(FinalDelivery, FinalDelivery.registration_id == Registration.id)
            .where(FinalSchedule.send_at <= stamp, Event.starts_at > stamp,
                   Registration.status == "main", Registration.response.in_(rooms.CONFIRMED),
                   Registration.telegram_id.is_not(None), Registration.blocked.is_(False),
                   FinalDelivery.sent_at.is_(None),
                   or_(FinalDelivery.retry_at.is_(None), FinalDelivery.retry_at <= stamp))
            .order_by(Event.starts_at, Registration.id).limit(1))
        if row is None:
            return
        event = session.get(Event, row.event_id)
        rid, generation, chat = row.id, row.generation, row.telegram_id
        receipt = session.get(FinalDelivery, rid)
        if receipt is None:
            receipt = FinalDelivery(registration_id=rid)
            session.add(receipt)
        receipt.retry_at = stamp + timedelta(minutes=5)
        room = rooms.visible(session, row)
        assignment = session.get(RoomAssignment, (rid, generation))
        version = assignment.version if assignment else None
        body = message_text(event, room, zone)
        markup = InlineKeyboardMarkup(inline_keyboard=[[rooms.help_button(row)]])
    try:
        await bot.send_message(chat, body, reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        wait = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 300
        with transaction(factory) as session:
            receipt = session.get(FinalDelivery, rid)
            receipt.retry_at = now() + timedelta(seconds=wait)
            row = session.get(Registration, rid)
            if isinstance(exc, TelegramForbiddenError) and row.generation == generation and row.telegram_id == chat:
                row.blocked = True
                dirty(session)
        log.warning("Final delivery failed (%s), retry interval %ss", type(exc).__name__, wait)
        if isinstance(exc, TelegramRetryAfter):
            await asyncio.sleep(wait)
        return
    with transaction(factory) as session:
        receipt = session.get(FinalDelivery, rid)
        receipt.sent_at, receipt.retry_at = now(), None
        assignment = session.get(RoomAssignment, (rid, generation))
        if assignment and version is not None and assignment.sent_version <= version:
            assignment.sent_version, assignment.last_room = version, room
    log.info("Final reminder delivered")
