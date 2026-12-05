"""Сервис списка сообщений ЛК (задача 4.1, шаг 12c).

Извлечён из main.py без изменения поведения. Содержит:
- `show_message_list` — отображение сообщения из списка с навигацией;
- `format_message_count` — счётчик сообщений (точное число либо оценка «≈N»);
- `_messages_cache_fresh` — проверка свежести тёплого кэша списка;
- `_build_message_state` — сборка записи `message_states` после первой страницы;
- `_invalidate_messages_cache` — пометка кэша устаревшим.

Тёплый кэш списка сообщений: повторный заход в /messages в пределах
`MESSAGES_CACHE_TTL_SEC` показывает уже загруженное, не перезапрашивая
первую страницу из ЛК.

Файлы ЛК в Telegram: фоновый опрос присылает новые записи «Файлов группы»
(`check_new_group_files_for_user`) и вложения новых писем — документами с
подписью-контрактом (`group_file_caption`, `message_file_caption`).

Внутреннее изменяемое состояние сервиса (`message_states`,
`pending_lk_messages`, `group_files_states`) читается и пишется хэндлерами. Внешний
доступ — строго через `import messages_service; messages_service.message_states`
(модуль-квалифицированный), иначе `from import`-копия зафиксирует устаревшую
ссылку. Поэтому эти словари исключены из `__all__`.

Направление зависимостей: messages_service -> botcore (вниз по слоям).
Модуль НЕ импортирует main на уровне модуля — цикла зависимостей нет.
"""
import asyncio
import html
import logging
import time as time_module
from datetime import date, datetime, timedelta

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton

from satanbonchbot.botcore import  bot
from satanbonchbot.config import  LK_FILES_BACKFILL_USERS, LK_MESSAGE_POLL_MIN, LK_MESSAGE_TEXT_USERS
from satanbonchbot import db
from satanbonchbot import lk_client
from satanbonchbot import lk_messages
from satanbonchbot import parsers
from satanbonchbot.formatting import  _moscow_today

__all__ = [
    'MESSAGES_CACHE_TTL_SEC',
    'show_message_list',
    'format_message_count',
    'check_new_messages_for_user',
    'check_new_group_files_for_user',
    'load_group_files_page',
    'show_group_file',
    'send_group_file_documents',
    'group_file_caption',
    'message_file_caption',
    'message_poll_loop',
    '_messages_cache_fresh',
    '_build_message_state',
    '_invalidate_messages_cache',
]

# Состояния навигации по сообщениям
message_states = {}  # Словарь {user_id: {'messages': [], 'current_index': 0}} для навигации по сообщениям
# Тёплый кэш списка сообщений: повторный заход в /messages в пределах TTL
# показывает уже загруженное, не перезапрашивая первую страницу из ЛК.
MESSAGES_CACHE_TTL_SEC = 300

# Словарь {(user_id, recipient_id): {'text': str, 'title': str, 'label': str}}
pending_lk_messages = {}

# Просмотр «Файлов группы»: {user_id: {'items': [...], 'loaded_pages': int,
# 'total_pages': int, 'per_page': int}} — записи из parsers.parse_group_files.
group_files_states = {}


def format_message_count(loaded: int, total_pages: int, per_page: int, has_more: bool) -> str:
    """Счётчик сообщений: точное число либо оценка «≈N» (страниц × размер)."""
    if not has_more:
        return str(loaded)
    if total_pages > 1 and per_page > 0:
        return f"≈{total_pages * per_page}"
    return f"{loaded}+"


def _messages_cache_fresh(state, now_ts: float, ttl_sec: float) -> bool:
    """True — кэш списка сообщений ещё свежий, можно показать без перезапроса."""
    if not state or not state.get('messages'):
        return False
    fetched_at = state.get('fetched_at')
    if fetched_at is None:
        return False
    return (now_ts - fetched_at) < ttl_sec


def _build_message_state(api, first_page: dict) -> dict:
    """Собирает запись message_states после загрузки первой страницы сообщений."""
    messages = first_page['messages']
    return {
        'api': api,
        'messages': messages,
        'total_pages': first_page['total_pages'],
        'loaded_pages': 1,
        'current_index': 0,
        'per_page': len(messages),
        'fetched_at': time_module.time(),
    }


