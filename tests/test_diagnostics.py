import asyncio
import logging
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetUpdates
from sqlalchemy.exc import OperationalError, ProgrammingError

from eventbot import delivery, diagnostics, main
from eventbot.db import Registration, database
from eventbot.importer import connect, import_rows
from test_workflows import factory, row


class DriverFailure(Exception):
    def __init__(self, sqlstate):
        super().__init__("private-student private-password private-token")
        self.sqlstate = sqlstate


def unavailable():
    return OperationalError("INSERT private-sql", {"name": "private-name"}, DriverFailure("08006"))


def test_backoff_recovery_and_restart_of_counter(monkeypatch, caplog):
    incident = diagnostics.Incident(logging.getLogger("eventbot.test"), "Database connection (test)")
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    operation = AsyncMock(side_effect=[*[unavailable() for _ in range(7)], 1, unavailable(), 2])
    for expected in (1, 2):
        assert asyncio.run(diagnostics.retry_database(operation, incident)) == expected
    assert [c.args[0] for c in sleep.await_args_list] == [2, 5, 10, 20, 30, 30, 30, 2]
    assert "restored consecutive=7 first=" in caplog.text and incident.count == 0
    assert "db_reason=08006" in caplog.text and "diagnostics.py:" in caplog.text
    assert "private-" not in caplog.text
    assert caplog.text.count("failed consecutive=") == 4


@pytest.mark.parametrize("exc", [ProgrammingError("private-sql", {}, DriverFailure("42P01")),
                                 OperationalError("private", {}, DriverFailure("28P01")),
                                 OperationalError("private", {}, RuntimeError("unclassified")),
                                 TypeError("bug")])
def test_non_transient_errors_escape_without_retry(exc):
    op = AsyncMock(side_effect=exc)
    with pytest.raises(type(exc)):
        asyncio.run(diagnostics.retry_database(op, diagnostics.Incident(logging.getLogger(), "DB")))
    op.assert_awaited_once()


def test_driver_without_sqlstate():
    assert diagnostics.transient_db(OperationalError(None, None, Exception("host private: connection refused")))


def test_sheets_outage_and_verified_recovery(monkeypatch, caplog):
    sheets = Mock()
    sheets.sync.side_effect = [OSError("private-google-key"), False, True]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, None, asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(delivery.sync_loop(None, sheets, asyncio.Lock()))
    assert caplog.text.count("Google Sheets sync restored") == 1
    assert "Database connection" not in caplog.text and "private-google-key" not in caplog.text


def test_db_outage_in_sheets_does_not_report_google_failure(monkeypatch, caplog):
    sheets = Mock()
    sheets.sync.side_effect = [unavailable(), False]
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(delivery.sync_loop(None, sheets, asyncio.Lock()))
    assert [c.args[0] for c in sleep.await_args_list] == [2, 30]
    assert "Database connection (Sheets sync) restored" in caplog.text
    assert "Google Sheets sync unavailable" not in caplog.text


def test_pending_reminder_after_telegram_timeout_and_restart(factory, monkeypatch, caplog):
    from sqlalchemy import select
    from eventbot.db import utc
    import_rows(factory, 1, [row()])
    connect(factory, 123, "student")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
        TelegramNetworkError(method=GetUpdates(), message="private-message"), None]))
    caplog.set_level(logging.INFO)
    asyncio.run(delivery.send_one(bot, factory, "Europe/Moscow"))
    restarted = database(str(factory.kw["bind"].url))
    asyncio.run(delivery.send_one(bot, restarted, "Europe/Moscow"))
    assert bot.send_message.await_count == 1
    with restarted() as s:
        registration = s.scalar(select(Registration))
        assert registration.sends == 0
        next_attempt = utc(registration.next_attempt_at)
    monkeypatch.setattr(delivery, "now", lambda: next_attempt)
    asyncio.run(delivery.send_one(bot, restarted, "Europe/Moscow"))
    with restarted() as s:
        assert s.scalar(select(Registration)).sends == 1
    assert "retry_seconds=300" in caplog.text and "Telegram reminder sent" in caplog.text
    assert "private-message" not in caplog.text


def test_safe_formatter_hides_even_cached_exception_and_library_payload():
    try:
        raise unavailable()
    except OperationalError as exc:
        record = logging.LogRecord("aiogram.event", logging.ERROR, __file__, 1, "private-raw %s",
                                   ("private-name",), (type(exc), exc, exc.__traceback__))
        record.exc_text = "private-cached"
        text = diagnostics.SafeFormatter().format(record)
    assert "private-" not in text and "traceback=" in text and "08006" in text


def test_polling_filter_suppresses_repeated_timeouts(caplog):
    filt = diagnostics.PollingFilter()
    exc = TelegramNetworkError(method=GetUpdates(), message="private-timeout")
    for _ in range(10):
        assert not filt.filter(logging.LogRecord("aiogram.dispatcher", 40, __file__, 1,
                               "Failed to fetch updates - %s: %s", ("TelegramNetworkError", exc), None))
    assert not filt.filter(logging.LogRecord("aiogram.dispatcher", 20, __file__, 1,
                           "Connection established (tryings = %d)", (10,), None))
    assert "restored consecutive=10" in caplog.text and "private-timeout" not in caplog.text


def test_sigterm_stops_worker_and_closes_session(monkeypatch):
    """Invoke the same aiogram callback installed for SIGTERM on Linux."""
    stopped = []
    dispatcher = Dispatcher()
    settings = SimpleNamespace(check=lambda: None, log_level="INFO", database_url="sqlite://",
                               bot_token="123456:synthetic")
    monkeypatch.setattr(main, "Settings", lambda: settings)
    monkeypatch.setattr(main, "configure", lambda level: None)
    monkeypatch.setattr(main, "Dispatcher", lambda: dispatcher)
    async def polling(bot, **kwargs):
        await asyncio.sleep(0)
        dispatcher._signal_stop_polling(signal.SIGTERM)
        await asyncio.Event().wait()
    async def worker(*args):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append("worker")
    async def close(session):
        stopped.append("session")
    from aiogram.client.session.aiohttp import AiohttpSession
    monkeypatch.setattr(AiohttpSession, "close", close)
    monkeypatch.setattr(dispatcher, "_polling", polling)
    monkeypatch.setattr(main, "worker", worker)
    asyncio.run(asyncio.wait_for(main.run(), 5))
    assert stopped == ["worker", "session"]
