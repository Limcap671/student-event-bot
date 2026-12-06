import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy import select

from eventbot import feedback
from eventbot.db import Event, FeedbackDelivery, Registration, database
from eventbot.main import router


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'feedback.db'}"
    factory = database(url)
    clock = [datetime(2026, 12, 6, 7, tzinfo=timezone.utc)]
    monkeypatch.setattr(feedback, "now", lambda: clock[0])
    with factory.begin() as session:
        for event_id in (3, 4):
            session.add(Event(id=event_id, title="Эскиз", organizer="organizer",
                              starts_at=datetime(2026, 12, 4, 12, tzinfo=timezone.utc)))
        for index, (event_id, chat_id, status) in enumerate([
            (3, 101, "main"), (3, 102, "cancelled"), (3, 103, "reserve"),
            (3, None, "main"), (4, 104, "main"),
        ]):
            session.add(Registration(event_id=event_id, telegram_id=chat_id, status=status,
                                     name="Test", source_id=str(index), username=f"test{index}"))
    return factory, url, clock


def test_admin_preview_and_confirmation(campaign):
    factory, _, _ = campaign
    handlers = router(SimpleNamespace(admins={900, 901}), factory, None, None).message.handlers
    handler = next(h.callback for h in handlers if h.callback.__name__ == "feedback_admin")

    def command(user, text):
        message = SimpleNamespace(text=text, from_user=SimpleNamespace(id=user), answer=AsyncMock())
        asyncio.run(handler(message))
        return message.answer

    command(101, "/feedback_preview 3").assert_not_awaited()
    preview = command(900, "/feedback_preview@bot 3")
    first, second = preview.await_args_list
    assert first.args == (feedback.MESSAGE,)
    assert first.kwargs["parse_mode"] == "HTML"
    assert '<a href="https://forms.yandex.ru/u/6b13f6e849af47206a8788d0">заполни форму обратной связи</a>.' in first.args[0]
    assert "Уникальных получателей: 3. Регистраций без Telegram ID: 1." in second.args[0]
    confirmation = second.args[0].splitlines()[-1]
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(feedback.deliver_one(bot, factory))
    bot.send_message.assert_not_awaited()
    command(101, confirmation).assert_not_awaited()
    assert "вашего предпросмотра" in command(901, confirmation).await_args.args[0]
    assert "В очереди: 3" in command(900, confirmation).await_args.args[0]
    assert "уже подтверждена" in command(900, confirmation).await_args.args[0]
    with factory() as session:
        assert set(session.scalars(select(FeedbackDelivery.telegram_id))) == {101, 102, 103}


def test_stale_preview_cannot_confirm(campaign):
    factory, _, clock = campaign
    _, _, expired = feedback.preview(factory, 900)
    clock[0] += timedelta(minutes=15)
    with pytest.raises(ValueError, match="действующий код"):
        feedback.confirm(factory, 900, expired)
    _, _, stale = feedback.preview(factory, 900)
    with factory.begin() as session:
        row = session.scalar(select(Registration).where(Registration.event_id == 3,
                                                        Registration.telegram_id.is_(None)))
        row.telegram_id = 105
    with pytest.raises(ValueError, match="изменились"):
        feedback.confirm(factory, 900, stale)
    assert "ещё не подтверждена" in feedback.report(factory)


def test_delivery_flood_block_and_restart(campaign):
    factory, url, clock = campaign
    _, _, code = feedback.preview(factory, 900)
    feedback.confirm(factory, 900, code)
    request = SendMessage(chat_id=101, text="test")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
        TelegramRetryAfter(request, "test flood", 30),
        TelegramForbiddenError(request, "test blocked"),
        TelegramNetworkError(request, "test timeout"),
        None,
    ]))

    asyncio.run(feedback.deliver_one(bot, factory))
    restarted = database(url)
    assert feedback.flood_delay(restarted) == 30
    asyncio.run(feedback.deliver_one(bot, restarted))
    assert bot.send_message.await_count == 1

    clock[0] = clock[0].replace(hour=19)  # 22:00 in Moscow
    asyncio.run(feedback.deliver_one(bot, restarted))
    assert bot.send_message.await_count == 1
    clock[0] += timedelta(hours=11)
    for _ in range(4):
        asyncio.run(feedback.deliver_one(bot, restarted))
    assert [call.args[0] for call in bot.send_message.await_args_list] == [101, 102, 103, 101]
    assert "Доставлено (принято Telegram): 1\nНедоступно: 1\nОжидает: 0\nИсход пока неизвестен: 1" in feedback.report(restarted)


def test_interrupted_send_is_not_replayed(campaign):
    factory, url, _ = campaign
    _, _, code = feedback.preview(factory, 900)
    feedback.confirm(factory, 900, code)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(feedback.deliver_one(bot, factory))

    restarted = database(url)
    with restarted() as session:
        assert session.get(FeedbackDelivery, (3, 101)).state == "uncertain"
    bot.send_message = AsyncMock()
    asyncio.run(feedback.deliver_one(bot, restarted))
    assert bot.send_message.await_args.args[0] == 102