def _invalidate_messages_cache(user_id) -> None:
    """Помечает кэш сообщений устаревшим — следующий /messages перезапросит ЛК."""
    state = message_states.get(user_id)
    if state:
        state['fetched_at'] = None


async def show_message_list(user_id: int, chat_id: int, index: int):
    """
    Отображает список сообщений с навигацией.
    """
    if user_id not in message_states:
        return

    state = message_states[user_id]
    messages = state['messages']
    if not messages or index < 0 or index >= len(messages):
        return

    # Есть ли ещё не загруженные страницы (для счётчика и кнопки «Вперёд»).
    has_more_pages = state.get('loaded_pages', 1) < state.get('total_pages', 1)

    msg = messages[index]

    # Формируем текст сообщения
    unread_marker = "🔴" if msg.get('is_unread', False) else ""
    files_marker = "📎" if msg.get('has_files', False) else ""
    date = msg.get('date', '')[:10] if msg.get('date') else ''
    sender = msg.get('sender', 'Неизвестно')
    if sender and '(' in sender:
        sender = sender.split('(')[0].strip()

    title = msg.get('title', 'Без названия')
    if len(title) > 100:
        title = title[:97] + '...'

    count_display = format_message_count(
        len(messages), state.get('total_pages', 1), state.get('per_page', 0), has_more_pages
    )
    # parse_mode='HTML' (см. inbox.py): Markdown-режим ронял Telegram-парсер на
    # несбалансированных `*`/`_`/`[` в темах и ФИО отправителей из ЛК.
    text = f"{unread_marker} <b>Сообщение {index + 1} из {html.escape(count_display)}</b>\n\n"
    text += f"📅 <b>Дата:</b> {html.escape(date)}\n"
    text += f"👤 <b>Отправитель:</b> {html.escape(sender)}\n"
    text += f"📋 <b>Тема:</b> {html.escape(title)}\n"
    if files_marker:
        text += f"{files_marker} <b>Есть файлы</b>\n"

    # Создаем клавиатуру для навигации
    keyboard = []
    row = []

    if index > 0:
        row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"msg_prev_{index}"))
    if index < len(messages) - 1 or has_more_pages:
        row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"msg_next_{index}"))

    if row:
        keyboard.append(row)

    keyboard.append([InlineKeyboardButton(text="📖 Открыть сообщение", callback_data=f"msg_open_{msg['id']}")])
    keyboard.append([InlineKeyboardButton(text="🔄 Обновить список", callback_data="msg_refresh")])

    reply_markup = InlineKeyboardMarkup(inline_keyboard=keyboard)

    try:
        await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)
    except Exception as e:
        logging.error(f"Ошибка при отправке списка сообщений: {e}")


# --- Уведомления о новых сообщениях ЛК (задача C.2) --------------------------

def _short_sender(sender):
    """Отправитель письма без хвоста в скобках — как в списке входящих."""
    if sender and '(' in sender:
        return sender.split('(')[0].strip()
    return sender


async def _notify_new_messages(user_id: int, new_messages: list) -> None:
    """Шлёт пользователю уведомление о новых входящих ЛК (до 5 в списке)."""
    count = len(new_messages)
    lines = []
    for msg in new_messages[:5]:
        sender = _short_sender(msg.get('sender', 'Неизвестно'))
        title = msg.get('title', 'Без названия')
        if len(title) > 80:
            title = title[:77] + '...'
        lines.append(f"👤 {sender}\n📋 {title}")

    text = f"📨 Новых сообщений в ЛК: {count}\n\n" + "\n\n".join(lines)
    if count > 5:
        text += f"\n\n…и ещё {count - 5}"
    text += "\n\nОткрой «✉️ Сообщения», чтобы прочитать."

    try:
        await bot.send_message(user_id, text)
    except Exception as e:
        logging.warning("Не удалось отправить уведомление о сообщениях %s: %s", user_id, e)


# Полный текст новых писем — для LK_MESSAGE_TEXT_USERS: преподы пишут задания,
# даты и бригады в самом письме, шлюз владельца вынимает оттуда сроки.
# Больше 10 за опрос — остальные одной строкой «…и ещё N — открой «✉️ Сообщения»».
MESSAGE_TEXTS_PER_POLL = 10
MESSAGE_TEXT_FAILED = "(текст не загрузился — открой «✉️ Сообщения»)"


