"""Работа с SQLite (users.db): соединение, схема, миграции, DB-хелперы.

Извлечён из main.py (задача 4.1, шаг 4) — чистая декомпозиция без изменения
поведения. Side-effects при импорте СОХРАНЕНЫ намеренно: при импорте модуля
открывается соединение sqlite3 с users.db и выполняется CREATE TABLE / миграция
колонок — ровно как было в main.py. Отдельная функция init_db() намеренно НЕ
вводится.

ВАЖНО про conn/cursor: это изменяемые модульные глобали, которые тестовая
фикстура temp_db подменяет. Снаружи к ним обращаются ТОЛЬКО как db.conn /
db.cursor (через `import db`), НИКОГДА `from db import conn`, иначе подмена
в фикстуре перестаёт работать. DB-функции внутри этого модуля используют свои
модульные глобали conn/cursor напрямую (они в одном модуле — это корректно).
"""
import sqlite3
from contextlib import closing


# Рабочее соединение с users.db (относительный путь от CWD).
# check_same_thread=False обязателен: бот многопоточный (aiogram).
conn = sqlite3.connect('users.db', check_same_thread=False)
cursor = conn.cursor()

# Создание таблицы + идемпотентная миграция колонок настроек.
# Выполняется через отдельное короткоживущее соединение, как было в main.py.
with closing(sqlite3.connect('users.db')) as _ddl_db:
    _ddl_db.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            email TEXT NOT NULL,
            password TEXT NOT NULL,
            notify_enabled INTEGER NOT NULL DEFAULT 1,
            notify_minutes INTEGER NOT NULL DEFAULT 10,
            autoclick_enabled INTEGER NOT NULL DEFAULT 1,
            group_name TEXT,
            group_manual INTEGER NOT NULL DEFAULT 0,
            last_seen_message_id TEXT,
            notify_schedule_enabled INTEGER NOT NULL DEFAULT 1,
            notify_messages_enabled INTEGER NOT NULL DEFAULT 1,
            last_seen_group_file_id INTEGER
        )
    ''')
    # Миграция уже существующих БД: добавляем недостающие колонки настроек
    # (ALTER TABLE ADD COLUMN идемпотентным не является).
    _user_columns = {row[1] for row in _ddl_db.execute("PRAGMA table_info(users)")}
    if 'notify_enabled' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN notify_enabled INTEGER NOT NULL DEFAULT 1')
    if 'notify_minutes' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN notify_minutes INTEGER NOT NULL DEFAULT 10')
    if 'autoclick_enabled' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN autoclick_enabled INTEGER NOT NULL DEFAULT 1')
    # group_name — учебная группа пользователя (задача C.0); нужна для
    # уведомлений об изменении расписания. Nullable: определяется из ЛК.
    if 'group_name' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN group_name TEXT')
    # group_manual — группа задана пользователем (/group): определение по ЛК
    # её не перезаписывает. На странице ЛК бывает несколько групп, и первая —
    # не всегда своя.
    if 'group_manual' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN group_manual INTEGER NOT NULL DEFAULT 0')
    # last_seen_message_id — id последнего виденного входящего ЛК (задача C.2);
    # по нему фоновый опрос отличает новые сообщения от уже показанных.
    if 'last_seen_message_id' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN last_seen_message_id TEXT')
    # Тумблеры уведомлений бота (задача B.1): подписки на уведомления об
    # изменении расписания (C.1) и о новых сообщениях ЛК (C.2). По умолчанию вкл.
    if 'notify_schedule_enabled' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN notify_schedule_enabled INTEGER NOT NULL DEFAULT 1')
    if 'notify_messages_enabled' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN notify_messages_enabled INTEGER NOT NULL DEFAULT 1')
    # last_seen_group_file_id — id последней виденной записи «Файлов группы» ЛК;
    # по нему фоновый опрос отличает новые записи (id в ЛК только растут).
    if 'last_seen_group_file_id' not in _user_columns:
        _ddl_db.execute('ALTER TABLE users ADD COLUMN last_seen_group_file_id INTEGER')
    _ddl_db.commit()


def is_registered(user_id: int) -> bool:
    cursor.execute('SELECT 1 FROM users WHERE user_id = ?', (user_id,))
    return cursor.fetchone() is not None


# --- Настройки уведомлений о парах -------------------------------------------
NOTIFY_DEFAULT_MINUTES = 10


def get_notify_settings(user_id: int) -> tuple[bool, int]:
    """Возвращает (уведомления включены, за сколько минут предупреждать о паре)."""
    cursor.execute(
        'SELECT notify_enabled, notify_minutes FROM users WHERE user_id = ?',
        (user_id,),
    )
    row = cursor.fetchone()
    if not row:
        return True, NOTIFY_DEFAULT_MINUTES
    enabled_raw, minutes_raw = row
    enabled = True if enabled_raw is None else bool(enabled_raw)
    minutes = int(minutes_raw) if minutes_raw else NOTIFY_DEFAULT_MINUTES
    return enabled, minutes


def set_notify_enabled(user_id: int, enabled: bool) -> None:
    with conn:
        cursor.execute(
            'UPDATE users SET notify_enabled = ? WHERE user_id = ?',
            (1 if enabled else 0, user_id),
        )


def set_notify_minutes(user_id: int, minutes: int) -> None:
    with conn:
        cursor.execute(
            'UPDATE users SET notify_minutes = ? WHERE user_id = ?',
            (minutes, user_id),
        )


def get_autoclick_enabled(user_id: int) -> bool:
    """
    Включена ли автоотметка пользователем. Учитывается при автозапуске
    автокликалки на старте бота: выключил вручную — не запускаем снова.
    """
    cursor.execute('SELECT autoclick_enabled FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    if not row or row[0] is None:
        return True
    return bool(row[0])


def set_autoclick_enabled(user_id: int, enabled: bool) -> None:
    with conn:
        cursor.execute(
            'UPDATE users SET autoclick_enabled = ? WHERE user_id = ?',
            (1 if enabled else 0, user_id),
        )


# --- Учебная группа пользователя (задача C.0) --------------------------------

def get_user_group(user_id: int):
    """Название учебной группы пользователя или None, если не определена."""
    cursor.execute('SELECT group_name FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    return row[0] if row and row[0] else None


def set_user_group(user_id: int, group_name: str, manual: bool = False) -> None:
    """
    Сохраняет учебную группу пользователя. manual=False — найденную в ЛК
    (detect_user_group): группу, заданную вручную, она не перезаписывает.
    manual=True — выбранную пользователем (/group).
    """
    with conn:
        if manual:
            cursor.execute(
                'UPDATE users SET group_name = ?, group_manual = 1 WHERE user_id = ?',
                (group_name, user_id),
            )
        else:
            cursor.execute(
                'UPDATE users SET group_name = ? WHERE user_id = ? AND group_manual = 0',
                (group_name, user_id),
            )


def get_user_group_manual(user_id: int) -> bool:
    """Задана ли группа пользователем вручную (/group), а не найдена в ЛК."""
    cursor.execute('SELECT group_manual FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    return bool(row and row[0])


def set_user_group_auto(user_id: int) -> None:
    """
    /group auto: группа снова определяется по ЛК. Сохранённая остаётся до
    следующего определения — и остаётся после него, если она есть в ЛК.
    """
    with conn:
        cursor.execute('UPDATE users SET group_manual = 0 WHERE user_id = ?', (user_id,))


def get_users_by_group(group_name: str) -> list:
    """user_id всех пользователей указанной учебной группы (задача C.1)."""
    cursor.execute('SELECT user_id FROM users WHERE group_name = ?', (group_name,))
    return [row[0] for row in cursor.fetchall()]


# --- Тумблеры уведомлений бота (задача B.1) ----------------------------------

def get_notify_schedule_enabled(user_id: int) -> bool:
    """Подписан ли пользователь на уведомления об изменении расписания (C.1).

    Неизвестный пользователь / NULL — считаем подписанным (уведомления по
    умолчанию включены).
    """
    cursor.execute('SELECT notify_schedule_enabled FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    if not row or row[0] is None:
        return True
    return bool(row[0])


def set_notify_schedule_enabled(user_id: int, enabled: bool) -> None:
    with conn:
        cursor.execute(
            'UPDATE users SET notify_schedule_enabled = ? WHERE user_id = ?',
            (1 if enabled else 0, user_id),
        )


def get_notify_messages_enabled(user_id: int) -> bool:
    """Подписан ли пользователь на уведомления о новых сообщениях ЛК (C.2)."""
    cursor.execute('SELECT notify_messages_enabled FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    if not row or row[0] is None:
        return True
    return bool(row[0])


def set_notify_messages_enabled(user_id: int, enabled: bool) -> None:
    with conn:
        cursor.execute(
            'UPDATE users SET notify_messages_enabled = ? WHERE user_id = ?',
            (1 if enabled else 0, user_id),
        )


# --- Последнее виденное сообщение ЛК (задача C.2) ----------------------------

def get_last_seen_message_id(user_id: int):
    """id последнего виденного входящего ЛК или None, если опроса ещё не было."""
    cursor.execute('SELECT last_seen_message_id FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    return row[0] if row and row[0] else None


def set_last_seen_message_id(user_id: int, message_id: str) -> None:
    """Запоминает id последнего виденного входящего ЛК."""
    with conn:
        cursor.execute(
            'UPDATE users SET last_seen_message_id = ? WHERE user_id = ?',
            (message_id, user_id),
        )


# --- Последняя виденная запись «Файлов группы» ЛК -----------------------------

def get_last_seen_group_file_id(user_id: int):
    """id последней виденной записи «Файлов группы» или None, если опроса ещё не было."""
    cursor.execute('SELECT last_seen_group_file_id FROM users WHERE user_id = ?', (user_id,))
    row = cursor.fetchone()
    return row[0] if row else None


def set_last_seen_group_file_id(user_id: int, file_id: int) -> None:
    """Запоминает id последней виденной записи «Файлов группы»."""
    with conn:
        cursor.execute(
            'UPDATE users SET last_seen_group_file_id = ? WHERE user_id = ?',
            (file_id, user_id),
        )
