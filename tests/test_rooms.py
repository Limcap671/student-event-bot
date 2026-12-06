import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from eventbot import rooms
from eventbot.db import Registration, RoomPlan, database
from eventbot.main import router
from eventbot.registration import transaction
from eventbot.sheets import Sheets
from test_reserve import T, setup, add, action, bot


@pytest.fixture
def env(setup, monkeypatch):
    f, url = setup
    monkeypatch.setattr(rooms, "now", lambda: T)
    rid = add(f, 1)
    with transaction(f) as s:
        rooms.configure(s, 1, ["301", "302", "303", "304"])
    return f, url, rid


def sync(f, data, publish=True):
    with transaction(f) as s:
        plan = s.get(RoomPlan, 1)
        rooms.stage(s, plan, [rooms.HEADERS, *data])
        if publish:
            rooms.publish(s, plan, plan.preview)


def assign(f, room="301", source="1"):
    sync(f, [["1", source, "Студент", room]])


def test_three_rooms_can_be_published(env):
    f, _, rid = env
    with transaction(f) as s:
        rooms.configure(s, 1, ["301", "302", "303"])
        with pytest.raises(ValueError):
            rooms.configure(s, 1, ["301", "302", "302"])
    with pytest.raises(ValueError):
        assign(f, "304")
    assign(f, "303")
    confirm(f, rid)
    with transaction(f) as s:
        assert rooms.visible(s, s.get(Registration, rid)) == "303"


def confirm(f, rid, response="Приду"):
    with transaction(f) as s:
        s.get(Registration, rid).response = response


def send(f, client):
    asyncio.run(rooms.deliver(client, f, "Europe/Moscow"))


@pytest.mark.parametrize("answer", ["Приду", "Опоздаю"])
@pytest.mark.parametrize("confirmed_first", [True, False])
def test_confirmation_order(env, answer, confirmed_first):
    f, url, rid = env
    client = bot()
    if confirmed_first:
        confirm(f, rid, answer)
    else:
        assign(f)
    send(f, client)
    client.send_message.assert_not_called()
    if confirmed_first:
        assign(f)
    else:
        confirm(f, rid, answer)
    send(database(url), client)
    msg = client.send_message.call_args
    assert msg.args[0] == 1 and "Ваша аудитория: 301" in msg.args[1]
    assert msg.kwargs["reply_markup"].inline_keyboard[0][0].text == rooms.HELP_LABEL
    assign(f)
    send(database(url), client)
    assert client.send_message.await_count == 1
    assign(f, "302")
    send(f, client)
    assert "Предыдущая аудитория: 301" in client.send_message.call_args.args[1]
    assert "Новая аудитория: 302" in client.send_message.call_args.args[1]


@pytest.mark.parametrize("bad", [
    [["1","1","Студент","301"],["1","1","Студент","302"]],
    [["1","99","Студент","301"]], [["1","1","Чужое имя","301"]],
    [["1","1","Студент","999"]], [["1","1","Студент",""]], [],
])
def test_atomic_validation(env, bad):
    f, _, rid = env
    confirm(f, rid)
    assign(f)
    with pytest.raises(ValueError):
        sync(f, bad)
    with f() as s:
        assert rooms.visible(s, s.get(Registration, rid)) == "301"


def test_reserve_and_new_generation(env):
    from eventbot.reserve_delivery import cycle
    f, _, main = env
    reserve = add(f, 2)
    action(f, reserve, "join")
    assign(f, source="2")
    client = bot()
    send(f, client)
    client.send_message.assert_not_called()
    action(f, main, "cancel")
    asyncio.run(cycle(bot(), f, {999}))
    action(f, reserve, "accept")
    send(f, client)
    assert client.send_message.call_args.args[0] == 2
    action(f, reserve, "cancel")
    action(f, reserve, "again")
    confirm(f, reserve)
    with f() as s:
        assert rooms.visible(s, s.get(Registration, reserve)) is None
    send(f, client)
    assert client.send_message.await_count == 1


@pytest.mark.parametrize("answer", ["Пока не знаю", "Не смогу прийти"])
def test_changed_answer(env, answer):
    f, _, rid = env
    assign(f)
    confirm(f, rid, answer)
    client = bot()
    send(f, client)
    client.send_message.assert_not_called()
    confirm(f, rid)
    send(f, client)
    client.send_message.assert_awaited_once()


def test_retry_and_quiet_hours(env, monkeypatch):
    f, url, rid = env
    assign(f)
    confirm(f, rid)
    client = bot()
    monkeypatch.setattr(rooms, "now", lambda: T.replace(hour=3))
    send(f, client)
    client.send_message.assert_not_called()
    monkeypatch.setattr(rooms, "now", lambda: T)
    client.send_message.side_effect = [TimeoutError(), None]
    send(f, client)
    send(database(url), client)
    assert client.send_message.await_count == 1
    monkeypatch.setattr(rooms, "now", lambda: T + timedelta(minutes=5))
    send(database(url), client)
    send(f, client)
    assert client.send_message.await_count == 2


def test_block_and_withdraw(env):
    f, _, rid = env
    assign(f)
    confirm(f, rid)
    client = bot()
    send(f, client)
    assign(f, "-")
    send(f, client)
    assert "снято" in client.send_message.call_args.args[1]
    assign(f)
    client.send_message.side_effect = TelegramForbiddenError(method=SendMessage(chat_id=1,text="x"), message="blocked")
    send(f, client)
    with f() as s:
        assert s.get(Registration, rid).blocked


