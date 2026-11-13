import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from eventbot.db import database, Event, Registration, History, utc
from eventbot.importer import Row, import_rows, connect
from eventbot.registration import act, transaction, offer_time, quiet, status, cancel
from eventbot.reserve_delivery import cycle

T = datetime(2026, 11, 10, 9, tzinfo=timezone.utc)  # noon Moscow


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for module in ("eventbot.registration", "eventbot.reserve_delivery", "eventbot.db", "eventbot.importer", "eventbot.main"):
        monkeypatch.setattr(module + ".now", lambda: T, raising=False)
    url = f"sqlite:///{tmp_path / 'queue.db'}"
    factory = database(url)
    with factory.begin() as s:
        s.add(Event(id=1, title="Встреча", starts_at=T + timedelta(days=2),
                    organizer="organizer", capacity=1, enabled=True))
    return factory, url


def add(factory, n):
    handle = f"student{n}"
    import_rows(factory, 1, [Row(str(n), handle, "Студент", "101")])
    connect(factory, n, handle)
    with factory() as s:
        return s.scalar(select(Registration).where(Registration.telegram_id == n)).id


def action(factory, rid, code):
    with factory() as s:
        row = s.get(Registration, rid)
        args = row.telegram_id, row.generation, row.offer_token
    act(factory, rid, *args, code)


def bot():
    return SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
                           edit_message_text=AsyncMock())


@pytest.mark.parametrize("hour,day,send_hour", [(9,10,9), (12,10,12), (16,10,16), (18,11,9), (20,11,9), (2,10,9)])
def test_schedule(hour, day, send_hour):
    from eventbot.registration import MOSCOW
    t = datetime(2026,11,10,hour,tzinfo=MOSCOW)
    assert offer_time(t) == datetime(2026,11,day,send_hour,tzinfo=MOSCOW)
    assert quiet(t) == (hour < 9 or hour >= 22)


def test_last_seat_concurrent_imports(setup):
    f, _ = setup
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda n: add(f, n), range(1,6)))
    with f() as s:
        rows = list(s.scalars(select(Registration)))
        assert sum(r.status == "main" for r in rows) == 1
        assert sum(r.status == "pending" for r in rows) == 4


def test_fifo_decline_expiry_and_stale_buttons(setup, monkeypatch):
    f, _ = setup
    first, second, third = [add(f,n) for n in range(1,4)]
    action(f, third, "join")
    action(f, second, "join")  # third explicitly joined first
    action(f, first, "cancel")
    b = bot()
    asyncio.run(cycle(b,f,{999}))
    with f() as s:
        r = s.get(Registration, third)
        assert r.status == "offered"
        assert utc(r.offer_deadline) == T + timedelta(hours=6)
        old = r.telegram_id, r.generation, r.offer_token
    action(f,third,"decline")
    asyncio.run(cycle(b,f,{999}))
    with f() as s:
        assert s.get(Registration,second).status == "offered"
    with pytest.raises(ValueError):
        act(f,third,*old,"accept")
    monkeypatch.setattr("eventbot.registration.now", lambda:T+timedelta(hours=6))
    monkeypatch.setattr("eventbot.reserve_delivery.now", lambda:T+timedelta(hours=6))
    asyncio.run(cycle(b,f,{999}))
    with f() as s:
        assert s.get(Registration,second).status == "expired"
        assert "expired" in list(s.scalars(select(History.action)))


def test_rejoin_tail_and_confirmation_cancel(setup):
    f,_ = setup
    a,b,c = [add(f,n) for n in range(1,4)]
    action(f,b,"join")
    action(f,c,"join")
    action(f,b,"cancel")
    action(f,b,"again")
    action(f,b,"join")
    with f() as s:
        from eventbot.registration import position
        assert position(s,s.get(Registration,c)) == 1
        assert position(s,s.get(Registration,b)) == 2
        assert s.get(Registration,b).generation == 2
    with transaction(f) as s:
        s.get(Registration,a).response = "Приду"
    action(f,a,"cancel")
    asyncio.run(cycle(bot(),f,{999}))
    action(f,c,"accept")
    with f() as s:
        r=s.get(Registration,c)
        assert status(s,r,s.get(Event,1)) == "Участие подтверждено"
    with pytest.raises(ValueError):
        action(f,c,"accept")


