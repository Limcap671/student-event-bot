import asyncio
import logging
from contextlib import suppress
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup
from sqlalchemy import func, select

from .config import Settings
from .db import Event, Registration, database, dirty, now, utc
from .delivery import ANSWERS, worker
from .importer import MAX_BYTES, connect, import_rows, parse_xlsx, username
from .sheets import Sheets
from .registration import transaction, status, act, expire, cancel, available, record
from .reserve_delivery import buttons
from . import rooms
from . import feedback
from .db import RoomPlan

HELP = """Команды организатора:
/event Название | 2026-12-20T18:00 | @организатор | 3 | 24 | 2 | 30
Создать мероприятие с выключенной рассылкой.
Числа по порядку: дней до первого запроса, часов между напоминаниями, число повторов, лимит основных участников.
В примере лимит — 30 человек; остальные смогут вступить в резерв. 0 — без лимита.
Старый формат без последнего числа тоже работает: лимит не устанавливается.
/events — мероприятия
Отправьте XLSX с подписью /import ID_мероприятия
/enable ID — включить рассылку
/disable ID — приостановить рассылку
/status ID — статистика
/sync — обновить Google Таблицу
/rooms ID [А Б В Г] — аудитории и статистика
/rooms_sync ID — проверить лист «Распределение»
/rooms_publish ID КОД — опубликовать проверенный черновик
/feedback_preview 3 — проверить текст и получателей обратной связи для «Эскиза»
/feedback_status 3 — статистика доставки обратной связи
/capacity ID ЛИМИТ — установить вместимость (0 — без лимита)
/reminders ID ДНИ ЧАСЫ ПОВТОРЫ — изменить сроки и число напоминаний
/reminders ID — посмотреть текущие настройки (например: /reminders 1 3 24 2)
/open ID, /close ID — открыть / закрыть регистрацию
/my — мои мероприятия
/contact — контакты ответственных за твои мероприятия
Дата без часового пояса трактуется в настроенном TIMEZONE. Перед включением проверьте импорт.
"""

MY_EVENTS = "Мои мероприятия"
MENU = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=MY_EVENTS)]],
                           resize_keyboard=True, is_persistent=True)

STUDENT_HELP = """Что умеет бот:
/my — покажет твои мероприятия и актуальный статус участия.
/contact — покажет username ответственных за регистрацию на твои мероприятия.

В «Моих мероприятиях» можно:
• подтвердить участие или отменить регистрацию;
• встать в резерв, если основные места заняты, и посмотреть свою позицию;
• зарегистрироваться снова после отмены, пока регистрация открыта.

Если ты в резерве и место освободится, бот пришлёт предложение. На ответ будет 6 часов.
Напоминания и предложения приходят с 09:00 до 22:00 по Москве.
Если появятся вопросы, отправь /contact или нажми «Есть вопрос» в сообщении с запросом участия — бот покажет контакт организатора.

/start — повторно проверить регистрации после заполнения формы.
/help — показать эту подсказку."""

RESERVE_HELP = """Ты в резерве! Вот как он работает:
• Когда освобождается место, бот отправляет приглашения по очереди — сначала тому, кто раньше вступил в резерв.
• На ответ будет 6 часов с момента отправки приглашения. Точное время окончания будет указано в сообщении.
• Нажми «Приду», чтобы перейти в основной список. Пока ты отвечаешь, место закреплено за тобой.
• Если откажешься или не ответишь вовремя, место предложат следующему участнику. Твоя попытка участия завершится; при открытой регистрации можно будет зарегистрироваться снова.
• Приглашения отправляются с 09:00 до 16:00 по Москве, чтобы все 6 часов на ответ прошли до 22:00. Вечером и ночью приглашение откладывается до утра.

Актуальную позицию всегда можно посмотреть через /my. Там же можно выйти из резерва. При повторном вступлении ты попадёшь в конец очереди."""


async def answer_long(message, text, markup=None):
    for offset in range(0, len(text), 3500):
        await message.answer(text[offset:offset + 3500], reply_markup=markup)


