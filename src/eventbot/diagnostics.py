"""Operational diagnostics. Only allow-listed metadata may leave the process."""
import asyncio
import logging
import re
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError

DELAYS = (2, 5, 10, 20, 30)
CONNECTION_HINTS = {
    "connection refused": "connection_refused", "connection timed out": "connect_timeout",
    "timeout expired": "connect_timeout", "connection timeout": "connect_timeout",
    "could not translate host name": "dns_failure", "name or service not known": "dns_failure",
    "temporary failure in name resolution": "dns_failure", "failed to resolve host": "dns_failure",
    "server closed the connection": "connection_closed", "connection is closed": "connection_closed",
    "connection reset": "connection_reset", "network is unreachable": "network_unreachable",
    "no route to host": "network_unreachable",
}


def database_reason(exc):
    orig = getattr(exc, "orig", exc)
    state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state):
        return state
    message = str(orig).lower()
    return next((value for key, value in CONNECTION_HINTS.items() if key in message), "unknown")


def transient_db(exc):
    if not isinstance(exc, DBAPIError):
        return False
    reason = database_reason(exc)
    if re.fullmatch(r"[0-9A-Z]{5}", reason):
        return reason.startswith("08") or reason in {"57P01", "57P02", "57P03", "53300"}
    return exc.connection_invalidated or (isinstance(exc, OperationalError) and reason in CONNECTION_HINTS.values())


def diagnostic(exc):
    parts = []
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        frames = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}/{frame.name}"
                            for frame in traceback.extract_tb(exc.__traceback__))
        reason = f" db_reason={database_reason(exc)}" if isinstance(exc, DBAPIError) else ""
        status = getattr(getattr(exc, "resp", None), "status", None)
        if type(status) is int:
            reason += f" http_status={status}"
        parts.append(f"{type(exc).__name__}{reason} traceback=[{frames}]")
        if isinstance(exc, BaseExceptionGroup):
            parts.extend(diagnostic(item) for item in exc.exceptions)
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return " caused_by=".join(parts)


class Incident:
    def __init__(self, logger, label):
        self.log, self.label = logger, label
        self.count = 0

    def failed(self, exc, *, delay=None):
        self.count += 1
        if self.count == 1:
            self.first = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.log.warning("%s unavailable first=%s", self.label, self.first)
        if self.count <= 2 or self.count & (self.count - 1) == 0:
            self.log.error("%s failed consecutive=%d first=%s retry_seconds=%s %s",
                           self.label, self.count, self.first, delay, diagnostic(exc))

    def restored(self):
        if self.count:
            self.log.warning("%s restored consecutive=%d first=%s", self.label, self.count, self.first)
            self.count = 0


async def retry_database(operation, incident):
    while True:
        try:
            result = await operation()
        except SQLAlchemyError as exc:
            if not transient_db(exc):
                incident.log.error("%s fatal %s", incident.label, diagnostic(exc))
                raise
            delay = DELAYS[min(incident.count, len(DELAYS)-1)]
            incident.failed(exc, delay=delay)
            await asyncio.sleep(delay)
        else:
            incident.restored()
            return result


class SafeFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record):
        # Third-party templates/arguments may contain URLs, update bodies or SQL.
        if not record.name.startswith("eventbot."):
            record = logging.makeLogRecord(record.__dict__.copy())
            msg = record.msg if isinstance(record.msg, str) else ""
            if msg.startswith("Failed to fetch updates"):
                kind = next((v for v in record.args if isinstance(v, str) and v in
                             {"TelegramNetworkError", "TelegramRetryAfter", "TelegramConflictError"}), "")
                record.msg = "Telegram polling failed " + kind
            elif msg.startswith("Connection established"):
                record.msg = "Telegram polling restored"
            elif msg.startswith("Received %s signal"):
                record.msg = "Polling shutdown requested"
            else:
                record.msg = "Library diagnostic"
            record.args = ()
        if record.exc_info or record.exc_text or record.stack_info:
            record = logging.makeLogRecord(record.__dict__.copy())
            if record.exc_info and record.exc_info[1]:
                record.msg = record.getMessage() + " " + diagnostic(record.exc_info[1])
                record.args = ()
            record.exc_info = record.exc_text = record.stack_info = None
        return super().format(record)


class PollingFilter(logging.Filter):
    """Keep aiogram's transport retries, report their state without raw update data."""
    def __init__(self):
        super().__init__()
        self.incident = Incident(logging.getLogger("eventbot.polling"), "Telegram polling")

    def filter(self, record):
        if record.name == "aiogram.dispatcher" and isinstance(record.msg, str):
            if record.msg.startswith("Failed to fetch updates") and isinstance(record.args, tuple):
                if record.args and isinstance(record.args[-1], Exception):
                    self.incident.failed(record.args[-1], delay="aiogram")
                    return False
            if record.msg.startswith("Sleep for %f seconds"):
                return False
            if record.msg.startswith("Connection established"):
                self.incident.restored()
                return False
        return True


def configure(level):
    handler = logging.StreamHandler()
    handler.addFilter(PollingFilter())
    handler.setFormatter(SafeFormatter("%(asctime)sZ %(levelname)s %(name)s %(message)s"))
    logging.basicConfig(level=logging.getLevelNamesMapping().get(level.upper(), logging.INFO),
                        handlers=[handler], force=True)
    for name in ("aiogram.event", "sqlalchemy", "googleapiclient", "google_auth_httplib2", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