def test_restart_delayed_and_send_failure(setup,monkeypatch):
    f,url=setup
    a,b,c=[add(f,n) for n in range(1,4)]
    action(f,b,"join")
    action(f,c,"join")
    action(f,a,"cancel")
    late=T.replace(hour=15)  # 18:00 Moscow
    monkeypatch.setattr("eventbot.reserve_delivery.now",lambda:late)
    client=bot()
    asyncio.run(cycle(client,f,{999}))
    client.send_message.assert_not_called()
    f=database(url)
    morning=(T+timedelta(days=1)).replace(hour=6)
    monkeypatch.setattr("eventbot.reserve_delivery.now",lambda:morning)
    client.send_message.side_effect=RuntimeError("offline")
    asyncio.run(cycle(client,f,{999}))
    with f() as s:
        assert s.get(Registration,b).status == "waiting"
        assert s.get(Registration,b).response is None
    client.send_message.side_effect=None
    f=database(url)
    asyncio.run(cycle(client,f,{999}))
    assert client.send_message.await_count == 1
    monkeypatch.setattr("eventbot.reserve_delivery.now",lambda:morning+timedelta(minutes=5))
    asyncio.run(cycle(client,f,{999}))
    with f() as s:
        assert s.get(Registration,b).status == "offered"
        assert s.get(Registration,c).status == "waiting"


def test_multiple_free_places_and_priority(setup):
    f,_=setup
    with transaction(f) as s:
        s.get(Event,1).capacity=2
    a,b,c,d=[add(f,n) for n in range(1,5)]
    action(f,c,"join")
    action(f,d,"join")
    action(f,a,"cancel")
    action(f,b,"cancel")
    newcomer=add(f,5)
    with f() as s:
        assert s.get(Registration,newcomer).status == "pending"
    asyncio.run(cycle(bot(),f,{999}))
    asyncio.run(cycle(bot(),f,{999}))
    with f() as s:
        assert all(s.get(Registration,n).status == "offered" for n in (c,d))


def test_manual_alert_and_closed_registration(setup):
    f,_=setup
    a,b=[add(f,n) for n in (1,2)]
    action(f,b,"join")
    action(f,a,"cancel")
    with transaction(f) as s:
        s.get(Event,1).starts_at=T+timedelta(hours=5)
        s.get(Event,1).registration_open=False
    with pytest.raises(ValueError,match="закрыта"):
        action(f,a,"again")
    client=bot()
    asyncio.run(cycle(client,f,{999}))
    asyncio.run(cycle(client,f,{999}))
    assert client.send_message.call_count == 1
    assert client.send_message.call_args.args[0] == 999


def test_manual_partial_failure_survives_restart(setup, monkeypatch):
    f, url = setup
    a, b = add(f, 1), add(f, 2)
    action(f, b, "join")
    action(f, a, "cancel")
    with transaction(f) as session:
        session.get(Event, 1).starts_at = T + timedelta(hours=5)
    client = bot()
    client.send_message.side_effect = [RuntimeError("offline"), None, None]
    for _ in range(3):
        asyncio.run(cycle(client, database(url), {111, 222}))
    assert [call.args[0] for call in client.send_message.await_args_list] == [111, 222]
    monkeypatch.setattr("eventbot.reserve_delivery.now", lambda: T + timedelta(minutes=5))
    asyncio.run(cycle(client, database(url), {111, 222}))
    assert [call.args[0] for call in client.send_message.await_args_list] == [111, 222, 111]