def organizer_contact(event):
    return f"По вопросам мероприятия «{event.title}» напиши организатору: @{event.organizer}"


async def edit_card(message, text, markup=None):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise


def router(settings, factory, sheets, sheet_lock):
    result = Router()
    result.message.filter(F.chat.type == ChatType.PRIVATE)
    result.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

    def admin(message):
        return message.from_user and message.from_user.id in settings.admins

    @result.message(Command("feedback_preview", "feedback_confirm", "feedback_status"))
    async def feedback_admin(message: Message):
        if not admin(message):
            return
        command, *args = message.text.split()
        command = command.split("@", 1)[0].removeprefix("/")
        expected = 2 if command == "feedback_confirm" else 1
        if len(args) != expected or args[0] != str(feedback.EVENT_ID):
            await message.answer(
                "Команды для «Эскиза» — /feedback_preview 3, /feedback_status 3. "
                "Команда подтверждения появится после предпросмотра."
            )
            return
        try:
            if command == "feedback_preview":
                count, unlinked, code = feedback.preview(factory, message.from_user.id)
                await message.answer(feedback.MESSAGE, **feedback.MESSAGE_OPTIONS)
                reply = (f"«Эскиз», 4 декабря 2026. Уникальных получателей: {count}. "
                         f"Регистраций без Telegram ID: {unlinked}.\n"
                         f"Для подтверждения массовой отправки в течение 15 минут:\n"
                         f"/feedback_confirm 3 {code}")
            elif command == "feedback_confirm":
                count = feedback.confirm(factory, message.from_user.id, args[1])
                reply = f"Рассылка подтверждена. В очереди: {count}. Статистика — /feedback_status 3."
            else:
                reply = feedback.report(factory)
        except ValueError as exc:
            reply = str(exc)
        await message.answer(reply)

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
        text += "\n\n" + STUDENT_HELP
        await answer_long(message, text, MENU)

    @result.message(Command("help"))
    async def help_command(message: Message):
        await message.answer(HELP if admin(message) else STUDENT_HELP, reply_markup=MENU)

    @result.message(Command("event"))
    async def create_event(message: Message):
        if not admin(message):
            return
        try:
            parts = message.text.split(maxsplit=1)[1].split("|")
            if len(parts) not in {6, 7}:
                raise ValueError("Нужно 6 или 7 полей")
            title, date, handle, days, interval, repeats = [p.strip() for p in parts[:6]]
            capacity = int(parts[6].strip()) if len(parts) == 7 else 0
            if not 0 <= capacity <= 2147483647:
                raise ValueError("Лимит должен быть целым неотрицательным числом")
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
                              days_before=days, reminder_hours=interval, max_reminders=repeats,
                              capacity=capacity or None)
                session.add(event)
                session.flush()
                event_id = event.id
                dirty(session)
            capacity_text = f"{capacity} человек. При заполнении мест участникам будет предложен резерв" if capacity else "без ограничений"
            await message.answer(f"Создано мероприятие {event_id}. Рассылка выключена.\nЛимит основных участников: {capacity_text}.\nИзменить лимит: /capacity {event_id} ЧИСЛО\nОтправьте XLSX с подписью /import {event_id}")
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
                    states = session.execute(select(Registration.status, func.count()).where(
                        Registration.event_id == event_id).group_by(Registration.status)).all()
                    text += f"\nЛимит: {event.capacity or 'без ограничений'}; регистрация: {'открыта' if event.registration_open else 'закрыта'}\n"
                    names = {"main": "Основной список", "pending": "Приглашение в резерв", "waiting": "Резерв",
                             "reserved": "Подготовка предложения", "offered": "Предложено место",
                             "cancelled": "Отменены", "expired": "Предложения истекли"}
                    text += "\n".join(f"{names.get(state, state)}: {count}" for state, count in states)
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
            columns = ("ID", settings.import_username_column,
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
            parts = callback.data.split(":")
            if len(parts) not in {3, 5}:
                raise ValueError()
            _, number, code = parts[:3]
            generation, token = (int(parts[3]), int(parts[4])) if len(parts) == 5 else (1, 0)
            registration_id = int(number)
        except (ValueError, AttributeError):
            await callback.answer("Некорректная кнопка", show_alert=True)
            return
        markup = None
        with transaction(factory) as session:
            row = session.get(Registration, registration_id)
            if row is None or row.telegram_id != callback.from_user.id:
                await callback.answer("Регистрация не найдена", show_alert=True)
                return
            event = session.get(Event, row.event_id)
            if code == "question":
                text = organizer_contact(event)
            elif code not in ANSWERS:
                await callback.answer("Некорректный ответ", show_alert=True)
                return
            elif utc(event.starts_at) <= now():
                await callback.answer("Приём ответов завершён", show_alert=True)
                return
            else:
                if row.generation != generation or row.offer_token != token or row.status != "main":
                    await callback.answer("Открой «Мои мероприятия» для актуальных действий", show_alert=True)
                    return
                if code == "no":
                    markup = buttons(row, [("Да, отменить", "cancel"), ("Оставить регистрацию", "view")])
                    text = "Отменить регистрацию?"
                else:
                    row.response, row.responded_at = ANSWERS[code], now()
                    record(session, row, "response:" + code)
                    dirty(session)
                    text = (f"✅ Участие в мероприятии «{event.title}» подтверждено."
                            if code == "yes" else
                            f"«{event.title}»\nОтвет сохранён: {row.response}.\nУправление участием: /my")
        await callback.answer()
        if code == "question":
            await callback.message.answer(text)
        else:
            await edit_card(callback.message, text, markup)

    async def show_my(message, user_id, reserve_joined=None, edit_registration=None):
        with transaction(factory) as session:
            rows = list(session.scalars(select(Registration).where(
                Registration.telegram_id == user_id).order_by(Registration.id)))
            cards = []
            for row in rows:
                if edit_registration is not None and row.id != edit_registration:
                    continue
                event = session.get(Event, row.event_id)
                expire(session, event, now())
                choices = []
                if utc(event.starts_at) > now():
                    if row.status in {"cancelled", "expired"}:
                        if event.registration_open:
                            choices.append(("Зарегистрироваться снова", "again"))
                    else:
                        if row.status == "pending":
                            count = session.scalar(select(func.count()).select_from(Registration).where(
                                Registration.event_id == event.id, Registration.status == "waiting"))
                            choices.extend([("Встать в резерв", "join"), ("Не хочу в резерв", "ask")])
                        elif row.status == "offered":
                            choices.extend([("Приду", "accept"), ("Отказаться", "decline")])
                        elif row.status == "main" and row.response not in {"Приду", "Опоздаю"}:
                            choices.append(("Подтвердить участие", "confirm"))
                        choices.append(("Отменить участие", "ask"))
                label = f"«{event.title}»\n{status(session, row, event)}"
                if row.id == reserve_joined and row.status == "waiting":
                    label += "\n\n" + RESERVE_HELP
                if row.status == "pending" and utc(event.starts_at) > now():
                    label += f"\nВ резерве сейчас: {count}"
                markup = buttons(row, choices) if choices else None
                room = rooms.visible(session, row)
                if room:
                    label += f"\n📍 Ваша аудитория: {room}"
                    lines = markup.inline_keyboard if markup else []
                    markup = InlineKeyboardMarkup(inline_keyboard=[*lines, [rooms.help_button(row)]])
                cards.append((label, markup))
        if not cards:
            await message.answer("Пока нет мероприятий. После заполнения формы нажми /start.")
        for label, markup in cards:
            if edit_registration is not None:
                await edit_card(message, label, markup)
            else:
                await message.answer(label, reply_markup=markup)

    @result.message(Command("my"))
    @result.message(F.text == MY_EVENTS)
    async def my_events(message: Message):
        await show_my(message, message.from_user.id)

    @result.message(Command("capacity", "open", "close"))
    async def settings_event(message: Message):
        if not admin(message):
            return
        try:
            parts = message.text.split()
            command = parts[0].split("@")[0]
            with transaction(factory) as session:
                event = session.get(Event, int(parts[1]))
                if event is None:
                    raise ValueError("Мероприятие не найдено")
                if command == "/capacity":
                    limit = int(parts[2])
                    used = session.scalar(select(func.count()).select_from(Registration).where(
                        Registration.event_id == event.id, Registration.status.in_(["main", "reserved", "offered"])))
                    if limit < 0 or (limit and limit < used):
                        raise ValueError(f"Лимит не может быть меньше занятых мест: {used}")
                    event.capacity = limit or None
                else:
                    event.registration_open = command == "/open"
                dirty(session)
            await message.answer("Настройки мероприятия обновлены")
        except (ValueError, IndexError) as exc:
            await message.answer(str(exc) or "Пример: /capacity 1 30; /open 1; /close 1")

    @result.callback_query(F.data.startswith("seat:"))
    async def seat_action(callback: CallbackQuery):
        try:
            _, number, generation, token, action = callback.data.split(":")
            number, generation, token = int(number), int(generation), int(token)
            confirmation = None
            confirmed_text = None
            if action in {"ask", "view", "confirm", "decline"}:
                with transaction(factory) as session:
                    row = session.get(Registration, number)
                    if row is None or row.telegram_id != callback.from_user.id:
                        raise ValueError("Регистрация не найдена")
                    if row.generation != generation or row.offer_token != token:
                        raise ValueError("Кнопка устарела")
                    event = session.get(Event, row.event_id)
                    if action == "confirm":
                        if row.status != "main" or utc(event.starts_at) <= now():
                            raise ValueError("Подтверждение недоступно")
                        row.response, row.responded_at = "Приду", now()
                        record(session, row, "confirmed")
                        confirmed_text = f"✅ Участие в мероприятии «{event.title}» подтверждено."
                    elif action in {"ask", "decline"}:
                        confirmation = buttons(row, [("Да, отменить", "cancel"), ("Оставить регистрацию", "view")])
            else:
                act(factory, number, callback.from_user.id, generation, token, action)
            await callback.answer()
            if confirmed_text is not None:
                await edit_card(callback.message, confirmed_text)
            elif confirmation:
                await edit_card(callback.message, "Отменить регистрацию?", confirmation)
            else:
                await show_my(callback.message, callback.from_user.id,
                              reserve_joined=number if action == "join" else None,
                              edit_registration=number)
        except (ValueError, AttributeError) as exc:
            await callback.answer(str(exc), show_alert=True)

    @result.message(Command("contact"))
    async def contact(message: Message):
        with factory() as session:
            events = list(session.scalars(select(Event).join(Registration).where(
                Registration.telegram_id == message.from_user.id).distinct().order_by(Event.id)))
            text = "\n\n".join(organizer_contact(event) for event in events)
        await answer_long(message, text or
            "Пока нет найденных регистраций. После заполнения формы нажми /start. "
            "Контакты ответственных появятся здесь, когда организатор импортирует твою регистрацию.")

    @result.message(Command("reminders"))
    async def reminders(message: Message):
        if not admin(message):
            return
        usage = "Формат: /reminders ID ДНИ ЧАСЫ ПОВТОРЫ\nНапример: /reminders 1 3 24 2\nПосмотреть настройки: /reminders 1"
        try:
            parts = message.text.split()
            if len(parts) not in {2, 5}:
                raise ValueError(usage)
            with transaction(factory) as session:
                event = session.get(Event, int(parts[1]))
                if event is None:
                    raise ValueError("Мероприятие не найдено")
                changed = len(parts) == 5
                if changed:
                    if utc(event.starts_at) <= now():
                        raise ValueError("Мероприятие уже началось; настройки менять нельзя")
                    days, hours, repeats = map(int, parts[2:])
                    if not (1 <= days <= 365 and 1 <= hours <= 720 and 0 <= repeats <= 10):
                        raise ValueError("Дни: 1–365; интервал в часах: 1–720; повторы: 0–10")
                    event.days_before, event.reminder_hours, event.max_reminders = days, hours, repeats
                    dirty(session)
                text = (f"«{event.title}»\nПервый запрос: за {event.days_before} дн. до начала.\n"
                        f"Интервал: {event.reminder_hours} ч.\nПовторов после первого запроса: {event.max_reminders}.\n"
                        f"Рассылка: {'включена' if event.enabled else 'выключена'}.")
                if changed:
                    text += ("\nНастройки сохранены. Уже отправленные сообщения учитываются; ответы не сбрасываются. "
                             "Интервал отсчитывается от последней отправки. Если новый срок уже наступил, "
                             "сообщения могут начать отправляться сразу при включённой рассылке. "
                             "Ночью с 22:00 до 09:00 по Москве отправок нет. "
                             "Срок ответа на предложение из резерва остаётся 6 часов.")
            await answer_long(message, text)
        except (ValueError, IndexError) as exc:
            await message.answer(f"{exc}\n{usage}" if str(exc) != usage else usage)

    @result.callback_query(F.data.startswith("room:"))
    async def room_help(callback: CallbackQuery):
        try:
            _, rid, generation = callback.data.split(":")
            with factory() as session:
                row = session.get(Registration, int(rid))
                if (not row or row.telegram_id != callback.from_user.id or
                        row.generation != int(generation) or not rooms.visible(session, row)):
                    raise ValueError()
                organizer = session.get(Event, row.event_id).organizer
        except (ValueError, TypeError):
            await callback.answer("Открой «Мои мероприятия» для актуальной информации.", show_alert=True)
            return
        await callback.answer()
        await callback.message.answer(f"📍 Не знаешь, как дойти до аудитории?\n\nНапиши @{organizer}")

    @result.message(Command("rooms", "rooms_sync", "rooms_publish"))
    async def room_admin(message: Message):
        if not admin(message):
            return
        try:
            command, raw_id, *args = message.text.split()
            command = command.split("@")[0]
            event_id = int(raw_id)
        except ValueError:
            await message.answer("Укажите ID мероприятия, например /rooms 1.")
            return
        try:
            with transaction(factory) as session:
                rooms.event_for_edit(session, event_id)
                if command == "/rooms" and args:
                    rooms.configure(session, event_id, args)
                    session.flush()
                plan = session.get(RoomPlan, event_id)
                if plan is None:
                    raise ValueError(f"Задайте три или четыре аудитории: /rooms {event_id} 301 302 303")
                if command == "/rooms":
                    text = "Аудитории: " + plan.choices.replace("|", ", ") + "\n" + rooms.stats(session, event_id)
                elif command == "/rooms_publish":
                    if len(args) != 1:
                        raise ValueError("Используйте команду с кодом из результата /rooms_sync.")
                    rooms.publish(session, plan, args[0])
                    text = "Распределение опубликовано."
                else:
                    if args:
                        raise ValueError(f"Формат: /rooms_sync {event_id}")
                    plan.preview = None
            if command == "/rooms_sync":
                async with sheet_lock:
                    values = await asyncio.to_thread(sheets.room_rows)
                with transaction(factory) as session:
                    rooms.event_for_edit(session, event_id)
                    plan = session.get(RoomPlan, event_id)
                    rooms.stage(session, plan, values)
                    text = (rooms.stats(session, event_id) + "\nОшибок: 0. Проверьте назначения, включая повторные регистрации."
                            f"\nДля публикации: /rooms_publish {event_id} {plan.preview}")
            await message.answer(text)
        except ValueError as exc:
            await message.answer(str(exc))
        except Exception as exc:
            logging.getLogger(__name__).error("Room administration failed (%s)", type(exc).__name__)
            await message.answer("Не удалось обработать распределение. Проверьте доступ к таблице и БД.")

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