async def _send_new_message_texts(user_id: int, new_messages: list) -> None:
    """
    Вместо сводки — каждое новое письмо отдельным сообщением, старые первыми.
    Шапка — контракт со шлюзом: первая строка ровно «✉️ Письмо из ЛК».

    get_message отмечает письмо прочитанным в ЛК, поэтому открываем только те,
    что шлём: не влезшие в MESSAGE_TEXTS_PER_POLL остаются непрочитанными.
    """
    oldest_first = new_messages[::-1]  # на странице новые сверху
    for msg in oldest_first[:MESSAGE_TEXTS_PER_POLL]:
        sender = _short_sender(msg.get('sender') or 'Неизвестно')
        title = msg.get('title') or 'Без названия'
        header = f"✉️ Письмо из ЛК\n📋 {_one_line(title)}\n👤 {_one_line(sender)} · {msg.get('date') or ''}"
        try:
            letter = await lk_messages.fresh_call(user_id, lambda api: api.get_message(msg['id']))
        except Exception as e:
            logging.warning("Текст письма %s для %s не загрузился: %s", msg['id'], user_id, e)
            letter = None
        body = parsers.message_html_to_text((letter or {}).get('annotation')).strip()
        # Пустой ответ ({} при ошибке ЛК) или пустое письмо — та же шапка и строка-заглушка.
        body = _clip(body, TELEGRAM_TEXT_MAX - len(header) - 2) if body else MESSAGE_TEXT_FAILED
        await _send(bot.send_message, user_id, f"{header}\n\n{body}", disable_notification=False)
    rest = len(oldest_first) - MESSAGE_TEXTS_PER_POLL
    if rest > 0:
        await _send(bot.send_message, user_id, f"…и ещё {rest} — открой «✉️ Сообщения»")


async def check_new_messages_for_user(user_id: int) -> int:
    """
    Опрашивает 1-ю страницу входящих ЛК пользователя и уведомляет о новых
    сообщениях. Возвращает число сообщений, о которых уведомили.

    Первый опрос только фиксирует точку отсчёта (last_seen_message_id) —
    без уведомлений, чтобы не спамить уже накопившимися сообщениями.

    Уважает тумблер B.1: если пользователь отключил уведомления о сообщениях,
    ЛК не опрашиваем вовсе — ни пуша, ни лишнего запроса (антибот).

    Пользователям из LK_MESSAGE_TEXT_USERS вместо сводки — полный текст каждого
    письма (_send_new_message_texts); вложения в обоих случаях идут после.
    """
    if not db.get_notify_messages_enabled(user_id):
        return 0

    # fresh_call: мёртвая сессия — один повторный вход и повтор; None — клиента нет.
    first_page = await lk_messages.fresh_call(user_id, lambda api: api.get_messages_page(1))
    messages = (first_page or {}).get('messages', [])
    if not messages:
        return 0

    # Входящие на странице 1 идут сверху вниз — новые первыми.
    newest_id = messages[0]['id']
    last_seen = db.get_last_seen_message_id(user_id)

    if last_seen is None:
        db.set_last_seen_message_id(user_id, newest_id)
        return 0
    if last_seen == newest_id:
        return 0

    new_messages = []
    for msg in messages:
        if msg['id'] == last_seen:
            break
        new_messages.append(msg)
    # last_seen не найден на странице (новых больше, чем влезло) — всё новое.
    if not new_messages:
        new_messages = messages

    db.set_last_seen_message_id(user_id, newest_id)
    if user_id in LK_MESSAGE_TEXT_USERS:
        await _send_new_message_texts(user_id, new_messages)
    else:
        await _notify_new_messages(user_id, new_messages)
    await _send_new_message_files(user_id, new_messages)
    return len(new_messages)


# --- Файлы ЛК в Telegram: «Файлы группы» и вложения писем -------------------
# Подпись документа — контракт: шлюз владельца раскладывает документы от бота
# по подписи. Первая строка — ровно «метка, пробел, тема».

