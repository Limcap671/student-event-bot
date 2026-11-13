import asyncio
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from openpyxl import Workbook
from sqlalchemy import select

from eventbot.db import Event, Registration, Revision, database, dirty, now
from eventbot.delivery import due, send_one
from eventbot.importer import Row, connect, import_rows, parse_xlsx
from eventbot.sheets import Sheets


@pytest.fixture
def factory(tmp_path, monkeypatch):
    # Legacy reminder tests isolate eligibility; quiet-hour boundaries have separate tests.
    monkeypatch.setattr("eventbot.delivery.quiet", lambda timestamp: False)
    factory = database(f"sqlite:///{tmp_path / 'test.db'}")
    with factory.begin() as session:
        session.add(Event(id=1, title="Встреча", starts_at=now() + timedelta(days=2),
                          organizer="organizer", enabled=True))
    return factory


def row(source="1", handle="student"):
    return Row(source, handle, "Студент", "Группа")


def test_start_before_import_and_reimport_preserves_answer(factory):
    assert connect(factory, 123, "Student") == []
    assert import_rows(factory, 1, [row()]) == (1, 0, 1)
    with factory.begin() as session:
        registration = session.scalar(select(Registration))
        registration.response = "Приду"
        registration.sends = 2
    assert import_rows(factory, 1, [row()]) == (0, 1, 0)
    with factory() as session:
        registration = session.scalar(select(Registration))
        assert (registration.telegram_id, registration.response, registration.sends) == (123, "Приду", 2)


def test_duplicate_username_import_rejected(factory):
    connect(factory, 123, "student")
    with pytest.raises(ValueError, match="Повторная регистрация"):
        import_rows(factory, 1, [row("1"), row("2")])
    with factory() as session:
        assert list(session.scalars(select(Registration))) == []


@pytest.mark.parametrize("args,user,valid", [
    ("1 5 12 4",999,True), ("1 1 1 0",999,True),
    ("1 0 12 4",999,False), ("1 5 0 4",999,False),
    ("1 5 12 11",999,False), ("1 5 12 4",123,False),
    ("999 5 12 4",999,False), ("1 5 12",999,False)])
def test_reminder_settings_validation_and_permissions(factory,args,user,valid):
    from eventbot.main import router
    handlers=router(SimpleNamespace(admins={999}),factory,None,None)
    handler=next(h.callback for h in handlers.message.handlers if h.callback.__name__ == "reminders")
    message=SimpleNamespace(text=f"/reminders {args}",from_user=SimpleNamespace(id=user),answer=AsyncMock())
    asyncio.run(handler(message))
    with factory() as session:
        e=session.get(Event,1)
        expected=tuple(map(int,args.split()[1:])) if valid else (3,24,2)
        assert (e.days_before,e.reminder_hours,e.max_reminders) == expected
    if user != 999:
        message.answer.assert_not_called()


def test_changed_reminders_use_last_send_without_resetting_answers(factory):
    from eventbot.main import router
    import_rows(factory,1,[row()])
    connect(factory,123,"student")
    timestamp=now()
    with factory.begin() as session:
        r=session.scalar(select(Registration))
        r.sends,r.last_sent_at=1,timestamp-timedelta(hours=12)
        assert not due(r,session.get(Event,1),timestamp)
    handlers=router(SimpleNamespace(admins={999}),factory,None,None)
    handler=next(h.callback for h in handlers.message.handlers if h.callback.__name__ == "reminders")
    message=SimpleNamespace(text="/reminders 1 3 1 2",from_user=SimpleNamespace(id=999),answer=AsyncMock())
    asyncio.run(handler(message))
    with factory() as session:
        r=session.scalar(select(Registration))
        assert due(r,session.get(Event,1),timestamp)
        assert r.sends == 1
        assert r.last_sent_at is not None
    with factory.begin() as session:
        session.scalar(select(Registration)).response="Приду"
    message.text="/reminders 1 3 1 5"
    asyncio.run(handler(message))
    with factory() as session:
        r=session.scalar(select(Registration))
        assert r.response == "Приду"
        assert not due(r,session.get(Event,1),timestamp)
    message.text="/reminders 1"
    asyncio.run(handler(message))
    assert "Повторов после первого запроса: 5" in message.answer.call_args.args[0]


