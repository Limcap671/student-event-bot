"""Manual room plans and the durable delivery state for each registration attempt."""
import asyncio
import logging
from datetime import timedelta
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import or_, select

from .db import Event, Registration, RoomAssignment, RoomPlan, dirty, now, utc
from .registration import quiet, transaction

HEADERS = ["ID мероприятия", "ID ответа формы", "ФИО участника", "Аудитория"]
CONFIRMED = ("Приду", "Опоздаю")
HELP_LABEL = "Как пройти к аудитории?"
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
log = logging.getLogger(__name__)


def event_for_edit(session, event_id):
    event = session.get(Event, event_id)
    if event is None or utc(event.starts_at) <= now():
        raise ValueError("Мероприятие не найдено или уже началось.")
    return event


def configure(session, event_id, choices):
    event_for_edit(session, event_id)
    if len(choices) not in (3, 4) or len(set(choices)) != len(choices) or any(
        not c or len(c) > 32 or "|" in c or c == "-" or c.startswith("=") for c in choices
    ):
        raise ValueError("Укажите три или четыре разных аудитории длиной до 32 символов через пробел.")
    plan = session.get(RoomPlan, event_id)
    value = "|".join(choices)
    if plan is None:
        session.add(RoomPlan(event_id=event_id, choices=value))
    elif plan.choices != value:
        plan.choices, plan.preview = value, None


def roster(session, event_id):
    return session.execute(select(Registration, RoomAssignment).outerjoin(RoomAssignment,
        (Registration.id == RoomAssignment.registration_id) &
        (Registration.generation == RoomAssignment.generation)).where(
        Registration.event_id == event_id)).all()


def stats(session, event_id):
    rows = [(r, a) for r, a in roster(session, event_id) if r.status not in {"cancelled", "expired"}]
    assigned = sum(bool(a and a.draft) for r, a in rows)
    published = sum(bool(a and a.published) for r, a in rows)
    return f"Распределено в черновике: {assigned}. Без аудитории: {len(rows)-assigned}. Опубликовано: {published}."


def stage(session, plan, values):
    if not values or values[0] != HEADERS:
        raise ValueError("Проверьте заголовки листа «Распределение».")
    rows = {r.source_id: (r, a) for r, a in roster(session, plan.event_id)}
    proposed = {}
    errors = []
    for line, cells in enumerate(values[1:], 2):
        if not any(cells):
            continue
        event, source, name, room = (list(map(lambda x: str(x).strip(), cells)) + [""]*4)[:4]
        if not event.isascii() or not event.isdecimal():
            errors.append(f"Строка {line}: неверный ID мероприятия.")
            continue
        if event != str(plan.event_id):
            continue
        if source not in rows or source in proposed:
            errors.append(f"Строка {line}: неизвестный или повторный ID ответа.")
            continue
        row, assignment = rows[source]
        if name != row.name or (room and room != "-" and room not in plan.choices.split("|")):
            errors.append(f"Строка {line}: проверьте ФИО и аудиторию.")
        if room not in {"", "-"} and row.status in {"expired", "cancelled"}:
            errors.append(f"Строка {line}: регистрация закрыта.")
        proposed[source] = room
    for source, (row, assignment) in rows.items():
        if assignment and assignment.published and row.status not in {"cancelled", "expired"} and not proposed.get(source):
            errors.append(f"ID {source}: для снятия опубликованного назначения укажите «-».")
    if errors:
        raise ValueError("\n".join(errors[:12]) + f"\nВсего ошибок: {len(errors)}.")
    for source, (row, assignment) in rows.items():
        room = proposed.get(source)
        room = None if room in {None, "", "-"} else room
        if room and assignment is None:
            assignment = RoomAssignment(registration_id=row.id, generation=row.generation)
            session.add(assignment)
        if assignment:
            assignment.draft = room
    plan.preview = uuid4().hex[:12]
    session.flush()