# Пауза после каждой отправки: в один чат Telegram пропускает ~1 сообщение в секунду.
SEND_PAUSE_SEC = 1
# Новых записей «Файлов группы» за опрос; остальные — строкой «…и ещё N в ЛК».
GROUP_FILES_PER_POLL = 10
# Текст записи — целиком: преподы пишут там сами задания (даты, бригады,
# аудитории). Режет только предел сообщения Telegram (4096, с запасом:
# Telegram считает в UTF-16, эмодзи — за два).
TELEGRAM_TEXT_MAX = 4000
# Потолок страниц при разовой выгрузке архива — на случай, если пейджер ЛК
# всегда показывает «Следующую».
GROUP_FILES_MAX_PAGES = 30
# Вложения новых писем — только за последние 3 дня и не больше 10 файлов за
# опрос: у тех, чья сессия неделями была мертва, «новыми» разом становятся
# давно пришедшие письма.
MESSAGE_FILES_MAX_AGE_DAYS = 3
MESSAGE_FILES_PER_POLL = 10


def _one_line(text: str) -> str:
    """Переносы и пробелы из вёрстки ЛК — в один пробел: строка подписи не должна рваться."""
    return ' '.join(text.split())


def group_file_caption(item: dict) -> str:
    """Подпись документа из «Файлов группы»: «📁 Тема» / «👤 Отправитель · ДД.ММ.ГГГГ»."""
    return f"📁 {_one_line(item['subject'])}\n👤 {_one_line(item['sender'])} · {item['date'][:10]}"


def message_file_caption(msg: dict) -> str:
    """Подпись вложения письма ЛК: «✉️ Тема» / «👤 Отправитель · ДД.ММ.ГГГГ»."""
    sender = _short_sender(msg.get('sender') or 'Неизвестно')
    title = msg.get('title') or 'Без названия'
    return f"✉️ {_one_line(title)}\n👤 {_one_line(sender)} · {(msg.get('date') or '')[:10]}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _message_date(msg: dict) -> date:
    """Дата письма из «ДД.ММ.ГГГГ ЧЧ:ММ» (parsers.parse_message_rows); не разобрать — date.min."""
    try:
        return datetime.strptime((msg.get('date') or '')[:10], '%d.%m.%Y').date()
    except ValueError:
        return date.min


async def _send(method, *args, **kwargs) -> None:
    """
    Вызов Bot API, после него пауза SEND_PAUSE_SEC. На TelegramRetryAfter —
    ждём retry_after и повторяем один раз. Прочие сбои — в лог: одна
    неотправленная вещь не останавливает остальные.
    """
    try:
        try:
            await method(*args, **kwargs)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            await method(*args, **kwargs)
    except Exception as e:
        logging.warning("Не удалось отправить в Telegram: %s", e)
    await asyncio.sleep(SEND_PAUSE_SEC)


async def _send_lk_files(user_id: int, files: list, caption: str, where: str, silent: bool = False) -> None:
    """
    Скачивает файлы ЛК и шлёт их документами с подписью caption. Не скачался
    или больше 50 МБ — вместо документа строка «📎 имя — не скачался, он в ЛК
    → «where»», остальные файлы идут дальше.
    """
    for file in files:
        try:
            data = await lk_messages.fresh_call(user_id, lambda api: api.download_lk_file(file['url']))
        except Exception as e:
            logging.warning("Файл ЛК %r для %s не скачался: %s", file['name'], user_id, e)
            data = None
        if not data:
            await _send(bot.send_message, user_id, f"📎 {file['name']} — не скачался, он в ЛК → «{where}»",
                        disable_notification=silent)
            continue
        await _send(bot.send_document, user_id, BufferedInputFile(data, filename=file['name']),
                    caption=caption, disable_notification=silent)


async def _send_new_message_files(user_id: int, new_messages: list) -> None:
    """Вложения новых писем (после сводки) — документами с подписью «✉️ Тема»."""
    since = _moscow_today() - timedelta(days=MESSAGE_FILES_MAX_AGE_DAYS)
    queue = [
        (msg, file)
        for msg in reversed(new_messages)  # на странице новые сверху — шлём старые первыми
        if _message_date(msg) >= since
        for file in msg.get('files') or []
    ]
    for msg, file in queue[:MESSAGE_FILES_PER_POLL]:
        await _send_lk_files(user_id, [file], message_file_caption(msg), "Сообщения")
    if len(queue) > MESSAGE_FILES_PER_POLL:
        await _send(bot.send_message, user_id, f"…и ещё {len(queue) - MESSAGE_FILES_PER_POLL} в ЛК")


