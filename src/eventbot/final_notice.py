"""Scheduled room reminders for confirmed participants."""
import asyncio
import logging
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import or_, select

from .db import Event, FinalNotice, FinalSchedule, Registration, RoomAssignment, dirty, now, utc
from .registration import quiet, transaction
from .rooms import CONFIRMED, MONTHS, help_button

log = logging.getLogger(__name__)


async def deliver_final(bot, factory, zone):
    timestamp = now()
    if quiet(timestamp):
        return
    with transaction(factory) as session:
        job = session.execute(select(Registration, Event, RoomAssignment.published)
            .join(Event, Event.id == Registration.event_id)
            .join(FinalSchedule, FinalSchedule.event_id == Event.id)
            .join(RoomAssignment, (RoomAssignment.registration_id == Registration.id)
                  & (RoomAssignment.generation == Registration.generation))
            .outerjoin(FinalNotice, FinalNotice.registration_id == Registration.id).where(
            Event.starts_at > timestamp, FinalSchedule.send_at <= timestamp,
            RoomAssignment.published.is_not(None), Registration.status == "main",
            Registration.response.in_(CONFIRMED), Registration.telegram_id.is_not(None),
            Registration.blocked.is_(False), FinalNotice.sent_at.is_(None),
            or_(FinalNotice.retry_at.is_(None), FinalNotice.retry_at <= timestamp)
        ).order_by(Event.starts_at, Registration.id).limit(1)).first()
        if job is None:
            return
        row, event, room = job
        rid, chat = row.id, row.telegram_id
        notice = session.get(FinalNotice, rid)
        if notice is None:
            notice = FinalNotice(registration_id=rid)
            session.add(notice)
        notice.retry_at = timestamp + timedelta(minutes=5)
        date = utc(event.starts_at).astimezone(ZoneInfo(zone))
        text = (f"📍 Напоминание о мероприятии «{escape(event.title)}»\n"
                f"Начало: {date.day} {MONTHS[date.month-1]} {date.year} года в {date:%H:%M}\n\n"
                f"Подойдите к аудитории <b>{escape(room)}</b> немного заранее.")
        markup = InlineKeyboardMarkup(inline_keyboard=[[help_button(row)]])
    try:
        await bot.send_message(chat, text, parse_mode="HTML", reply_markup=markup)
    except (TelegramAPIError, OSError) as exc:
        wait = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 300
        with transaction(factory) as session:
            session.get(FinalNotice, rid).retry_at = now() + timedelta(seconds=wait)
            if isinstance(exc, TelegramForbiddenError):
                session.get(Registration, rid).blocked = True
                dirty(session)
        log.warning("Final room reminder delivery failed (%s)", type(exc).__name__)
        if isinstance(exc, TelegramRetryAfter):
            await asyncio.sleep(wait)
        return
    with transaction(factory) as session:
        notice = session.get(FinalNotice, rid)
        notice.sent_at, notice.retry_at = now(), None