def test_commands_and_help(env):
    f, _, rid = env
    sheets = SimpleNamespace(room_rows=Mock(return_value=[rooms.HEADERS, ["1","1","Студент","302"]]))
    r = router(SimpleNamespace(admins={999}), f, sheets, asyncio.Lock())
    admin = next(h.callback for h in r.message.handlers if h.callback.__name__ == "room_admin")
    msg = SimpleNamespace(from_user=SimpleNamespace(id=1), text="/rooms_sync 1", answer=AsyncMock())
    asyncio.run(admin(msg))
    sheets.room_rows.assert_not_called()
    msg.from_user.id = 999
    asyncio.run(admin(msg))
    command = msg.answer.await_args.args[0].splitlines()[-1].removeprefix("Для публикации: ")
    confirm(f, rid)
    client = bot()
    send(f, client)
    client.send_message.assert_not_called()
    msg.text = command
    asyncio.run(admin(msg))
    send(f, client)
    cb = SimpleNamespace(from_user=SimpleNamespace(id=1), data=f"room:{rid}:1", answer=AsyncMock(),
                         message=SimpleNamespace(answer=AsyncMock()))
    handler = next(h.callback for h in r.callback_query.handlers if h.callback.__name__ == "room_help")
    asyncio.run(handler(cb))
    cb.message.answer.assert_awaited_once_with("📍 Не знаешь, как дойти до аудитории?\n\nНапиши @organizer")
    cb.from_user.id = 2
    asyncio.run(handler(cb))
    assert cb.message.answer.await_count == 1


def test_existing_manual_sheet_only_read():
    sheets = Sheets(SimpleNamespace(google_sheet_name="Bot", google_spreadsheet_id="book"))
    sheets.client = Mock()
    api = sheets.client.spreadsheets.return_value
    api.get.return_value.execute.return_value = {"sheets":[{"properties":{"title":"Распределение"}}]}
    api.values.return_value.get.return_value.execute.return_value = {"values":[rooms.HEADERS]}
    assert sheets.room_rows() == [rooms.HEADERS]
    api.batchUpdate.assert_not_called()
    api.values.return_value.update.assert_not_called()


def test_my_reads_only_published_room(env):
    f, _, rid = env
    confirm(f, rid)
    assign(f)
    sync(f, [["1","1","Студент","304"]], publish=False)
    r = router(SimpleNamespace(admins={999}), f, None, None)
    my = next(h.callback for h in r.message.handlers if h.callback.__name__ == "my_events")
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
    asyncio.run(my(message))
    reply = message.answer.await_args
    assert "Ваша аудитория: 301" in reply.args[0] and "304" not in reply.args[0]
    assert reply.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data == f"room:{rid}:1"


def test_restart_during_request(env, monkeypatch):
    f, url, rid = env
    confirm(f, rid)
    assign(f)
    interrupted = bot()
    interrupted.send_message.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        send(f, interrupted)
    restarted = database(url)
    client = bot()
    send(restarted, client)
    client.send_message.assert_not_called()
    monkeypatch.setattr(rooms, "now", lambda: T + timedelta(minutes=5))
    send(restarted, client)
    send(restarted, client)
    client.send_message.assert_awaited_once()


def test_failed_sync_invalidates_publish_code(env):
    f, _, rid = env
    sheets = SimpleNamespace(room_rows=Mock(return_value=[rooms.HEADERS, ["1","1","Студент","302"]]))
    r = router(SimpleNamespace(admins={999}), f, sheets, asyncio.Lock())
    command = next(h.callback for h in r.message.handlers if h.callback.__name__ == "room_admin")
    message = SimpleNamespace(from_user=SimpleNamespace(id=999), text="/rooms_sync 1", answer=AsyncMock())
    asyncio.run(command(message))
    publish = message.answer.await_args.args[0].splitlines()[-1].removeprefix("Для публикации: ")
    sheets.room_rows.return_value = [rooms.HEADERS, ["1","1","Студент","999"]]
    asyncio.run(command(message))
    assert "Всего ошибок: 1" in message.answer.await_args.args[0]
    message.text = publish
    asyncio.run(command(message))
    confirm(f, rid)
    with f() as s:
        assert rooms.visible(s, s.get(Registration, rid)) is None


@pytest.mark.parametrize("answer", ["Приду", "Опоздаю"])
@pytest.mark.parametrize("has_room", [True, False])
def test_scheduled_room_reminder(env, monkeypatch, answer, has_room):
    from eventbot import final_notice
    f, url, rid = env
    monkeypatch.setattr(final_notice, "now", lambda: T)
    monkeypatch.setattr("eventbot.main.now", lambda: T)
    client = bot()
    def tick(factory):
        asyncio.run(final_notice.deliver_final(client, factory, "Europe/Moscow"))
    tick(f)
    client.send_message.assert_not_called()
    confirm(f, rid, answer)
    if has_room:
        assign(f, "303")
        send(f, bot())
    tick(f)
    client.send_message.assert_not_called()
    handlers = router(SimpleNamespace(admins={999}), f, None, None).message.handlers
    command = next(handler.callback for handler in handlers if handler.callback.__name__ == "final_schedule")
    message = SimpleNamespace(from_user=SimpleNamespace(id=999),
                              text="/final 1 2026-11-10T12:00", answer=AsyncMock())
    asyncio.run(command(message))
    assert "10.11.2026 12:00 МСК" in message.answer.await_args.args[0]
    if not has_room:
        tick(f)
        client.send_message.assert_not_called()
        return
    client.send_message.side_effect = [TimeoutError(), None]
    tick(f)
    tick(database(url))
    assert client.send_message.await_count == 1
    monkeypatch.setattr(final_notice, "now", lambda: T + timedelta(minutes=5))
    tick(database(url))
    text = client.send_message.await_args.args[1]
    assert "«Встреча»" in text
    assert "Подойдите к аудитории <b>303</b>" in text
    tick(database(url))
    assert client.send_message.await_count == 2