def test_pending_retry_after_restart(setup, monkeypatch):
    f, url = setup
    add(f, 1)
    pending = add(f, 2)
    client = bot()
    client.send_message.side_effect = [RuntimeError("offline"), None]
    asyncio.run(cycle(client, f, {999}))
    with f() as session:
        assert not session.get(Registration, pending).notified
    asyncio.run(cycle(client, database(url), {999}))
    assert client.send_message.await_count == 1
    monkeypatch.setattr("eventbot.reserve_delivery.now", lambda: T + timedelta(minutes=5))
    asyncio.run(cycle(client, database(url), {999}))
    with f() as session:
        assert session.get(Registration, pending).notified


def test_forbidden_offer_releases_seat_without_student_response(setup):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    factory, _ = setup
    main, first, second = [add(factory, n) for n in (1, 2, 3)]
    action(factory, first, "join")
    action(factory, second, "join")
    action(factory, main, "cancel")
    client = bot()
    client.send_message.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=2, text="test"), message="blocked")
    asyncio.run(cycle(client, factory, {999}))
    client.send_message.side_effect = None
    asyncio.run(cycle(client, factory, {999}))
    with factory() as session:
        failed = session.get(Registration, first)
        assert failed.status == "expired" and failed.blocked
        assert failed.response is None and failed.responded_at is None
        assert session.get(Registration, second).status == "offered"


def test_duplicate_buttons_and_cancel_before_reminder(setup):
    from eventbot.delivery import due
    f,_=setup
    a=add(f,1)
    with f() as s:
        r=s.get(Registration,a)
        old=(r.telegram_id,r.generation,r.offer_token)
    action(f,a,"cancel")
    with pytest.raises(ValueError):
        act(f,a,*old,"cancel")
    with f() as s:
        r=s.get(Registration,a)
        assert not due(r,s.get(Event,1),T)
        assert r.sends == 0
        assert status(s,r,s.get(Event,1)) == "Регистрация отменена"
    action(f,a,"again")
    with pytest.raises(ValueError):
        act(f,a,*old,"cancel")
    with f() as s:
        assert status(s,s.get(Registration,a),s.get(Event,1)) == "В основном списке"


def test_interrupted_offer_releases_lease(setup,monkeypatch):
    f,url=setup
    a,b=add(f,1),add(f,2)
    action(f,b,"join")
    action(f,a,"cancel")
    with transaction(f) as s:
        r=s.get(Registration,b)
        r.status,r.reserved_at="reserved",T-timedelta(minutes=6)
    asyncio.run(cycle(bot(),database(url),{999}))
    with f() as s:
        assert s.get(Registration,b).status == "offered"
        assert s.get(Registration,b).offer_token > 0
        assert "send_interrupted" in list(s.scalars(select(History.action)))


def test_upgrade_existing_schema_is_idempotent(setup):
    from sqlalchemy import text
    f,url=setup
    a=add(f,1)
    with f.kw["bind"].begin() as connection:
        for column in ("capacity", "registration_open"):
            connection.execute(text(f"ALTER TABLE events DROP COLUMN {column}"))
        for column in ("status", "generation", "queued_at", "offer_token", "offer_deadline",
                       "reserved_at", "notified", "manual_notified"):
            connection.execute(text(f"ALTER TABLE registrations DROP COLUMN {column}"))
    f=database(url)
    f=database(url)
    with f() as s:
        assert s.get(Registration,a).status == "main"
        assert s.get(Event,1).capacity is None
        assert s.get(Registration,a).telegram_id == 1


def test_reminders_observe_moscow_quiet_hours(setup):
    from eventbot.delivery import due
    f,_=setup
    a=add(f,1)
    with f() as s:
        r,e=s.get(Registration,a),s.get(Event,1)
        assert due(r,e,T)
        assert not due(r,e,T.replace(hour=19))  # 22:00 Moscow
        assert not due(r,e,T.replace(hour=5))   # 08:00 Moscow
        assert due(r,e,T.replace(hour=6))