@pytest.mark.parametrize("user_id,found", [(123, True), (456, False)])
def test_contact_only_shows_own_events_without_changing_response(factory, user_id, found):
    from eventbot.main import router

    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    handlers = router(SimpleNamespace(admins={999}), factory, None, None)
    handler = next(h.callback for h in handlers.message.handlers if h.callback.__name__ == "contact")
    message = SimpleNamespace(from_user=SimpleNamespace(id=user_id), answer=AsyncMock())
    asyncio.run(handler(message))
    text = message.answer.call_args.args[0]
    assert ("@organizer" in text) == found
    assert ("Встреча" in text) == found
    if not found:
        assert "/start" in text
    with factory() as session:
        assert session.scalar(select(Registration)).response is None


def test_username_transfer_does_not_steal_binding(factory):
    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    connect(factory, 456, "student")
    with factory() as session:
        assert session.scalar(select(Registration)).telegram_id == 123


def test_changed_bound_username_rolls_back_entire_import(factory):
    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    with pytest.raises(ValueError):
        import_rows(factory, 1, [row("2", "another"), row("1", "changed")])
    with factory() as session:
        assert len(list(session.scalars(select(Registration)))) == 1


def workbook_bytes(rows):
    workbook = Workbook()
    for cells in rows:
        workbook.active.append(cells)
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


COLUMNS = ("ID ответа", "Telegram", "ФИО", "Группа")


def test_parser_normalizes_username_and_rejects_duplicates():
    rows = [COLUMNS, ["1", " @STUDENT ", "Иванов", "101"]]
    assert parse_xlsx(workbook_bytes(rows), COLUMNS)[0].username == "student"
    rows.append(["1", "another", "Петров", "102"])
    with pytest.raises(ValueError, match="повторяется"):
        parse_xlsx(workbook_bytes(rows), COLUMNS)


def test_parser_rejects_formula():
    with pytest.raises(ValueError, match="формулы"):
        parse_xlsx(workbook_bytes([COLUMNS, ["1", "student", "=1+1", "101"]]), COLUMNS)


def test_reminders_stop_on_answer_start_limit_and_pause(factory):
    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    with factory() as session:
        r, e = session.scalar(select(Registration)), session.get(Event, 1)
        time = now()
        assert due(r, e, time)
        r.last_sent_at, r.sends = time, 1
        assert not due(r, e, time)
        assert due(r, e, time + timedelta(hours=25))
        r.sends = 3
        assert not due(r, e, time + timedelta(hours=25))
        r.sends, r.response = 1, "Пока не знаю"
        assert not due(r, e, time + timedelta(hours=25))
        r.response = None
        assert not due(r, e, time + timedelta(days=3))
        e.enabled = False
        assert not due(r, e, time + timedelta(hours=25))


def test_delivery_and_block_handling(factory):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            raise TelegramForbiddenError(method=SendMessage(chat_id=chat_id, text=text), message="blocked")

    asyncio.run(send_one(Bot(), factory, "Europe/Moscow"))
    with factory() as session:
        registration = session.scalar(select(Registration))
        assert registration.blocked
        assert registration.sends == 0
    connect(factory, 123, "student")
    with factory() as session:
        assert not session.scalar(select(Registration)).blocked


