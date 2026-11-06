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
def factory(tmp_path):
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


def test_duplicate_username_not_linked(factory):
    connect(factory, 123, "student")
    import_rows(factory, 1, [row("1"), row("2")])
    with factory() as session:
        assert all(r.telegram_id is None for r in session.scalars(select(Registration)))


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
        answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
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
