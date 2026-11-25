import asyncio
import logging
from datetime import timedelta

from sqlalchemy import or_, select
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .diagnostics import Incident, diagnostic
from .db import Event, OrganizerAlert, Registration, now, utc
from .registration import (transaction, expire, available, offer_time, quiet,
                           record, cancel, MOSCOW)

BUTTON_EMOJI = {
    "Приду": "✅", "Отказаться": "❌", "Встать в резерв": "⏳",
    "Не хочу в резерв": "🚫", "Подтвердить участие": "✅",
    "Отменить участие": "❌", "Зарегистрироваться снова": "🔄",
    "Да, отменить": "❌", "Оставить регистрацию": "✅",
}

log = logging.getLogger(__name__)
telegram = Incident(log, "Telegram reserve delivery")


def buttons(row, choices, token=None):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{BUTTON_EMOJI[label]} {label}" if label in BUTTON_EMOJI else label, callback_data=
            f"seat:{row.id}:{row.generation}:{row.offer_token if token is None else token}:{action}")]
        for label, action in choices])


async def cycle(bot, factory, admins):
    """Persistent queue is the schedule; reevaluate it on every cycle and after restart."""
    timestamp = now()
    job = None
    with transaction(factory) as session:
        for event in session.scalars(select(Event).order_by(Event.id)):
            expire(session, event, timestamp)
            if utc(event.starts_at) <= timestamp:
                continue
            waiting = list(session.scalars(select(Registration).where(
                Registration.event_id == event.id, Registration.status == "waiting").order_by(
                Registration.queued_at, Registration.id)))
            if waiting and available(session, event):
                row = waiting[0]
                earliest = offer_time(timestamp)
                if earliest + timedelta(hours=6) > utc(event.starts_at):
                    if not row.manual_notified and not quiet(timestamp):
                        for admin in sorted(admins):
                            key = (row.id, row.generation, admin)
                            alert = session.get(OrganizerAlert, key)
                            if alert is None or (not alert.delivered and
                                    (not alert.retry_at or utc(alert.retry_at) <= timestamp)):
                                job = ("manual", row.id, event.title, admin, None)
                                alert_key = key
                                break
                        if job:
                            break
                elif (earliest <= timestamp and row.telegram_id and
                      (not row.next_attempt_at or utc(row.next_attempt_at) <= timestamp)):
                    row.status, row.reserved_at = "reserved", timestamp
                    row.offer_token += 1
                    record(session, row, "offer_reserved")
                    job = ("offer", row.id, event.title, row.telegram_id,
                           buttons(row, [("Приду", "accept"), ("Отказаться", "decline")]))
                    break
            if not quiet(timestamp):
                row = session.scalar(select(Registration).where(
                    Registration.event_id == event.id, Registration.status == "pending",
                    Registration.blocked.is_(False),
                    or_(Registration.next_attempt_at.is_(None), Registration.next_attempt_at <= timestamp),
                    Registration.notified.is_(False), Registration.telegram_id.is_not(None)).order_by(Registration.id))
                if row:
                    job = ("pending", row.id, f"«{event.title}»: основные места заняты. В резерве сейчас: {len(waiting)}.",
                           row.telegram_id, buttons(row, [("Встать в резерв", "join"), ("Не хочу в резерв", "ask")]))
                    break
    if job is None:
        return
    kind, row_id, title, chat, markup = job
    deadline = now() + timedelta(hours=6)
    identity = markup.inline_keyboard[0][0].callback_data.split(":")[2:4] if markup else None
    delivered = None
    try:
        if kind == "manual":
            await bot.send_message(chat, f"«{title}»: свободное место и резерв, но полных 6 часов до начала нет. Требуется ручное решение организатора.")
        elif kind == "offer":
            delivered = await bot.send_message(chat, "На мероприятии освободилось место!\n\n"
                f"«{title}»\nТы можешь перейти из резерва в основной список.\n\n"
                f"Ответь до {deadline.astimezone(MOSCOW):%H:%M} (Москва).", reply_markup=markup)
        else:
            await bot.send_message(chat, title, reply_markup=markup)
    except (TelegramAPIError, OSError) as exc:
        delay = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 300
        retry_at = now() + timedelta(seconds=delay)
        with transaction(factory) as session:
            row = session.get(Registration, row_id)
            if identity and [str(row.generation), str(row.offer_token)] != identity:
                return
            if kind == "manual":
                session.merge(OrganizerAlert(registration_id=row_id, generation=alert_key[1],
                                             admin_id=chat, delivered=False, retry_at=retry_at))
            else:
                row.delivery_error = type(exc).__name__
                row.blocked = isinstance(exc, TelegramForbiddenError)
                row.next_attempt_at = None if row.blocked else retry_at
                if kind == "offer" and row.status == "reserved":
                    if row.blocked:
                        cancel(session, row, "expired")
                    else:
                        row.status, row.reserved_at = "waiting", None
                        row.offer_token += 1
                record(session, row, "offer_send_failed" if kind == "offer" else "reserve_invitation_failed")
        terminal = kind != "manual" and isinstance(exc, TelegramForbiddenError)
        telegram.failed(exc, delay=None if terminal else delay)
        if terminal:
            log.warning("Telegram reserve delivery refused kind=%s", kind)
        if isinstance(exc, TelegramRetryAfter):
            await asyncio.sleep(delay)
        return
    with transaction(factory) as session:
        row = session.get(Registration, row_id)
        if identity and [str(row.generation), str(row.offer_token)] != identity:
            return
        if kind != "manual":
            row.next_attempt_at = row.delivery_error = None
        if kind == "offer" and row.status == "reserved":
            # Start the full six-hour interval only after successful Telegram delivery.
            row.status, row.offer_deadline = "offered", now() + timedelta(hours=6)
            deadline = row.offer_deadline
            record(session, row, "offer_sent")
        elif kind == "pending":
            row.notified = True
            record(session, row, "reserve_invited")
        elif kind == "manual":
            session.merge(OrganizerAlert(registration_id=row_id, generation=alert_key[1],
                                         admin_id=chat, delivered=True))
            session.flush()
            sent = set(session.scalars(select(OrganizerAlert.admin_id).where(
                OrganizerAlert.registration_id == row_id, OrganizerAlert.generation == row.generation,
                OrganizerAlert.delivered.is_(True))))
            row.manual_notified = admins <= sent
            record(session, row, "organizer_notified")
    telegram.restored()
    log.info("Telegram reserve notification sent kind=%s", kind)
    if kind == "offer" and delivered:
        try:
            await bot.edit_message_text(chat_id=chat, message_id=delivered.message_id,
                text="На мероприятии освободилось место!\n\n"
                f"«{title}»\nТы можешь перейти из резерва в основной список.\n\n"
                f"Ответь до {deadline.astimezone(MOSCOW):%H:%M} (Москва).", reply_markup=markup)
        except (TelegramAPIError, OSError) as exc:
            # A failed cosmetic update must not revoke an already delivered offer.

            log.warning("Telegram offer deadline edit failed %s", diagnostic(exc))