def test_sheets_failure_does_not_mark_synced_and_raw_is_used(factory):
    import_rows(factory, 1, [row()])
    sheets = Sheets(SimpleNamespace(timezone="Europe/Moscow", google_sheet_name="Bot", google_spreadsheet_id="fake"))
    sheets.client = Mock()
    api = sheets.client.spreadsheets.return_value
    api.get.return_value.execute.return_value = {"sheets": [{"properties": {
        "sheetId": 0, "title": "Bot", "gridProperties": {"rowCount": 1000, "columnCount": 26}}}]}
    update = api.values.return_value.update
    update.return_value.execute.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError):
        sheets.sync(factory)
    with factory() as session:
        revision = session.get(Revision, 1)
        assert revision.value != revision.synced
    update.return_value.execute.side_effect = None
    sheets.sync(factory)
    assert update.call_args.kwargs["valueInputOption"] == "RAW"
    with factory() as session:
        revision = session.get(Revision, 1)
        assert revision.value == revision.synced


def test_sheet_refreshes_at_start_without_database_write(factory, monkeypatch):
    import_rows(factory, 1, [row()])
    sheets = Sheets(SimpleNamespace(timezone="Europe/Moscow", google_sheet_name="Bot", google_spreadsheet_id="fake"))
    sheets.client = Mock()
    api = sheets.client.spreadsheets.return_value
    api.get.return_value.execute.return_value = {"sheets": [{"properties": {
        "sheetId": 0, "title": "Bot", "gridProperties": {"rowCount": 100, "columnCount": 26}}}]}
    assert sheets.sync(factory)
    assert not sheets.sync(factory)
    timestamp = sheets.next_start
    for module in ("eventbot.sheets", "eventbot.registration"):
        monkeypatch.setattr(module + ".now", lambda: timestamp)
    assert sheets.sync(factory)
    assert api.values.return_value.update.call_args.kwargs["body"]["values"][1][-1] == "Мероприятие завершено"
    assert not sheets.sync(factory)


@pytest.mark.parametrize("seconds", [1, 299, 300, 301])
def test_global_flood_wait(factory, monkeypatch, seconds):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage
    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    sleep = AsyncMock()
    monkeypatch.setattr("eventbot.delivery.asyncio.sleep", sleep)
    error = TelegramRetryAfter(method=SendMessage(chat_id=123, text="test"), message="wait", retry_after=seconds)
    asyncio.run(send_one(SimpleNamespace(send_message=AsyncMock(side_effect=error)), factory, "Europe/Moscow"))
    sleep.assert_awaited_once_with(seconds)
    with factory() as session:
        registration = session.scalar(select(Registration))
        assert registration.sends == 0 and registration.next_attempt_at is not None


def test_import_uses_first_sheet_when_another_is_active():
    book = Workbook()
    headers = ("ID", "Username", "Имя", "Группа")
    for sheet, handle in [(book.active, "first_student"), (book.create_sheet(), "other_student")]:
        sheet.append(headers)
        sheet.append(["1", handle, "Имя", "101"])
    book.active = 1
    output = BytesIO()
    book.save(output)
    assert [r.username for r in parse_xlsx(output.getvalue(), headers)] == ["first_student"]


def test_changes_during_sync_remain_pending(factory):
    sheets = Sheets(SimpleNamespace(timezone="Europe/Moscow", google_sheet_name="Bot", google_spreadsheet_id="fake"))
    sheets.client = Mock()
    api = sheets.client.spreadsheets.return_value
    api.get.return_value.execute.return_value = {"sheets": [{"properties": {
        "sheetId": 0, "title": "Bot", "gridProperties": {"rowCount": 1000, "columnCount": 26}}}]}

    def change_during_request(**kwargs):
        with factory.begin() as session:
            dirty(session)

    api.values.return_value.update.return_value.execute.side_effect = change_during_request
    sheets.sync(factory)
    with factory() as session:
        revision = session.get(Revision, 1)
        assert revision.value != revision.synced


