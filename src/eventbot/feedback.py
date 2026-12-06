"""One explicitly confirmed feedback campaign for the December 2026 Эскиз."""
import logging
from datetime import date, timedelta
from hashlib import sha256
from secrets import compare_digest, token_hex

from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import LinkPreviewOptions
from sqlalchemy import func, select

from .db import Event, FeedbackCampaign, FeedbackDelivery, Registration, now, utc
from .registration import MOSCOW, quiet, transaction

EVENT_ID = 3
MESSAGE = (
    '<b>Привет-привет!</b> 👋\n\n'
    'Надеемся, что тебе понравилось мероприятие и ты классно провёл(а) время! ❤️\n\n'
    '📝 Нам очень важно узнать твоё мнение! Пожалуйста, удели пару минут и '
    '<a href="https://forms.yandex.ru/u/6b13f6e849af47206a8788d0">'
    'заполни форму обратной связи</a>.\n\n'
    'Твои ответы помогут нам сделать следующие мероприятия ещё интереснее и лучше!\n\n'
    '💌 <b>Будем очень благодарны за твой отзыв!</b>'
)
MESSAGE_OPTIONS = {
    "parse_mode": "HTML",
    "link_preview_options": LinkPreviewOptions(is_disabled=True),
}
log = logging.getLogger(__name__)


def audience(session):
    return list(session.scalars(
        select(Registration.telegram_id).where(
            Registration.event_id == EVENT_ID, Registration.telegram_id.is_not(None),
        ).distinct().order_by(Registration.telegram_id)
    ))


def fingerprint(ids):
    # Invalidate an outstanding preview if the message changes during a deploy.
    return sha256((MESSAGE + "\n" + ",".join(map(str, ids))).encode()).hexdigest()


def preview(factory, admin_id):
    with transaction(factory) as session:
        event = session.get(Event, EVENT_ID)
        timestamp = now()
        if (event is None or event.title.strip().casefold() != "эскиз"
                or utc(event.starts_at).astimezone(MOSCOW).date() != date(2026, 12, 4)
                or utc(event.starts_at) >= timestamp):
            raise ValueError("Событие №3 должно быть прошедшим «Эскизом» от 4 декабря 2026.")
        campaign = session.get(FeedbackCampaign, EVENT_ID)
        if campaign and campaign.confirmed_at:
            raise ValueError("Рассылка уже подтверждена. Статистика — /feedback_status 3.")
        ids = audience(session)
        if not ids:
            raise ValueError("У мероприятия нет регистраций с привязанным Telegram ID.")
        unlinked = session.scalar(select(func.count()).select_from(Registration).where(
            Registration.event_id == EVENT_ID, Registration.telegram_id.is_(None),
        ))
        if campaign is None:
            campaign = FeedbackCampaign(event_id=EVENT_ID)
            session.add(campaign)
        campaign.admin_id = admin_id
        campaign.preview_code = token_hex(8)
        campaign.preview_expires_at = timestamp + timedelta(minutes=15)
        campaign.audience_hash = fingerprint(ids)
        campaign.message_html = MESSAGE
        return len(ids), unlinked, campaign.preview_code


def confirm(factory, admin_id, code):
    with transaction(factory) as session:
        campaign = session.get(FeedbackCampaign, EVENT_ID)
        timestamp = now()
        if campaign and campaign.confirmed_at:
            raise ValueError("Рассылка уже подтверждена. Статистика — /feedback_status 3.")
        if (campaign is None or campaign.admin_id != admin_id
                or utc(campaign.preview_expires_at) <= timestamp or not code.isascii()
                or not compare_digest(campaign.preview_code or "", code)):
            raise ValueError("Нужен действующий код из вашего предпросмотра /feedback_preview 3.")
        ids = audience(session)
        if campaign.audience_hash != fingerprint(ids):
            raise ValueError("Состав получателей или текст изменились. Повторите /feedback_preview 3.")
        campaign.confirmed_at = timestamp
        campaign.preview_code = None
        session.add_all(FeedbackDelivery(
            event_id=EVENT_ID, telegram_id=chat_id, state="pending", retry_at=timestamp,
        ) for chat_id in ids)
        return len(ids)


def report(factory):
    with factory() as session:
        campaign = session.get(FeedbackCampaign, EVENT_ID)
        if campaign is None or campaign.confirmed_at is None:
            return "Рассылка ещё не подтверждена. Предпросмотр — /feedback_preview 3."
        counts = dict(session.execute(
            select(FeedbackDelivery.state, func.count()).where(
                FeedbackDelivery.event_id == EVENT_ID,
            ).group_by(FeedbackDelivery.state)
        ).all())
    return (
        f"Обратная связь для «Эскиза»\n"
        f"Доставлено (принято Telegram): {counts.get('sent', 0)}\n"
        f"Недоступно: {counts.get('unavailable', 0)}\n"
        f"Ожидает: {counts.get('pending', 0)}\n"
        f"Исход пока неизвестен: {counts.get('uncertain', 0)}"
    )


def flood_delay(factory):
    with factory() as session:
        campaign = session.get(FeedbackCampaign, EVENT_ID)
        if campaign and campaign.flood_until:
            return max(0, (utc(campaign.flood_until) - now()).total_seconds())
    return 0


async def deliver_one(bot, factory):
    timestamp = now()
    if quiet(timestamp):
        return
    with transaction(factory) as session:
        campaign = session.get(FeedbackCampaign, EVENT_ID)
        if campaign is None or not campaign.confirmed_at:
            return
        if campaign.flood_until and utc(campaign.flood_until) > timestamp:
            return
        delivery = session.scalar(select(FeedbackDelivery).where(
            FeedbackDelivery.event_id == EVENT_ID, FeedbackDelivery.state == "pending",
            FeedbackDelivery.retry_at <= timestamp,
        ).order_by(FeedbackDelivery.retry_at, FeedbackDelivery.telegram_id).limit(1))
        if delivery is None:
            return
        chat_id, message_html = delivery.telegram_id, campaign.message_html
        # Commit the claim before contacting Telegram. After a crash a send
        # may already have succeeded, so this state is never retried.
        delivery.state = "uncertain"

    state, retry_at = "sent", None
    try:
        await bot.send_message(chat_id, message_html, **MESSAGE_OPTIONS)
    except TelegramRetryAfter as exc:
        state = "pending"
        retry_at = now() + timedelta(seconds=max(1, exc.retry_after))
    except (TelegramForbiddenError, TelegramNotFound):
        state = "unavailable"
    except TelegramBadRequest as exc:
        state = "unavailable" if "chat not found" in exc.message.lower() else "uncertain"
        if state == "uncertain":
            log.error("Feedback message rejected (%s)", type(exc).__name__)
    except TelegramAPIError as exc:
        state = "uncertain"
        log.warning("Feedback delivery outcome is unknown (%s)", type(exc).__name__)

    with transaction(factory) as session:
        delivery = session.get(FeedbackDelivery, (EVENT_ID, chat_id))
        delivery.state = state
        if retry_at:
            delivery.retry_at = retry_at
            campaign = session.get(FeedbackCampaign, EVENT_ID)
            if not campaign.flood_until or utc(campaign.flood_until) < retry_at:
                campaign.flood_until = retry_at