def publish(session, plan, token):
    if not token or token != plan.preview:
        raise ValueError("Сначала проверьте актуальный черновик командой /rooms_sync.")
    for row, a in roster(session, plan.event_id):
        if a and a.published != a.draft:
            a.published = a.draft
            a.version += 1
            a.retry_at = None
    plan.preview = None


def visible(session, row):
    if row.status == "main" and row.response in CONFIRMED:
        a = session.get(RoomAssignment, (row.id, row.generation))
        return a.published if a else None


def help_button(row):
    return InlineKeyboardButton(text=HELP_LABEL, callback_data=f"room:{row.id}:{row.generation}")


async def deliver(bot, factory, zone):
    timestamp = now()
    if quiet(timestamp):
        return
    with transaction(factory) as session:
        job = session.execute(select(RoomAssignment, Registration, Event)
            .join(Registration, Registration.id == RoomAssignment.registration_id)
            .join(Event, Event.id == Registration.event_id)
            .where(Registration.generation == RoomAssignment.generation, Registration.status == "main",
                   Registration.response.in_(CONFIRMED), Registration.blocked.is_(False),
                   Registration.telegram_id.is_not(None), Event.starts_at > timestamp,
                   RoomAssignment.version > RoomAssignment.sent_version,
                   or_(RoomAssignment.retry_at.is_(None), RoomAssignment.retry_at <= timestamp))
            .order_by(RoomAssignment.registration_id).limit(1)).first()
        if not job:
            return
        a, row, event = job
        room, previous, version = a.published, a.last_room, a.version
        if room == previous:
            a.sent_version = version
            return
        key = (row.id, row.generation)
        chat = row.telegram_id
        title = escape(event.title)
        date = utc(event.starts_at).astimezone(ZoneInfo(zone))
        when = f"Дата: {date.day} {MONTHS[date.month-1]} {date.year} года\nВремя начала: {date:%H:%M}"
        markup = InlineKeyboardMarkup(inline_keyboard=[[help_button(row)]]) if room else None
        if room is None:
            text = f"Назначение аудитории снято.\n\nМероприятие: {title}"
        elif previous:
            text = (f"🔄 Ваша аудитория изменилась!\n\nМероприятие: {title}\n"
                    f"Предыдущая аудитория: {escape(previous)}\n<b>Новая аудитория: {escape(room)}</b>")
        else:
            text = (f"📍 Ваша аудитория назначена!\n\nМероприятие: {title}\n{when}\n\n"
                    f"<b>Ваша аудитория: {escape(room)}</b>")
            if event.title.strip().casefold() == "эскиз":
                text += (
                    "\n\nДля участия в расследовании просим вас придерживаться "
                    "<b>делового стиля одежды</b>. Вам предстоит работать в составе "
                    "следственной группы, поэтому рекомендуем выбрать соответствующий образ."
                    "\n\nКак и подобает ответственным следователям, "
                    f"<b>подойдите к аудитории {escape(room)} немного заранее</b>, "
                    f"чтобы к {date:%H:%M} вся группа была готова начать расследование."
                )
        a.retry_at = timestamp + timedelta(minutes=5)
    wait = 0
    try:
        await bot.send_message(chat, text, reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        wait = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 0
        log.warning("Room notification failed registration=%s version=%s (%s)", key[0], version, type(exc).__name__)
        with transaction(factory) as session:
            a = session.get(RoomAssignment, key)
            if a.version == version:
                a.retry_at = now() + timedelta(seconds=wait or 300)
            if isinstance(exc, TelegramForbiddenError):
                row = session.get(Registration, key[0])
                if row.generation == key[1] and row.telegram_id == chat:
                    row.blocked = True
                    dirty(session)
        if wait:
            await asyncio.sleep(wait)
        return
    with transaction(factory) as session:
        a = session.get(RoomAssignment, key)
        a.sent_version, a.last_room, a.retry_at = version, room, None