def test_callback_ownership_question_and_answer(factory):
    from eventbot.main import router

    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    with factory() as session:
        registration_id = session.scalar(select(Registration.id))
    handlers = router(SimpleNamespace(admins={999}), factory, None, None)
    callback_handler = handlers.callback_query.handlers[0].callback
    callback = SimpleNamespace(
        data=f"r:{registration_id}:yes", from_user=SimpleNamespace(id=456),
        answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock()))
    asyncio.run(callback_handler(callback))
    with factory() as session:
        assert session.get(Registration, registration_id).response is None
    assert callback.answer.call_args.kwargs["show_alert"]
    callback.from_user.id = 123
    callback.data = f"r:{registration_id}:question"
    asyncio.run(callback_handler(callback))
    assert "@organizer" in callback.message.answer.call_args.args[0]
    with factory() as session:
        assert session.get(Registration, registration_id).response is None
    callback.data = f"r:{registration_id}:yes"
    asyncio.run(callback_handler(callback))
    with factory() as session:
        assert session.get(Registration, registration_id).response == "Приду"


def test_non_admin_cannot_create_event(factory):
    from eventbot.main import router

    handlers = router(SimpleNamespace(admins={999}), factory, None, None)
    # Handler registered for /event, after /start and /help.
    handler = handlers.message.handlers[2].callback
    message = SimpleNamespace(from_user=SimpleNamespace(id=123), answer=AsyncMock(),
                              text="/event Плохое мероприятие | 2027-01-01T18:00 | @organizer | 3 | 24 | 2")
    asyncio.run(handler(message))
    with factory() as session:
        assert len(list(session.scalars(select(Event)))) == 1


@pytest.mark.parametrize("suffix,expected,created", [
    (" | 30", 30, True), (" | 0", None, True), ("", None, True),
    (" | -1", None, False), (" | тридцать", None, False),
    (" | 2.5", None, False), (" | 2147483648", None, False)])
def test_create_event_capacity(factory, suffix, expected, created):
    from eventbot.main import router

    handlers = router(SimpleNamespace(admins={999}, timezone="Europe/Moscow"), factory, None, None)
    handler = handlers.message.handlers[2].callback
    date = (now() + timedelta(days=30)).isoformat()
    message = SimpleNamespace(from_user=SimpleNamespace(id=999), answer=AsyncMock(),
        text=f"/event Конференция | {date} | @organizer | 3 | 24 | 2{suffix}")
    asyncio.run(handler(message))
    with factory() as session:
        events = list(session.scalars(select(Event).where(Event.title == "Конференция")))
        assert len(events) == int(created)
        if created:
            assert events[0].capacity == expected
            assert not events[0].enabled
            assert "Лимит основных участников" in message.answer.call_args.args[0]


def test_vk_header_case_and_custom_name():
    content = workbook_bytes([(*COLUMNS, "Ссылка на вк"), ["1", "student", "Иванов", "101", " https://vk.com/student "]])
    assert parse_xlsx(content, COLUMNS)[0].vk_url == "https://vk.com/student"
    original = workbook_bytes([(*COLUMNS, "Сылка на вк"), ["1", "student", "Иванов", "101", "https://vk.com/original"]])
    assert parse_xlsx(original, COLUMNS)[0].vk_url == "https://vk.com/original"
    custom = workbook_bytes([(*COLUMNS, "Контакт VK"), ["1", "student", "Иванов", "101", "https://vk.com/id1"]])
    assert parse_xlsx(custom, COLUMNS, "Контакт VK")[0].vk_url == "https://vk.com/id1"


