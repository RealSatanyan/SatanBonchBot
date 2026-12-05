"""Сервис авторизации пользователей в ЛК (задача 4.1, шаг 12d).

Извлечён из main.py без изменения поведения. Содержит:
- `parse_login_credentials` — парсинг команды `/login email password`;
- `perform_login` — вход в ЛК и сохранение учётных данных в БД при успехе;
- `auto_login_user` — автоматическая авторизация пользователя из БД;
- `auto_start_lesson` — автозапуск автокликалки при старте бота;
- константы валидации логина (`LOGIN_CMD_RE`, `EMAIL_RE`, `MAX_EMAIL_LEN`,
  `MAX_PASSWORD_LEN`).

`perform_login` и `auto_login_user` создают `DebuggableBonchAPI` и
`LessonController`, регистрируя их в реестрах `lk_client.apis` и
`lesson_controller.controllers`. Доступ к реестрам — строго
модуль-квалифицированный (`import lk_client; lk_client.apis`,
`import lesson_controller; lesson_controller.controllers`), иначе
`from import`-копия зафиксирует устаревшую ссылку. Доступ к БД — через
`db.cursor` / `db.conn`.

Стартовая оркестрация автологина всех пользователей (`auto_login_all_users`)
остаётся в main.py и вызывает `auto_login_user` / `auto_start_lesson` через
реэкспорт.

Направление зависимостей: login_service -> lesson_controller -> lk_client,
а также -> botcore, security, db (вниз по слоям). Модуль НЕ импортирует main
на уровне модуля — цикла зависимостей нет.
"""
import logging
import re

from satanbonchbot.botcore import  bot
from satanbonchbot import lk_client
from satanbonchbot import lesson_controller
from satanbonchbot.lesson_controller import  LessonController
from satanbonchbot import db
from satanbonchbot.db import  get_autoclick_enabled
from satanbonchbot import parsers
from satanbonchbot import timetable_cache
from satanbonchbot.security import  decrypt_password, encrypt_password

LOGIN_CMD_RE = re.compile(r"^/login(?:@\w+)?\s+(\S+)\s+(\S+)\s*$")
MAX_EMAIL_LEN = 254
MAX_PASSWORD_LEN = 256
# Email должен быть похож на email: это отсекает мусор и попытки инъекций
# (email подставляется в URL запроса авторизации в ЛК).
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def parse_login_credentials(message_text: str) -> tuple[str, str] | None:
    """
    Извлекает email и password только из ожидаемого формата /login.
    Возвращает None при невалидном формате.
    """
    if not message_text:
        return None

    match = LOGIN_CMD_RE.match(message_text.strip())
    if not match:
        return None

    email, password = match.group(1), match.group(2)
    if len(email) > MAX_EMAIL_LEN or len(password) > MAX_PASSWORD_LEN:
        return None

    if not EMAIL_RE.match(email):
        return None

    return email, password


def _detect_first_day(html: str) -> None:
    """
    Уточняет опорную дату FIRST_DAY (см. timetable_cache.get_first_day) из
    той же страницы личного расписания: заголовок несёт номер недели и её
    календарный диапазон, так что FIRST_DAY определяется автоматически на
    каждом логине/переопределении группы и не требует ручного обновления
    в .env раз в семестр.

    Ошибки не пробрасывает — это побочный шаг, как и определение группы.
    """
    try:
        week = parsers.parse_week_number(html)
        week_monday = parsers.parse_week_start_date(html)
        if not week or not week_monday:
            return
        first_day = parsers.compute_first_day(week, week_monday)
        timetable_cache._write_first_day_cache(first_day.isoformat())
    except Exception:
        logging.warning("Не удалось уточнить FIRST_DAY по личному расписанию", exc_info=True)


async def detect_user_group(user_id: int, api) -> None:
    """
    Определяет учебную группу пользователя из ЛК (страница raspisanie.php)
    и сохраняет её в БД (задача C.0).

    Групп на странице бывает несколько, и первая — не всегда своя. Поэтому:
    группу, заданную вручную (/group), не трогаем вовсе; сохранённую, если она
    среди найденных, оставляем; иначе берём первую, как раньше.

    Ошибки не пробрасывает: определение группы — побочный шаг и не должно
    ломать вход. Группа нужна для уведомлений об изменении расписания (C.1)
    и для полных ФИО преподавателей в личном расписании.
    """
    try:
        html = await api.get_raw_timetable()
        groups = parsers.parse_user_groups(html)
        stored = db.get_user_group(user_id)
        if not groups:
            logging.info("Группа пользователя %s не найдена на странице расписания", user_id)
        elif db.get_user_group_manual(user_id):
            logging.info("Группы пользователя %s в ЛК: %s — оставлена %s, задана вручную",
                         user_id, ", ".join(groups), stored)
        else:
            group = stored if stored in groups else groups[0]
            db.set_user_group(user_id, group)
            if len(groups) > 1:
                logging.info("Группы пользователя %s в ЛК: %s — оставлена %s",
                             user_id, ", ".join(groups), group)
            else:
                logging.info("Группа пользователя %s определена: %s", user_id, group)
        _detect_first_day(html)
    except Exception as e:
        lk_client.log_lk_failure("Не удалось определить группу пользователя %s", user_id, error=e)


