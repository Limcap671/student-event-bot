"""One final briefing for each attending registration at the Эскиз event."""
import asyncio
import logging
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import or_, select

from .db import Event, FinalNotice, Registration, dirty, now, utc
from .registration import quiet, transaction
from .rooms import CONFIRMED, MONTHS, help_button, visible

ESKIZ_EVENT_ID = 3
log = logging.getLogger(__name__)


async def deliver_final(bot, factory, zone):
    timestamp = now()
    if quiet(timestamp):
        return
    with transaction(factory) as session:
        event = session.get(Event, ESKIZ_EVENT_ID)
        if not event or event.title.strip().casefold() != "эскиз" or utc(event.starts_at) <= timestamp:
            return
        row = session.scalar(select(Registration).outerjoin(FinalNotice,
            FinalNotice.registration_id == Registration.id).where(
            Registration.event_id == event.id, Registration.status == "main",
            Registration.response.in_(CONFIRMED), Registration.telegram_id.is_not(None),
            Registration.blocked.is_(False), FinalNotice.sent_at.is_(None),
            or_(FinalNotice.retry_at.is_(None), FinalNotice.retry_at <= timestamp)
        ).order_by(Registration.id).limit(1))
        if row is None:
            return
        rid, chat = row.id, row.telegram_id
        notice = session.get(FinalNotice, rid)
        if notice is None:
            notice = FinalNotice(registration_id=rid)
            session.add(notice)
        notice.retry_at = timestamp + timedelta(minutes=5)
        room = visible(session, row)
        dest = f"к аудитории {escape(room)}" if room else "к своей аудитории"
        date = utc(event.starts_at).astimezone(ZoneInfo(zone))
        text = (f"📍 Мероприятие: {escape(event.title)}\n"
                f"Дата: {date.day} {MONTHS[date.month-1]} {date.year} года\nВремя начала: {date:%H:%M}")
        if room:
            text += f"\n\n<b>Ваша аудитория: {escape(room)}</b>"
        text += ("\n\nДля участия в расследовании просим вас придерживаться "
                 "<b>делового стиля одежды</b>. Вам предстоит работать в составе "
                 "следственной группы, поэтому рекомендуем выбрать соответствующий образ."
                 "\n\nКак и подобает ответственным следователям, "
                 f"<b>подойдите {dest} немного заранее</b>, "
                 f"чтобы к {date:%H:%M} вся группа была готова начать расследование.")
        markup = InlineKeyboardMarkup(inline_keyboard=[[help_button(row)]]) if room else None
    try:
        await bot.send_message(chat, text, parse_mode="HTML", reply_markup=markup)
    except (TelegramAPIError, OSError) as exc:
        wait = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 300
        with transaction(factory) as session:
            session.get(FinalNotice, rid).retry_at = now() + timedelta(seconds=wait)
            if isinstance(exc, TelegramForbiddenError):
                session.get(Registration, rid).blocked = True
                dirty(session)
        log.warning("Final briefing delivery failed (%s)", type(exc).__name__)
        if isinstance(exc, TelegramRetryAfter):
            await asyncio.sleep(wait)
        return
    with transaction(factory) as session:
        notice = session.get(FinalNotice, rid)
        notice.sent_at, notice.retry_at = now(), None