async def _send_group_file_item(user_id: int, item: dict, silent: bool = False) -> None:
    """Запись «Файлов группы»: шапка и текст сообщением, затем её файлы документами."""
    text = f"📁 Новое в «Файлах группы»\n📚 {item['subject']}\n👤 {item['sender']} · {item['date']}"
    if item['text']:
        text += "\n" + _clip(item['text'], TELEGRAM_TEXT_MAX - len(text) - 1)
    await _send(bot.send_message, user_id, text, disable_notification=silent)
    await _send_lk_files(user_id, item['files'], group_file_caption(item), "Файлы группы", silent)


async def send_group_file_documents(user_id: int, item: dict) -> None:
    """«📥 Скачать файлы»: файлы записи документами с подписью «📁 Тема»."""
    await _send_lk_files(user_id, item['files'], group_file_caption(item), "Файлы группы")


async def show_group_file(user_id: int, chat_id: int, index: int):
    """
    Показывает запись «Файлов группы» №index: отправитель, дата, тема, текст
    и имена файлов. Кнопки — ◀️/▶️, «📥 Скачать файлы», «🔄 Обновить».
    """
    state = group_files_states.get(user_id)
    if not state or not 0 <= index < len(state['items']):
        return
    items = state['items']
    item = items[index]
    has_more_pages = state['loaded_pages'] < state['total_pages']
    count = format_message_count(len(items), state['total_pages'], state['per_page'], has_more_pages)

    # HTML, как у входящих: Markdown ронял Telegram на `*`/`_`/`[` из текстов ЛК.
    text = f"{'🔴 ' if item['unread'] else ''}<b>📁 Файлы группы — {index + 1} из {html.escape(count)}</b>\n\n"
    text += f"📅 <b>Дата:</b> {html.escape(item['date'])}\n"
    text += f"👤 <b>Отправитель:</b> {html.escape(item['sender'])}\n"
    text += f"📚 <b>Тема:</b> {html.escape(item['subject'])}\n"
    if item['text']:
        text += f"\n{html.escape(_clip(item['text'], 1500))}\n"
    if item['files']:
        text += "\n📎 <b>Файлы:</b>\n" + "".join(f"  • {html.escape(f['name'])}\n" for f in item['files'])

    nav = []
    if index > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"gf_prev_{index}"))
    if index < len(items) - 1 or has_more_pages:
        nav.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"gf_next_{index}"))
    keyboard = [nav] if nav else []
    if item['files']:
        keyboard.append([InlineKeyboardButton(text="📥 Скачать файлы", callback_data=f"gf_dl_{item['id']}")])
    keyboard.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="gf_refresh")])

    try:
        await bot.send_message(chat_id, text, parse_mode="HTML",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
    except Exception as e:
        logging.error("Ошибка при отправке записи «Файлов группы»: %s", e)


async def load_group_files_page(user_id: int, page: int = 1):
    """(записи, всего страниц) страницы «Файлов группы»; None — клиента ЛК нет."""
    # fresh_call: мёртвая сессия — один повторный вход и повтор.
    page_html = await lk_messages.fresh_call(user_id, lambda api: api.get_group_files_page(page))
    if page_html is None:
        return None
    return parsers.parse_group_files(page_html), parsers.parse_total_group_files_pages(page_html)


async def _load_all_group_files(user_id: int):
    """Записи «Файлов группы» со всех страниц; None — клиента ЛК нет или страница пуста."""
    items, page, total_pages = {}, 1, 1
    while page <= min(total_pages, GROUP_FILES_MAX_PAGES):
        loaded = await load_group_files_page(user_id, page)
        if not loaded or not loaded[0]:
            return None
        # По id: пока листаем, новая запись может сдвинуть страницы на одну.
        items.update((item['id'], item) for item in loaded[0])
        total_pages = max(total_pages, loaded[1])
        page += 1
    if total_pages > GROUP_FILES_MAX_PAGES:
        logging.warning("«Файлы группы» %s: страниц %s, выгружены первые %s",
                        user_id, total_pages, GROUP_FILES_MAX_PAGES)
    return list(items.values())


def _semester_start(today: date) -> date:
    """Начало текущего семестра: осенний — с 1 сентября (январь — его сессия), весенний — с 1 февраля."""
    if today.month >= 9:
        return date(today.year, 9, 1)
    if today.month == 1:
        return date(today.year - 1, 9, 1)
    return date(today.year, 2, 1)


async def check_new_group_files_for_user(user_id: int) -> int:
    """
    Опрашивает 1-ю страницу «Файлов группы» ЛК и присылает новые записи:
    сообщением и файлами-документами. Возвращает число присланных записей.

    Первый опрос только запоминает max id (точка отсчёта) — без отправки.
    Дальше — записи с id больше запомненного (id в ЛК только растут), старые
    первыми, не больше GROUP_FILES_PER_POLL; про остальные — строка «…и ещё
    N в ЛК». Под тем же тумблером, что и уведомления о сообщениях (B.1).

    Пользователю из LK_FILES_BACKFILL_USERS первый опрос вместо этого
    разово шлёт архив текущего семестра со всех страниц, без звука и без предела.
    """
    if not db.get_notify_messages_enabled(user_id):
        return 0

    last_seen = db.get_last_seen_group_file_id(user_id)
    backfill = last_seen is None and user_id in LK_FILES_BACKFILL_USERS
    if backfill:
        items = await _load_all_group_files(user_id)
    else:
        loaded = await load_group_files_page(user_id, 1)
        items = loaded[0] if loaded else None
    if not items:
        return 0

    newest_id = max(item['id'] for item in items)
    if last_seen is None and not backfill:
        db.set_last_seen_group_file_id(user_id, newest_id)
        return 0

    new_items = sorted((item for item in items if item['id'] > (last_seen or 0)), key=lambda item: item['id'])
    if backfill:
        # Архив — только текущий семестр. 06.12 он начался с записи 2024 года:
        # «это ж файл с самого начала учёбы».
        since = _semester_start(_moscow_today())
        new_items = [item for item in new_items if _message_date(item) >= since]
    if not new_items:
        if backfill:  # за семестр пусто — точка отсчёта всё равно нужна, иначе архив грузился бы каждый опрос
            db.set_last_seen_group_file_id(user_id, newest_id)
        return 0
    limit = len(new_items) if backfill else GROUP_FILES_PER_POLL
    for item in new_items[:limit]:
        await _send_group_file_item(user_id, item, silent=backfill)
    if len(new_items) > limit:
        await _send(bot.send_message, user_id, f"…и ещё {len(new_items) - limit} в ЛК")
    # Запоминаем после отправки: прерванная рассылка (перезапуск бота)
    # повторится целиком, а не потеряет файлы.
    db.set_last_seen_group_file_id(user_id, newest_id)
    if backfill:
        logging.info("Архив «Файлов группы» выгружен пользователю %s: %s записей", user_id, len(new_items))
    return min(len(new_items), limit)


async def message_poll_loop() -> None:
    """
    Фоновый цикл уведомлений о новых сообщениях ЛК (задача C.2) и новых
    записях «Файлов группы».

    Каждые LK_MESSAGE_POLL_MIN минут опрашивает входящие и «Файлы группы»
    каждого авторизованного пользователя. Запросы стагерятся, чтобы не
    нагружать ЛК.
    """
    interval = LK_MESSAGE_POLL_MIN * 60
    logging.info("📨 Фоновый опрос сообщений ЛК запущен (раз в %s мин)", LK_MESSAGE_POLL_MIN)
    while True:
        await asyncio.sleep(interval)
        for user_id in list(lk_client.apis.keys()):
            try:
                notified = await check_new_messages_for_user(user_id)
                if notified:
                    logging.info("Уведомил пользователя %s о %s новых сообщениях ЛК", user_id, notified)
            except Exception as e:
                lk_client.log_lk_failure("Ошибка опроса сообщений ЛК для %s", user_id, error=e)
            # Отдельный try: сбой одного опроса не отменяет другой.
            try:
                sent = await check_new_group_files_for_user(user_id)
                if sent:
                    logging.info("Прислал пользователю %s %s новых записей «Файлов группы»", user_id, sent)
            except Exception as e:
                lk_client.log_lk_failure("Ошибка опроса «Файлов группы» ЛК для %s", user_id, error=e)
            await asyncio.sleep(2)