def _hand_over(user_id: int, api) -> None:
    """
    Вход удался: клиент — в реестр и циклу автоотметки, пауза повторного входа
    после прошлой неудачи снята (иначе сессия, умершая после входа, ждала бы её
    конца). Контроллер один на пользователя: есть — получает новый клиент (новый
    рядом оставил бы старый цикл сиротой: отметки и «✅» шли бы дважды), нет —
    создаётся. Автоотметка включена (autoclick_enabled) — цикл запускается:
    раньше контроллер из /login или автологина оставался без start(), и
    автоотметка молчала до перезапуска бота. start() идемпотентен — второго
    цикла не будет.
    """
    lk_client.apis[user_id] = api
    lesson_controller._relogin_paused_until.pop(user_id, None)
    controller = lesson_controller.controllers.get(user_id)
    if controller is None:
        controller = lesson_controller.controllers[user_id] = LessonController(api, bot, user_id)
    else:
        controller.api = api
    if get_autoclick_enabled(user_id) and controller.start():
        logging.info("Автокликалка запущена для пользователя %s.", user_id)


async def auto_login_user(user_id):
    """
    Автоматически авторизует пользователя, если он есть в базе данных.
    Возвращает True, если авторизация успешна, False в противном случае.
    """
    db.cursor.execute('SELECT email, password FROM users WHERE user_id = ?', (user_id,))
    result = db.cursor.fetchone()
    if not result:
        logging.info(f"Пользователь {user_id} не найден в базе данных.")
        return False

    email, password = result
    password = decrypt_password(password)
    logging.info("Попытка автоматической авторизации для пользователя %s", user_id)
    try:
        api = lk_client.DebuggableBonchAPI()
        api.user_id = user_id  # в логах login() — user_id, не email
        lk_client.apis[user_id] = api
        if await api.login(email, password):
            _hand_over(user_id, api)

            # Определяем группу (C.0) и уточняем FIRST_DAY (см. _detect_first_day)
            # на каждом логине, а не только пока группа неизвестна: иначе для
            # пользователей с уже сохранённой группой автоопределение FIRST_DAY
            # ждало бы до ближайшего фонового _redetect_user_groups (раз в
            # GROUP_REDETECT_HOURS, по умолчанию сутки).
            await detect_user_group(user_id, api)

            logging.info("✅ Пользователь %s успешно автоматически авторизован.", user_id)
            return True
        # Неверный пароль или ЛК не пустил — ожидаемо: login() уже записал
        # причину одной строкой WARNING. Раньше здесь бросался ValueError
        # («auto_login_failed») и уходил в лог с трассировкой и email.
        # Пауза — как после неудачного relogin: цикл автоотметки не войдёт
        # снова сразу же, а подождёт 6 ч (ЛК отверг пароль) или 5 минут.
        lesson_controller.pause_relogin(user_id, api)
    except Exception as e:
        logging.error("❌ Ошибка автоматической авторизации для пользователя %s: %s", user_id, e, exc_info=True)
    # Убираем неавторизованный клиент. Контроллер не трогаем: его цикл может
    # уже работать (вход на старте не удался, цикл ждёт входа) — выброшенный из
    # реестра, он остался бы сиротой, а следующий вход запустил бы рядом второй.
    lk_client.apis.pop(user_id, None)
    return False

async def auto_start_lesson(user_id):
    """
    Автоматически запускает автокликалку для пользователя при старте бота —
    но только если пользователь не выключил её вручную (autoclick_enabled).

    Зовётся и когда вход на старте не удался: раньше такой пользователь
    оставался без цикла автоотметки до следующего перезапуска бота. Теперь
    цикл запускается без клиента (api=None) и входит сам через relogin, когда
    пройдёт пауза после неудачи.
    """
    if not get_autoclick_enabled(user_id):
        logging.info(
            "Автокликалка для пользователя %s выключена вручную — не запускаем при старте бота.",
            user_id,
        )
        return
    controller = lesson_controller.controllers.get(user_id)
    if controller is None:
        controller = lesson_controller.controllers[user_id] = LessonController(None, bot, user_id)
    if controller.start():  # Запускаем, если ещё не запущена (идемпотентно)
        logging.info("Автокликалка автоматически запущена для пользователя %s.", user_id)


async def perform_login(user_id: int, email: str, password: str) -> bool:
    """Входит в ЛК и сохраняет данные в БД только при успешном входе."""
    try:
        api = lk_client.DebuggableBonchAPI()
        api.user_id = user_id  # в логах login() — user_id, не email
        ok = await api.login(email, password)
        if not ok:
            return False
        _hand_over(user_id, api)
        db.cursor.execute('SELECT user_id FROM users WHERE user_id = ?', (user_id,))
        existing = db.cursor.fetchone()
        encrypted_password = encrypt_password(password)
        with db.conn:
            if existing:
                db.cursor.execute('UPDATE users SET email = ?, password = ? WHERE user_id = ?',
                                  (email, encrypted_password, user_id))
            else:
                db.cursor.execute('INSERT INTO users (user_id, email, password) VALUES (?, ?, ?)',
                                  (user_id, email, encrypted_password))
        # Определяем группу пользователя из ЛК (C.0).
        await detect_user_group(user_id, api)
        return True
    except Exception as e:
        logging.error("perform_login: ошибка для %s: %s", user_id, e, exc_info=True)
        return False


__all__ = [
    "LOGIN_CMD_RE",
    "EMAIL_RE",
    "MAX_EMAIL_LEN",
    "MAX_PASSWORD_LEN",
    "parse_login_credentials",
    "detect_user_group",
    "auto_login_user",
    "auto_start_lesson",
    "perform_login",
]