def test_vk_missing_blank_duplicate_and_formula():
    assert parse_xlsx(workbook_bytes([COLUMNS, ["1", "student", "Иванов", "101"]]), COLUMNS)[0].vk_url is None
    assert parse_xlsx(workbook_bytes([(*COLUMNS, "Ссылка на VK"), ["1", "student", "Иванов", "101", None]]), COLUMNS)[0].vk_url == ""
    with pytest.raises(ValueError, match="Повторяется"):
        parse_xlsx(workbook_bytes([(*COLUMNS, "Ссылка на VK", "ссылка на вк"), ["1", "student", "Иванов", "101", "a", "b"]]), COLUMNS)
    with pytest.raises(ValueError, match="формулы"):
        parse_xlsx(workbook_bytes([(*COLUMNS, "Ссылка на VK"), ["1", "student", "Иванов", "101", '=HYPERLINK("url")']]), COLUMNS)
    with pytest.raises(ValueError, match="2048"):
        parse_xlsx(workbook_bytes([(*COLUMNS, "Ссылка на VK"), ["1", "student", "Иванов", "101", "a" * 2049]]), COLUMNS)


def test_vk_reimport_preserves_response_binding_and_missing_column(factory):
    import_rows(factory, 1, [Row("1", "student", "Студент", "101", "https://vk.com/old")])
    connect(factory, 123, "student")
    with factory.begin() as session:
        registration = session.scalar(select(Registration))
        registration.response, registration.responded_at = "Приду", now()
        registration.sends = 2
        answer_time = registration.responded_at
    import_rows(factory, 1, [Row("1", "student", "Студент", "101", "https://vk.com/new")])
    import_rows(factory, 1, [row()])  # Legacy file without a VK column.
    with factory() as session:
        registration = session.scalar(select(Registration))
        assert registration.vk_url == "https://vk.com/new"
        assert (registration.response, registration.telegram_id, registration.sends) == ("Приду", 123, 2)
        assert registration.responded_at.replace(tzinfo=answer_time.tzinfo) == answer_time
    import_rows(factory, 1, [Row("1", "student", "Студент", "101", "")])
    with factory() as session:
        assert session.scalar(select(Registration)).vk_url == ""


def test_legacy_database_upgrade_preserves_rows_and_requests_sync(factory):
    from sqlalchemy import inspect, text

    import_rows(factory, 1, [row()])
    with factory.begin() as session:
        session.scalar(select(Registration)).response = "Приду"
        revision = session.get(Revision, 1)
        revision.synced = revision.value
    engine = factory.kw["bind"]
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE registrations DROP COLUMN vk_url"))
    url = str(engine.url)
    engine.dispose()
    upgraded = database(url)
    with upgraded() as session:
        registration = session.scalar(select(Registration))
        assert registration.response == "Приду"
        assert registration.vk_url is None
        revision = session.get(Revision, 1)
        assert revision.value == revision.synced + 1
        version = revision.value
    restarted = database(url)
    with restarted() as session:
        assert session.get(Revision, 1).value == version
        assert "vk_url" in {c["name"] for c in inspect(session.bind).get_columns("registrations")}


def test_vk_export_appends_column_without_shifting_existing_fields(factory):
    from eventbot.sheets import HEADERS

    import_rows(factory, 1, [Row("1", "student", "Студент", "101", "https://vk.com/student")])
    sheets = Sheets(SimpleNamespace(timezone="Europe/Moscow", google_sheet_name="Bot", google_spreadsheet_id="fake"))
    sheets.client = Mock()
    api = sheets.client.spreadsheets.return_value
    api.get.return_value.execute.return_value = {"sheets": [{"properties": {
        "sheetId": 0, "title": "Bot", "gridProperties": {"rowCount": 1000, "columnCount": 14}}}]}
    sheets.sync(factory)
    call = api.values.return_value.update.call_args.kwargs
    assert call["range"] == "'Bot'!A1:P2"
    assert call["valueInputOption"] == "RAW"
    values = call["body"]["values"]
    assert values[0][14] == "Ссылка на VK"
    assert values[1][14] == "https://vk.com/student"
    assert values[1][9] == "Нет ответа"
    assert all(len(r) == len(HEADERS) == 16 for r in values)
    assert api.batchUpdate.call_args.kwargs["body"]["requests"][0]["updateSheetProperties"]["properties"]["gridProperties"]["columnCount"] == 16
