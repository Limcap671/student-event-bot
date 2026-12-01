import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from eventbot import final_reminders as final
from eventbot.db import Event, FinalDelivery, FinalSchedule, Registration, database, utc
from eventbot.registration import transaction
from eventbot.main import router
from test_rooms import assign, confirm, env, send
from test_reserve import T, bot, setup


@pytest.fixture
def scheduled(env, monkeypatch):
    factory, url, rid = env
    monkeypatch.setattr(final, "now", lambda: T)
    with transaction(factory) as s:
        s.add(FinalSchedule(event_id=1, send_at=T))
    return factory, url, rid


def tick(f, client):
    asyncio.run(final.deliver(client, f, "Europe/Moscow"))


@pytest.mark.parametrize("answer,state,expected", [
    ("Приду","main",1), ("Опоздаю","main",1), ("Не смогу прийти","main",0),
    ("Пока не знаю","main",0), ("Приду","cancelled",0), ("Приду","waiting",0),
    ("Приду","offered",0), (None,"main",0)])
def test_eligible_and_idempotent(scheduled, answer, state, expected):
    f, url, rid = scheduled
    with transaction(f) as s:
        r = s.get(Registration,rid)
        r.response, r.status = answer, state
        s.get(Event,1).enabled = False
    if expected:
        assign(f)
    client = bot()
    tick(f,client)
    tick(database(url),client)
    assert client.send_message.await_count == expected
    if expected:
        assert "Твоя аудитория: 301" in client.send_message.call_args.args[1]
        assert "Как пройти" in client.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].text
    with f() as s:
        assert s.scalar(select(func.count()).select_from(FinalDelivery)) == expected


def test_late_confirmation_room_assignment_and_change(scheduled):
    f,url,rid = scheduled
    client = bot()
    tick(f,client)
    client.send_message.assert_not_called()
    confirm(f,rid)
    tick(database(url),client)
    assert "📍 Аудиторию сообщим отдельно" in client.send_message.call_args.args[1]
    callback = SimpleNamespace(data=f"room:{rid}:1",from_user=SimpleNamespace(id=1),
        answer=AsyncMock(),message=SimpleNamespace(answer=AsyncMock()))
    handler = next(h.callback for h in router(SimpleNamespace(admins=set()),f,None,None).callback_query.handlers
                   if h.callback.__name__ == "room_help")
    asyncio.run(handler(callback))
    assert "@organizer" in callback.message.answer.call_args.args[0]
    assign(f)
    send(f,client)
    assert "301" in client.send_message.call_args.args[1]
    assign(f,"302")
    send(f,client)
    assert "изменилась" in client.send_message.call_args.args[1]
    assert "302" in client.send_message.call_args.args[1]
    tick(f,client)
    assert client.send_message.await_count == 3


def test_quiet_retry_restart_and_cancel(scheduled, monkeypatch):
    f,url,rid = scheduled
    confirm(f,rid)
    client = bot()
    monkeypatch.setattr(final,"now",lambda:T.replace(hour=20))
    tick(f,client)
    client.send_message.assert_not_called()
    monkeypatch.setattr(final,"now",lambda:T)
    client.send_message.side_effect = OSError()
    tick(f,client)
    tick(database(url),client)
    assert client.send_message.await_count == 1
    monkeypatch.setattr(final,"now",lambda:T+timedelta(minutes=5))
    client.send_message.side_effect = None
    with transaction(f) as s:
        s.get(Registration,rid).status = "cancelled"
    tick(f,client)
    assert client.send_message.await_count == 1
    with transaction(f) as s:
        s.get(Registration,rid).status = "main"
    tick(database(url),client)
    assert client.send_message.await_count == 2


def test_eskiz_scope_and_optional_note(monkeypatch):
    event = Event(id=3,title="Эскиз",starts_at=final.ESKIZ_START)
    assert final.schedule_for(SimpleNamespace(get=lambda *a:None,add=lambda x:None),event).send_at == final.ESKIZ_SEND
    body = final.message_text(event,"А-1","Europe/Moscow")
    assert all(part in body for part in ["4 декабря","19:30","90-х","10–15","А-1"])
    for key,value in [("id",4),("title","Другое"),("starts_at",final.ESKIZ_START+timedelta(days=1))]:
        previous = getattr(event,key)
        setattr(event,key,value)
        assert "90-х" not in final.message_text(event,None,"Europe/Moscow")
        setattr(event,key,previous)
    monkeypatch.setattr(final,"special_note",lambda event:"")
    assert "До встречи!" in final.message_text(event,None,"Europe/Moscow")


def test_schedule_command_moscow_and_off(scheduled):
    f, _, _ = scheduled
    handler = next(h.callback for h in router(SimpleNamespace(admins={7}),f,None,None).message.handlers
                   if h.callback.__name__ == "final_schedule")
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), answer=AsyncMock(),
                              text="/final 1 2026-11-10T18:00")
    asyncio.run(handler(message))
    with f() as session:
        assert utc(session.get(FinalSchedule,1).send_at) == T.replace(hour=15)
    message.text = "/final 1 off"
    asyncio.run(handler(message))
    with f() as session:
        assert session.get(FinalSchedule,1).send_at is None
