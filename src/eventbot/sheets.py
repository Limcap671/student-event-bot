from zoneinfo import ZoneInfo
from secrets import randbelow

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from sqlalchemy import select

from .db import Event, Registration, Revision, now, utc
from .registration import status
from .rooms import HEADERS as ROOM_HEADERS

HEADERS = ["ID мероприятия", "Мероприятие", "Начало", "ID ответа формы", "ФИО", "Группа",
           "Username", "Telegram ID", "Привязка", "Ответ", "Дата ответа", "Последняя отправка",
           "Напоминаний отправлено", "Ошибка отправки", "Ссылка на VK", "Статус регистрации"]


class Sheets:
    def __init__(self, settings):
        self.settings = settings
        self.client = None
        self.initialized = False
        self.next_start = None

    def spreadsheets(self):
        if self.client is None:
            credentials = Credentials.from_service_account_file(
                self.settings.google_credentials_file,
                scopes=["https://www.googleapis.com/auth/spreadsheets"])
            self.client = build("sheets", "v4", credentials=credentials, cache_discovery=False)
        return self.client.spreadsheets()

    def room_rows(self):
        title = "Распределение"
        if self.settings.google_sheet_name.casefold() == title.casefold():
            raise ValueError("Выберите отдельное имя для автоматически формируемого листа.")
        api = self.spreadsheets()
        book = self.settings.google_spreadsheet_id
        sheets = api.get(spreadsheetId=book, fields="sheets(properties(title))").execute(num_retries=2)
        if not any(s["properties"]["title"] == title for s in sheets["sheets"]):
            ident = randbelow(2**30)
            api.batchUpdate(spreadsheetId=book, body={"requests": [
                {"addSheet": {"properties": {"sheetId": ident, "title": title}}},
                {"updateCells": {"start": {"sheetId": ident, "rowIndex": 0, "columnIndex": 0},
                    "rows": [{"values": [{"userEnteredValue": {"stringValue": h}} for h in ROOM_HEADERS]}],
                    "fields": "userEnteredValue"}},
                {"repeatCell": {"range": {"sheetId": ident, "startRowIndex": 1, "endColumnIndex": 4},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "TEXT"}}},
                    "fields": "userEnteredFormat.numberFormat"}}
            ]}).execute()
        return api.values().get(spreadsheetId=book, range="'Распределение'!A:D",
                                valueRenderOption="FORMATTED_VALUE").execute(num_retries=2).get("values", [])

    def sync(self, factory, force=False) -> bool:
        if self.settings.google_sheet_name.casefold() == "распределение":
            raise ValueError("Лист «Распределение» зарезервирован для ручных изменений.")
        with factory() as session:
            revision = session.get(Revision, 1)
            version = revision.value
            timestamp = now()
            if (self.initialized and version == revision.synced and not force
                    and (self.next_start is None or timestamp < self.next_start)):
                return False
            zone = ZoneInfo(self.settings.timezone)

            def date(value):
                return utc(value).astimezone(zone).isoformat() if value else ""

            values = [HEADERS]
            next_start = None
            for row, event in session.execute(select(Registration, Event).join(Event).order_by(Registration.id)):
                start = utc(event.starts_at)
                if start > timestamp and (next_start is None or start < next_start):
                    next_start = start
                values.append([event.id, event.title, date(event.starts_at), row.source_id,
                               row.name, row.group, "@" + row.username,
                               str(row.telegram_id) if row.telegram_id else "",
                               "Подключён" if row.telegram_id else "Не подключён", row.response or "Нет ответа",
                               date(row.responded_at), date(row.last_sent_at), max(0, row.sends - 1),
                               row.delivery_error or "", row.vk_url or "", status(session, row, event)])
        self.spreadsheets()
        metadata = self.client.spreadsheets().get(
            spreadsheetId=self.settings.google_spreadsheet_id,
            fields="sheets(properties(sheetId,title,gridProperties))",
        ).execute(num_retries=2)
        properties = next((item["properties"] for item in metadata["sheets"]
                           if item["properties"]["title"] == self.settings.google_sheet_name), None)
        if properties is None:
            raise ValueError("Создайте выделенный лист Google Таблицы с именем GOOGLE_SHEET_NAME")
        grid = properties["gridProperties"]
        if grid["rowCount"] < len(values) or grid["columnCount"] < len(HEADERS):
            self.client.spreadsheets().batchUpdate(
                spreadsheetId=self.settings.google_spreadsheet_id,
                body={"requests": [{"updateSheetProperties": {
                    "properties": {"sheetId": properties["sheetId"], "gridProperties": {
                        "rowCount": max(len(values), grid["rowCount"]),
                        "columnCount": max(len(HEADERS), grid["columnCount"])}},
                    "fields": "gridProperties.rowCount,gridProperties.columnCount"}}]},
            ).execute(num_retries=2)
        # Dedicated, pre-created sheet owned by this bot. RAW prevents formula injection.
        tab = self.settings.google_sheet_name.replace("'", "''")
        self.client.spreadsheets().values().update(
            spreadsheetId=self.settings.google_spreadsheet_id,
            range=f"'{tab}'!A1:P{len(values)}", valueInputOption="RAW",
            body={"values": values},
        ).execute(num_retries=2)
        with factory.begin() as session:
            session.get(Revision, 1).synced = version
        self.initialized = True
        self.next_start = next_start
        return True
