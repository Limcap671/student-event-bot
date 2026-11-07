import asyncio
import logging
from contextlib import suppress
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from sqlalchemy import func, select

from .config import Settings
from .db import Event, Registration, database, dirty, now, utc
from .delivery import ANSWERS, worker
from .importer import MAX_BYTES, connect, import_rows, parse_xlsx, username
from .sheets import Sheets

HELP = """Команды организатора:
/event Название | 2026-12-20T18:00 | @организатор | 3 | 24 | 2
Создать выключенное мероприятие: дней до запроса, интервал напоминаний в часах, число повторов.
/events — мероприятия
Отправьте XLSX с подписью /import ID_мероприятия
/enable ID — включить рассылку
/disable ID — приостановить рассылку
/status ID — статистика
/sync — обновить Google Таблицу
Дата без часового пояса трактуется в настроенном TIMEZONE. Перед включением проверьте импорт.
"""


async def answer_long(message, text):
    for offset in range(0, len(text), 3500):
        await message.answer(text[offset:offset + 3500])


def router(settings, factory, sheets, sheet_lock):
    result = Router()
    result.message.filter(F.chat.type == ChatType.PRIVATE)
    result.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

    def admin(message):
        return message.from_user and message.from_user.id in settings.admins

    @result.message(CommandStart())
    async def start(message: Message):
        titles = connect(factory, message.from_user.id, message.from_user.username)
        text = "Подключение сохранено."
        if titles:
            text += "\nНайдены регистрации:\n" + "\n".join(titles)
        elif not message.from_user.username:
            text += "\nУстанови username в настройках Telegram, укажи его в форме и снова нажми /start."
        else:
            text += "\nПока нет подходящих регистраций. Проверь username в форме. После импорта организатором повторим поиск автоматически."
        if admin(message):
            text += "\n\n" + HELP
        await answer_long(message, text)

    @result.message(Command("help"))
    async def help_command(message: Message):
        await message.answer(HELP if admin(message) else "Нажми /start для поиска регистрации. Ответить можно кнопками в запросе участия.")

    @result.message(Command("event"))
    async def create_event(message: Message):
        if not admin(message):
            return
        try:
            parts = message.text.split(maxsplit=1)[1].split("|")
            title, date, handle, days, interval, repeats = [p.strip() for p in parts]
            start_at = datetime.fromisoformat(date)
            if start_at.tzinfo is None:
                start_at = start_at.replace(tzinfo=ZoneInfo(settings.timezone))
            handle = username(handle)
            days, interval, repeats = int(days), int(interval), int(repeats)
            if not title or len(title) > 250 or start_at <= now():
                raise ValueError("Проверьте название и будущую дату")
            if not (1 <= days <= 365 and 1 <= interval <= 720 and 0 <= repeats <= 10):
                raise ValueError("Дни: 1–365; интервал: 1–720 часов; повторы: 0–10")
            with factory.begin() as session:
                event = Event(title=title, starts_at=start_at, organizer=handle,
                              days_before=days, reminder_hours=interval, max_reminders=repeats)
                session.add(event)
                session.flush()
                event_id = event.id
                dirty(session)
            await message.answer(f"Создано мероприятие {event_id}. Рассылка выключена.\nОтправьте XLSX с подписью /import {event_id}")
        except (ValueError, IndexError):
            await message.answer("Неверные параметры.\n" + HELP)

    @result.message(Command("events"))
    async def events(message: Message):
        if not admin(message):
            return
        with factory() as session:
            rows = list(session.scalars(select(Event).order_by(Event.id.desc()).limit(30)))
        text = "\n".join(f"{e.id}: {e.title} — {utc(e.starts_at).astimezone(ZoneInfo(settings.timezone)):%d.%m.%Y %H:%M}, {'включено' if e.enabled else 'выключено'}" for e in rows)
        await answer_long(message, text or "Мероприятий пока нет")

    @result.message(Command("enable", "disable", "status"))
    async def event_action(message: Message):
        if not admin(message):
            return
        try:
            command, number = message.text.split()
            event_id = int(number)
            command = command.split("@")[0]
            with factory.begin() as session:
                event = session.get(Event, event_id)
                if event is None:
                    raise ValueError()
                if command == "/status":
                    total = session.scalar(select(func.count()).select_from(Registration).where(Registration.event_id == event_id))
                    linked = session.scalar(select(func.count()).select_from(Registration).where(Registration.event_id == event_id, Registration.telegram_id.is_not(None)))
                    counts = session.execute(select(Registration.response, func.count()).where(Registration.event_id == event_id).group_by(Registration.response)).all()
                    text = f"{event.title}\nРегистраций: {total}\nПодключены: {linked}\n" + "\n".join(f"{answer or 'Нет ответа'}: {count}" for answer, count in counts)
                else:
                    if command == "/enable" and utc(event.starts_at) <= now():
                        await message.answer("Мероприятие уже началось; рассылку включить нельзя.")
                        return
                    event.enabled = command == "/enable"
                    text = "Рассылка включена. Если срок запроса уже наступил, отправки начнутся сейчас." if event.enabled else "Рассылка приостановлена."
                    dirty(session)
            await message.answer(text)
        except (ValueError, IndexError):
            await message.answer("Укажите существующий ID: например /status 1")

    @result.message(F.document)
    async def document(message: Message):
        if not admin(message):
            return
        try:
            parts = (message.caption or "").split()
            if len(parts) != 2 or parts[0].split("@")[0] != "/import":
                raise ValueError("Отправьте файл с подписью /import ID_мероприятия")
            event_id = int(parts[1])
            doc = message.document
            if not (doc.file_name or "").lower().endswith(".xlsx"):
                raise ValueError("Нужен файл XLSX")
            if doc.file_size is None or doc.file_size > MAX_BYTES:
                raise ValueError("Максимальный размер файла — 5 МБ")
            stream = BytesIO()
            await message.bot.download(doc, destination=stream)
            columns = (settings.import_id_column, settings.import_username_column,
                       settings.import_name_column, settings.import_group_column)
            rows = await asyncio.to_thread(parse_xlsx, stream.getvalue(), columns, settings.import_vk_column)
            added, updated, linked = import_rows(factory, event_id, rows)
            await message.answer(f"Импорт завершён. Добавлено: {added}; существующих обновлено: {updated}; привязано: {linked}.\nОтветы и история отправок сохранены. Google Таблица обновится автоматически.")
        except ValueError as error:
            await message.answer(f"Импорт отменён: {error}")
        except Exception as error:
            logging.getLogger(__name__).error("Import failed (%s)", type(error).__name__)
            await message.answer("Ошибка импорта. Проверьте файл и доступность базы; повторная загрузка безопасна.")

    @result.message(Command("sync"))
    async def sync(message: Message):
        if not admin(message):
            return
        try:
            async with sheet_lock:
                await asyncio.to_thread(sheets.sync, factory, True)
            await message.answer("Google Таблица обновлена")
        except Exception as error:
            logging.getLogger(__name__).error("Manual sync failed (%s)", type(error).__name__)
            await message.answer("Не удалось обновить Google Таблицу. Данные сохранены в базе; повторим автоматически. Проверьте настройки доступа.")

    @result.callback_query(F.data.startswith("r:"))
    async def response(callback: CallbackQuery):
        try:
            _, number, code = callback.data.split(":")
            registration_id = int(number)
        except (ValueError, AttributeError):
            await callback.answer("Некорректная кнопка", show_alert=True)
            return
        with factory.begin() as session:
            row = session.get(Registration, registration_id)
            if row is None or row.telegram_id != callback.from_user.id:
                await callback.answer("Регистрация не найдена", show_alert=True)
                return
            event = session.get(Event, row.event_id)
            if code == "question":
                text = f"По вопросам мероприятия «{event.title}» напиши организатору: @{event.organizer}"
            elif code not in ANSWERS:
                await callback.answer("Некорректный ответ", show_alert=True)
                return
            elif utc(event.starts_at) <= now():
                await callback.answer("Приём ответов завершён", show_alert=True)
                return
            else:
                row.response, row.responded_at = ANSWERS[code], now()
                dirty(session)
                text = f"Ответ сохранён: {row.response}. Его можно изменить кнопками исходного сообщения."
        await callback.answer()
        await callback.message.answer(text)

    return result


async def run():
    settings = Settings()
    settings.check()
    factory = database(settings.database_url)
    sheets, lock = Sheets(settings), asyncio.Lock()
    dispatcher = Dispatcher()
    dispatcher.include_router(router(settings, factory, sheets, lock))
    async with Bot(settings.bot_token) as bot:
        # Exactly one bot process: DB mutations remain serialized on this event loop.
        task = asyncio.create_task(worker(bot, factory, sheets, settings, lock))
        try:
            await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def main():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
