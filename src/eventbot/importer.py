import re
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from sqlalchemy import select

from .db import Account, Event, Registration, dirty
from .registration import allocate, transaction

MAX_BYTES = 5 * 1024 * 1024


def username(value: str) -> str:
    result = value.strip().removeprefix("@").lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", result):
        raise ValueError("некорректный Telegram username")
    return result


@dataclass(frozen=True)
class Row:
    source_id: str
    username: str
    name: str
    group: str
    # None means the column was absent; an empty cell explicitly clears its value.
    vk_url: str | None = None


def parse_xlsx(content: bytes, columns: tuple[str, str, str, str], vk_column: str = "Ссылка на VK") -> list[Row]:
    if len(content) > MAX_BYTES:
        raise ValueError("Максимальный размер файла — 5 МБ")
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 30 * 1024 * 1024:
                raise ValueError("Слишком большой распакованный XLSX")
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=False)
    except (BadZipFile, KeyError, OSError) as error:
        raise ValueError("Не удалось прочитать XLSX") from error
    try:
        rows = workbook.worksheets[0].iter_rows()
        first = next(rows, None)
        if first is None:
            raise ValueError("Файл пуст")
        headers = [str(cell.value or "").strip() for cell in first]
        for column in columns:
            if headers.count(column) != 1:
                raise ValueError(f"Нужен ровно один столбец «{column}»")
        indices = [headers.index(column) for column in columns]
        def vk_header(value):
            # Yandex Forms may use Cyrillic «вк» rather than Latin «VK».
            value = value.strip().casefold()
            # Keep compatibility with the user's existing form heading.
            if value.startswith("сылка на "):
                value = "с" + value
            return re.sub(r"\bвк\b", "vk", value)

        vk_matches = [index for index, header in enumerate(headers) if vk_header(header) == vk_header(vk_column)]
        if len(vk_matches) > 1:
            raise ValueError(f"Повторяется столбец «{vk_column}»")
        vk_index = vk_matches[0] if vk_matches else None
        if vk_index in indices:
            raise ValueError("Столбец VK должен отличаться от основных полей")
        result, seen = [], set()
        for number, cells in enumerate(rows, 2):
            if number > 10001:
                raise ValueError("Не более 10 000 строк в одном файле")
            if all(cell.value is None for cell in cells):
                continue
            selected = [cells[index] if index < len(cells) else None for index in indices]
            vk_cell = cells[vk_index] if vk_index is not None and vk_index < len(cells) else None
            if any(cell is not None and cell.data_type == "f" for cell in [*selected, vk_cell]):
                raise ValueError(f"Строка {number}: формулы в полях регистрации запрещены")
            values = [str(cell.value).strip() if cell and cell.value is not None else "" for cell in selected]
            source, handle, name, group = values
            vk_url = (str(vk_cell.value).strip() if vk_cell is not None and vk_cell.value is not None else "") if vk_index is not None else None
            try:
                handle = username(handle)
                if not source or not name:
                    raise ValueError("не заполнен ID ответа или ФИО")
                if len(source) > 100 or len(name) > 250 or len(group) > 100:
                    raise ValueError("слишком длинное значение")
                if vk_url is not None and len(vk_url) > 2048:
                    raise ValueError("ссылка VK длиннее 2048 символов")
                if source in seen:
                    raise ValueError("повторяется ID ответа")
            except ValueError as error:
                raise ValueError(f"Строка {number}: {error}") from error
            seen.add(source)
            result.append(Row(source, handle, name, group, vk_url))
        if not result:
            raise ValueError("Нет регистраций")
        return result
    finally:
        workbook.close()


def link_accounts(session) -> int:
    accounts = {a.username: a.telegram_id for a in session.scalars(select(Account)) if a.username}
    registrations = list(session.scalars(select(Registration)))
    counts = Counter((r.event_id, r.username) for r in registrations)
    occupied = {(r.event_id, r.telegram_id) for r in registrations if r.telegram_id}
    linked = 0
    for row in registrations:
        account = accounts.get(row.username)
        if row.telegram_id is None and account and counts[row.event_id, row.username] == 1:
            if (row.event_id, account) not in occupied:
                row.telegram_id = account
                occupied.add((row.event_id, account))
                linked += 1
    if linked:
        dirty(session)
    return linked


def import_rows(factory, event_id: int, rows: list[Row]) -> tuple[int, int, int]:
    with transaction(factory) as session:
        event = session.get(Event, event_id)
        if event is None:
            raise ValueError("Мероприятие не найдено")
        added = updated = 0
        for data in rows:
            row = session.scalar(select(Registration).where(
                Registration.event_id == event_id, Registration.source_id == data.source_id))
            if row is None:
                duplicate = session.scalar(select(Registration).where(
                    Registration.event_id == event_id, Registration.username == data.username))
                if duplicate:
                    raise ValueError("Повторная регистрация одного username: используйте прежний ID ответа")
                from .db import now, utc
                if not event.registration_open or utc(event.starts_at) <= now():
                    raise ValueError("Регистрация на мероприятие закрыта")
                row = Registration(event_id=event_id, source_id=data.source_id,
                                   username=data.username, name=data.name, group=data.group)
                session.add(row)
                session.flush()
                allocate(session, row, event)
                added += 1
            else:
                if row.telegram_id and row.username != data.username:
                    raise ValueError("Username уже привязанной регистрации изменён. Импорт отменён; проверьте файл.")
                duplicate = session.scalar(select(Registration).where(
                    Registration.event_id == event_id, Registration.username == data.username,
                    Registration.id != row.id))
                if duplicate and row.username != data.username:
                    raise ValueError("Username уже используется другим участником мероприятия")
                updated += 1
            row.username, row.name, row.group = data.username, data.name, data.group
            if data.vk_url is not None:
                row.vk_url = data.vk_url
        session.flush()
        linked = link_accounts(session)
        dirty(session)
        return added, updated, linked


def connect(factory, telegram_id: int, handle: str | None) -> list[str]:
    normalized = username(handle) if handle else None
    with transaction(factory) as session:
        if normalized:
            previous = session.scalar(select(Account).where(Account.username == normalized))
            if previous and previous.telegram_id != telegram_id:
                previous.username = None
                session.flush()
        account = session.get(Account, telegram_id)
        if account is None:
            account = Account(telegram_id=telegram_id)
            session.add(account)
        account.username = normalized
        # Unblocking never changes an existing identity binding.
        for row in session.scalars(select(Registration).where(Registration.telegram_id == telegram_id)):
            row.blocked = False
            row.delivery_error = None
        session.flush()
        link_accounts(session)
        dirty(session)
        return list(session.scalars(select(Event.title).join(Registration).where(
            Registration.telegram_id == telegram_id)))