def test_reminder_buttons_after_reregistration(setup):
    from eventbot.delivery import keyboard
    from eventbot.main import router
    f,_=setup
    a=add(f,1)
    action(f,a,"cancel")
    action(f,a,"again")
    with f() as s:
        r=s.get(Registration,a)
        data=keyboard(r.id,r.generation,r.offer_token).inline_keyboard[0][0].callback_data
    callback=SimpleNamespace(data=data,from_user=SimpleNamespace(id=1),answer=AsyncMock(),
                             message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock()))
    handler=router(SimpleNamespace(admins={999}),f,None,None).callback_query.handlers[0].callback
    asyncio.run(handler(callback))
    with f() as s:
        assert s.get(Registration,a).response == "Приду"
    callback.message.answer.assert_not_called()
    assert callback.message.edit_text.call_args.kwargs["reply_markup"] is None
    assert callback.message.edit_text.call_args.args[0] == "✅ Участие в мероприятии «Встреча» подтверждено."


def test_seat_actions_edit_one_card_instead_of_sending_duplicates(setup):
    from eventbot.main import router
    f,_=setup
    a=add(f,1)
    handlers=router(SimpleNamespace(admins={999}),f,None,None)
    handler=next(h.callback for h in handlers.callback_query.handlers if h.callback.__name__ == "seat_action")
    with f() as s:
        r=s.get(Registration,a)
        prefix=f"seat:{a}:{r.generation}:{r.offer_token}:"
    callback=SimpleNamespace(data=prefix+"confirm",from_user=SimpleNamespace(id=1),answer=AsyncMock(),
        message=SimpleNamespace(answer=AsyncMock(),edit_text=AsyncMock()))
    asyncio.run(handler(callback))
    with f() as s:
        title=s.get(Event,1).title
        assert s.get(Registration,a).response == "Приду"
    assert callback.message.edit_text.call_args.args[0] == f"✅ Участие в мероприятии «{title}» подтверждено."
    assert callback.message.edit_text.call_args.kwargs["reply_markup"] is None
    my_handler=next(h.callback for h in handlers.message.handlers if h.callback.__name__ == "my_events")
    message=SimpleNamespace(from_user=SimpleNamespace(id=1),answer=AsyncMock())
    asyncio.run(my_handler(message))
    labels=[b.text for line in message.answer.call_args.kwargs["reply_markup"].inline_keyboard for b in line]
    assert any("Отменить" in label for label in labels)
    assert not any("Подтвердить" in label for label in labels)
    callback.data=prefix+"ask"
    asyncio.run(handler(callback))
    assert callback.message.edit_text.call_args.args[0] == "Отменить регистрацию?"
    callback.data=prefix+"cancel"
    asyncio.run(handler(callback))
    assert "Регистрация отменена" in callback.message.edit_text.call_args.args[0]
    callback.message.answer.assert_not_called()


def test_start_menu_button_opens_registrations(setup):
    from eventbot.main import router

    factory, _ = setup
    add(factory, 1)
    handlers = router(SimpleNamespace(admins=set()), factory, None, None).message.handlers
    start = next(h.callback for h in handlers if h.callback.__name__ == "start")
    message = SimpleNamespace(from_user=SimpleNamespace(id=1, username="student1"), answer=AsyncMock())
    asyncio.run(start(message))
    menu = message.answer.await_args.kwargs["reply_markup"]
    assert menu.is_persistent
    message.text = menu.keyboard[0][0].text
    assert message.text == "Мои мероприятия"
    button_handler = next(h for h in handlers if h.callback.__name__ == "my_events")
    matched, _ = asyncio.run(button_handler.check(message))
    assert matched
    asyncio.run(button_handler.callback(message))
    assert "Встреча" in message.answer.await_args.args[0]
