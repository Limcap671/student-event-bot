"""Transactional seat allocation. All seat mutations use the same database lock."""
from contextlib import contextmanager
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, func

from .db import Event, Registration, History, dirty, now, utc

MOSCOW = ZoneInfo("Europe/Moscow")


@contextmanager
def transaction(factory):
    with factory() as session:
        try:
            if session.bind.dialect.name == "sqlite":
                session.execute(text("BEGIN IMMEDIATE"))
            else:
                session.execute(text("SELECT pg_advisory_xact_lock(817260712)"))
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise


def record(session, row, action):
    session.add(History(registration_id=row.id, generation=row.generation, action=action))
    dirty(session)


def quiet(timestamp):
    return not 9 <= timestamp.astimezone(MOSCOW).hour < 22


def offer_time(timestamp):
    local = timestamp.astimezone(MOSCOW)
    morning = local.replace(hour=9, minute=0, second=0, microsecond=0)
    if local < morning:
        return morning
    if local + timedelta(hours=6) <= local.replace(hour=22, minute=0, second=0, microsecond=0):
        return local
    return morning + timedelta(days=1)


def rows_for(session, event):
    session.flush()
    return list(session.scalars(select(Registration).where(Registration.event_id == event.id)))


def available(session, event):
    session.flush()
    used = session.scalar(select(func.count()).select_from(Registration).where(
        Registration.event_id == event.id, Registration.status.in_(["main", "reserved", "offered"])))
    return event.capacity is None or used < event.capacity


def allocate(session, row, event):
    # Exclude the candidate's previous/default main status from occupied seats.
    row.status = "pending"
    waiting = session.scalar(select(Registration.id).where(
        Registration.event_id == event.id, Registration.status == "waiting").limit(1)) is not None
    row.status = "main" if available(session, event) and not waiting else "pending"
    row.notified = False
    session.flush()
    record(session, row, "registered:" + row.status)


def position(session, row):
    queue = list(session.scalars(select(Registration).where(
        Registration.event_id == row.event_id, Registration.status == "waiting").order_by(
        Registration.queued_at, Registration.id)))
    return next((i for i, r in enumerate(queue, 1) if r.id == row.id), 0)


def cancel(session, row, action="cancelled"):
    row.status = action
    row.offer_deadline = row.reserved_at = None
    row.offer_token += 1
    if action == "cancelled":
        row.response = "Не смогу прийти"
        row.responded_at = now()
    record(session, row, action)


def expire(session, event, timestamp):
    for row in rows_for(session, event):
        if row.status == "offered" and utc(row.offer_deadline) <= timestamp:
            cancel(session, row, "expired")
        elif row.status == "reserved" and utc(row.reserved_at) + timedelta(minutes=5) <= timestamp:
            # Delivery was uncertain. Keep the queue position but invalidate old buttons.
            row.status, row.reserved_at = "waiting", None
            row.offer_token += 1
            record(session, row, "send_interrupted")


def act(factory, registration_id, user_id, generation, token, action):
    with transaction(factory) as session:
        row = session.get(Registration, registration_id)
        if row is None or row.telegram_id != user_id:
            raise ValueError("Регистрация не найдена")
        event = session.get(Event, row.event_id)
        expire(session, event, now())
        if row.generation != generation or row.offer_token != token:
            raise ValueError("Кнопка устарела. Открой «Мои мероприятия» заново.")
        if utc(event.starts_at) <= now():
            raise ValueError("Мероприятие завершено")
        if action == "cancel" and row.status not in {"cancelled", "expired"}:
            cancel(session, row)
        elif action == "join" and row.status == "pending":
            timestamps = [utc(r.queued_at) for r in rows_for(session, event)
                          if r.status == "waiting" and r.queued_at]
            row.status = "waiting"
            row.queued_at = max([now()] + [t + timedelta(microseconds=1) for t in timestamps])
            record(session, row, "joined_queue")
        elif action == "again" and row.status in {"cancelled", "expired"}:
            if not event.registration_open:
                raise ValueError("Регистрация закрыта")
            row.generation += 1
            row.response = row.responded_at = row.last_sent_at = row.next_attempt_at = None
            row.queued_at = None
            row.sends = 0
            row.blocked = False
            row.manual_notified = False
            row.delivery_error = None
            allocate(session, row, event)
        elif action in {"accept", "decline"} and row.status == "offered":
            if action == "decline":
                cancel(session, row)
            else:
                row.status, row.response, row.responded_at = "main", "Приду", now()
                row.offer_deadline = row.reserved_at = None
                row.offer_token += 1
                record(session, row, "offer_accepted")
        else:
            raise ValueError("Действие уже выполнено или кнопка устарела")


def status(session, row, event):
    if utc(event.starts_at) <= now():
        return "Мероприятие завершено"
    if row.status == "waiting":
        return f"В резерве — позиция №{position(session, row)}"
    if row.status == "offered" and utc(row.offer_deadline) > now():
        return "Предложено место — ответить до " + utc(row.offer_deadline).astimezone(MOSCOW).strftime("%d.%m %H:%M")
    if row.status == "offered":
        return "Предложение истекло"
    if row.status == "main":
        if row.response in {"Приду", "Опоздаю"}:
            return "Участие подтверждено"
        return "Ожидается подтверждение" if row.sends else "В основном списке"
    return {"pending": "Основные места заняты — можно вступить в резерв",
            "reserved": "Подготавливается предложение места", "cancelled": "Регистрация отменена",
            "expired": "Предложение истекло"}[row.status]
