"""Клиент личного кабинета lk.sut.ru (задача 4.1, шаг 10).

Расширенный API-клиент ЛК (DebuggableBonchAPI), общий http-хелпер _lk_fetch
с ретраями, debug-дампы HTML-страниц, реестр API-инстансов по user_id и
аксессор публичного расписания (get_timetable_api).

Домен сообщений ЛК (get_message_api, поиск получателей, загрузка файла,
отправка сообщения) вынесен в lk_messages.py (задача B.2 фазы 5).

Разделяемое состояние:
- ``apis`` — изменяемый словарь ``{user_id: DebuggableBonchAPI}``. main.py и
  хэндлеры обращаются к нему как ``lk_client.apis`` (модуль-квалифицированный
  доступ), словарь мутируется на месте и не переприсваивается.
- ``timetable_api`` — синглтон ``TimetableBonchAPI``, переприсваивается в
  ``get_timetable_api``; внешний доступ строго через ``lk_client.timetable_api``.

Модуль НЕ импортирует main на уровне модуля (избегаем цикла с
lesson_controller). ``auto_login_user``/``perform_login``/``LessonController``
остаются в main.py.
"""

import asyncio
import html
import json
import logging
import os
import re
import time as time_module
from datetime import datetime
from pathlib import Path
from typing import Optional

import aiohttp
import pytz
from bs4 import BeautifulSoup
from yarl import URL as YarlURL

from bonchapi import BonchAPI, parser

from satanbonchbot import parsers
from satanbonchbot import timetable_cache
from satanbonchbot.config import  get_lk_semaphore, LESSON_INTERVALS, BROWSER_HEADERS, USER_AGENT
from satanbonchbot.monitoring import  _note_parser_failure

# `apis` и `timetable_api` намеренно НЕ входят в __all__: это разделяемое
# изменяемое состояние, доступ к нему — строго через lk_client.<имя> (модуль-
# квалифицированный), иначе `from lk_client import *` сделал бы снимок ссылки.
__all__ = [
    "DebuggableBonchAPI",
    "SessionExpired",
    "FileTooLarge",
    "LK_FILE_MAX_BYTES",
    "save_debug_dump",
    "get_timetable_api",
    "TimetableBonchAPI",
    "BROWSER_HEADERS",
]

# Импорт для работы с расписанием без авторизации
from satanbonchbot.public_timetable import BonchAPI as TimetableBonchAPI


# --- Общий http-хелпер для запросов в ЛК (задача A.1) ------------------------

# База экспоненциального бэкоффа: пауза перед повтором — _LK_RETRY_BACKOFF_SEC
# * 2**попытка (1.5с, 3с). Вынесена в модульную переменную — тесты её обнуляют.
_LK_RETRY_BACKOFF_SEC = 1.5
_LK_RETRIES = 3


async def _lk_fetch(
    session, method: str, url: str, *, idempotent: bool = True,
    read_body: bool = True, **kwargs
) -> tuple[int, str]:
    """Выполняет HTTP-запрос в ЛК через переданную session с ретраями.

    Возвращает (статус, тело). Тело декодируется через response.text(): по
    charset из Content-Type — страницы lk.sut.ru отдаются в cp1251, хардкод
    utf-8 ломал кириллицу в мойибейк. errors='replace' — устойчивость к
    усечённому/битому ответу (не падаем в UnicodeDecodeError). Сетевые сбои,
    таймауты и ответы 5xx повторяются с экспоненциальным бэкоффом: раньше
    первая же ошибка сети роняла вход / автоотметку / напоминание.

    ``idempotent`` — для запросов, которые безопасно повторять (GET, поиск,
    вход). Для НЕидемпотентных (отправка сообщения: повтор после успешного
    POST создаст дубль) передаётся ``idempotent=False`` — тогда повторяются
    только заведомо «доотправочные» сбои: соединение не установлено, запрос
    не ушёл (``aiohttp.ClientConnectorError``); 5xx и неоднозначные сбои
    после отправки не ретраятся, ошибка пробрасывается вызывающему.

    ``read_body=False`` — когда нужен только статус (этапы логина: открытие
    кабинета, ?login=no/yes). Тело тогда НЕ вычитывается: страница ЛК после
    входа большая/отдаётся медленно, и `response.read()` на ней может висеть
    до таймаута — а тело там не нужно. Возвращается пустая строка.

    proxy=None, заголовки, таймаут и cookie_jar берутся из переданной session;
    семафор ЛК (get_lk_semaphore) остаётся за вызывающим кодом.
    """
    request = session.post if method.upper() == "POST" else session.get
    status, text = 0, ""
    for attempt in range(_LK_RETRIES):
        try:
            async with request(url, proxy=None, **kwargs) as response:
                status = response.status
                if read_body:
                    # text() декодирует по charset ответа (lk.sut.ru — cp1251),
                    # errors='replace' — не падать на усечённом/битом теле.
                    text = await response.text(errors="replace")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            pre_send = isinstance(e, aiohttp.ClientConnectorError)
            if not idempotent and not pre_send:
                raise
            if attempt >= _LK_RETRIES - 1:
                raise
            logging.warning("Сбой запроса в ЛК (%s) — повтор (попытка %s): %s",
                             url, attempt + 1, e)
            await asyncio.sleep(_LK_RETRY_BACKOFF_SEC * (2 ** attempt))
            continue
        if status >= 500 and idempotent and attempt < _LK_RETRIES - 1:
            logging.warning("ЛК ответил %s на %s — повтор (попытка %s)",
                            status, url, attempt + 1)
            await asyncio.sleep(_LK_RETRY_BACKOFF_SEC * (2 ** attempt))
            continue
        return status, text
    return status, text


# Ответ ЛК (HTTP 200) на запрос без живой сессии — raspisanie.php, sendto2.php.
ERR_MSG = "У Вас нет прав доступа. Или необходимо перезагрузить приложение.."


def is_session_stub(text: str) -> bool:
    """Заглушка мёртвой сессии вместо ответа ЛК: ERR_MSG или <script> с редиректом на login=no."""
    return "login=no" in (text or "") or (text or "").strip() == ERR_MSG


class LKUnavailable(Exception):
    """ЛК (или прокси до него) ответил ошибкой HTTP >= 400 — страница не получена.

    Не ValueError: сессия тут ни при чём, переавторизация не нужна. Для gate'а
    автоотметки это сбой «ЛК не отвечает», как и сетевая ошибка.
    """


class SessionExpired(ValueError):
    """Сессия ЛК мертва (ERR_MSG или редирект на login=no) — нужен повторный вход.

    Наследник ValueError с «Session expired» в тексте: существующие проверки
    (`except ValueError` + поиск строки в цикле автоотметки и хэндлерах)
    работают без изменений.
    """


# Ожидаемые сбои обращения к ЛК: мёртвая сессия, ошибка HTTP от ЛК или прокси,
# сеть (aiohttp.ClientError) и таймауты (asyncio.TimeoutError — это TimeoutError).
# Прокси до ЛК падает на 30–90 минут, а gate автоотметки ходит в ЛК раз в минуту:
# полная трассировка на каждый такой сбой только топила логи. OSError целиком
# не берём: он прятал бы локальные баги — нет файла, нет прав, кончился диск.
EXPECTED_LK_ERRORS = (SessionExpired, LKUnavailable, aiohttp.ClientError, TimeoutError)


def log_lk_failure(message: str, *args, error: BaseException) -> None:
    """Сбой обращения к ЛК в лог: ожидаемый — одна строка WARNING, прочий — ERROR с трассировкой."""
    if isinstance(error, EXPECTED_LK_ERRORS):
        logging.warning(f"{message}: %s: %s", *args, type(error).__name__, error)
    else:
        logging.error(f"{message}: %s", *args, error, exc_info=error)


# Bot API принимает в sendDocument файлы до 50 МБ — больше незачем и скачивать.
LK_FILE_MAX_BYTES = 50 * 1024 * 1024

# ТСПУ замораживает соединение бота (сервер за рубежом) с российским прокси,
# когда ответ переваливает примерно за 16 КБ: 06.12 файл на 5 МБ встал на
# 16 083 байтах и висел до таймаута. Отправка в ЛК от этого не страдает
# (300 КБ ушли), а куски по 12 КБ на свежих соединениях проходят за доли
# секунды — поэтому файлы ЛК качаются кусками через Range.
LK_FILE_PIECE_BYTES = 12 * 1024
LK_FILE_PIECES_AT_ONCE = 16
LK_FILE_PIECE_TRIES = 3

# Заглушка мёртвой сессии вместо файла: та же, что вместо страниц, в любой из
# двух кодировок (страницы ЛК — в cp1251).
_SESSION_STUB_MARKERS = (b"login=no", ERR_MSG.encode("cp1251"), ERR_MSG.encode("utf-8"))

GROUP_FILES_URL = 'https://lk.sut.ru/cabinet/project/cabinet/forms/files_group_pr.php'


class FileTooLarge(Exception):
    """Файл ЛК больше LK_FILE_MAX_BYTES — Telegram его не примет."""


async def _read_whole_lk_file(response, url: str) -> bytearray:
    """Файл ЛК одним ответом — не больше LK_FILE_MAX_BYTES, лишнее не читается."""
    if (response.content_length or 0) > LK_FILE_MAX_BYTES:
        raise FileTooLarge(f"{response.content_length} байт: {url}")
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) > LK_FILE_MAX_BYTES:
            raise FileTooLarge(f"больше {LK_FILE_MAX_BYTES} байт: {url}")
    return data


class DebuggableBonchAPI(BonchAPI):
    """
    Расширяет стандартный BonchAPI подробными логами при клике.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Постоянный CookieJar: куки должны жить между запросами, иначе ЛК отвечает ERR_MSG/403.
        self.cookie_jar = aiohttp.CookieJar(unsafe=True)
        # Чей это клиент — для логов login(): email и пароль в лог не пишем.
        # Выставляют те, кто создаёт клиент для пользователя (вход, повторный вход).
        self.user_id = None
        # Чем кончился последний login(): True — ЛК отверг пароль (AUTH ответил не
        # «1»), False — вошли или вход сорвался (таймаут, HTTP >= 400, прокси).
        # По нему lesson_controller.pause_relogin выбирает паузу: 6 ч или 5 минут.
        self.login_refused = False
        # Оставляем атрибут для обратной совместимости (используется в других местах кода),
        # но наполняем его из cookie_jar после логина.
        self.cookies = None
        # 30-секундный кэш текущей недели (get_raw_timetable). Поля не
        # сбрасываются — TTL проверяется только при чтении, — так что это заодно
        # последняя удачно загруженная страница и время её загрузки: по ней
        # last_known_lesson_details отвечает, пока ЛК не отвечает.
        self._raw_timetable_cache_html: Optional[str] = None
        self._raw_timetable_cache_ts: Optional[float] = None

    def _refresh_cookies_view(self):
        """Обновляет self.cookies из текущего cookie_jar для совместимости с внешним кодом."""
        try:
            self.cookies = self.cookie_jar.filter_cookies(YarlURL("https://lk.sut.ru/"))
        except Exception:
            # В крайних случаях оставляем как есть
            pass

    def _get_week_safe(self, html: str) -> int:
        """Извлекает номер недели из HTML расписания (см. parsers.parse_week_number)."""
        return parsers.parse_week_number(html)

    def _get_week_param_safe(self, html: str) -> int:
        """Извлекает week_param для POST в raspisanie.php (см. parsers.parse_week_param)."""
        return parsers.parse_week_param(html)

    def _extract_start_lesson_ids(self, timetable_html: str) -> tuple[str, ...]:
        """Извлекает занятия с кнопкой «Начать занятие» (см. parsers.extract_start_lesson_ids)."""
        return parsers.extract_start_lesson_ids(timetable_html)

    async def login(self, email: str, password: str) -> bool:
        """
        Переопределяем метод login для использования HTTPS вместо HTTP.
        Исправляет проблему "The plain HTTP request was sent to HTTPS port".
        """
        # Реальная страница логинит через jQuery $.post(url, {users, parole}) —
        # тело формы, а не query-строка (см. js_new/ajax.js: putLoginTo).
        # POST с кредами в query-строке и пустым телом отличим от AJAX-запроса
        # браузера и попадает под WAF lk.sut.ru (403 на ровном месте).
        AUTH = 'https://lk.sut.ru/cabinet/lib/autentificationok.php'
        CABINET = 'https://lk.sut.ru/cabinet/'

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Referer": CABINET,
        }

        self.login_refused = False
        try:
            timeout_cfg = aiohttp.ClientTimeout(total=40)
            async with get_lk_semaphore():
                async with aiohttp.ClientSession(
                    timeout=timeout_cfg,
                    headers=headers,
                    trust_env=True,
                    cookie_jar=self.cookie_jar,
                    connector=aiohttp.TCPConnector(force_close=True),
                ) as session:
                    # Инициализируем сессию (получаем куки). Каждый запрос —
                    # через _lk_fetch: ретраи при сетевом сбое/5xx, устойчивое чтение.
                    # На этапах логина нужен только статус (куки берутся из
                    # заголовков ответа) — тело не вычитываем (read_body=False),
                    # иначе чтение большой страницы кабинета может висеть.
                    status, body = await _lk_fetch(session, "GET", CABINET, read_body=False)
                    if status >= 400:
                        logging.warning("Вход в ЛК (user_id=%s): HTTP %s при открытии CABINET", self.user_id, status)
                        return False

                    # Некоторым конфигурациям lk нужен ?login=no, оставляем как доп. шаг
                    status, body = await _lk_fetch(session, "GET", f"{CABINET}?login=no", read_body=False)
                    if status >= 400:
                        logging.warning("Вход в ЛК (user_id=%s): HTTP %s при открытии CABINET?login=no",
                                        self.user_id, status)
                        return False

                    status, text = await _lk_fetch(
                        session, "POST", AUTH,
                        data={"users": email, "parole": password},
                        headers={
                            "X-Requested-With": "XMLHttpRequest",
                            "Origin": "https://lk.sut.ru",
                        },
                    )
                    if status >= 400:
                        logging.warning("Вход в ЛК (user_id=%s): HTTP %s при POST AUTH. Тело: %s",
                                        self.user_id, status, text[:500])
                        return False

                    # Обрезаем пробелы и переносы строк, так как сервер может возвращать '\n1' вместо '1'
                    text_clean = (text or "").strip()
                    if text_clean == "1":
                        status, body = await _lk_fetch(session, "GET", f"{CABINET}?login=yes", read_body=False)
                        if status >= 400:
                            logging.warning("Вход в ЛК (user_id=%s): HTTP %s при открытии CABINET?login=yes",
                                            self.user_id, status)
                            return False
                        self._refresh_cookies_view()
                        logging.info("Вход в ЛК (user_id=%s): успешно", self.user_id)
                        return True

                    # НЕ обновляем self.cookies здесь: анонимные GET на CABINET/
                    # CABINET?login=no уже положили PHPSESSID в cookie_jar ДО AUTH
                    # POST, так что _refresh_cookies_view() сделала бы self.cookies
                    # truthy несмотря на провалившийся логин — вызывающие, которые
                    # проверяют cookies вместо возврата login(), решили бы, что
                    # сессия рабочая (см. lk_messages.get_message_api).
                    logging.warning("Вход в ЛК (user_id=%s) отклонён: ответ сервера %r",
                                    self.user_id, text_clean)
                    self.login_refused = True
                    return False
        except Exception as e:
            log_lk_failure("Вход в ЛК (user_id=%s) не удался", self.user_id, error=e)
            return False

    async def get_timetable(self, week_number: int = False, *, week_offset: int = False):
        """
        Переопределяем BonchAPI.get_timetable: базовая реализация считает
        desired_week = current_week + week_offset + self._first_week — для
        личного расписания это уводит на несуществующую неделю на месяцы
        вперёд (напр. week_offset=1 при current_week=1 и _first_week=23 даёт
        неделю 25, хотя реальная «следующая» — простое current_week+1=2).
        week= в raspisanie.php — последовательная нумерация в рамках личного
        расписания текущего семестра, никак не связанная с _first_week
        (это поле нужно другим сценариям bonchapi, не постраничной
        навигации «вперёд/назад» по личному расписанию). Регрессия не была
        заметна раньше: пока прокси в ЛК был мёртв, запрос падал сетевой
        ошибкой ещё до того, как это могло проявиться.
        """
        if not week_offset:
            return await parser.get_my_lessons(await self.get_raw_timetable(week_number))
        current_week = await parser.get_week(await self.get_raw_timetable(week_number))
        desired_week = current_week + week_offset
        return await parser.get_my_lessons(await self.get_raw_timetable(desired_week))

    async def get_raw_timetable(self, week_number: int = False) -> str:
        """
        Получает HTML страницы raspisanie.php из lk.sut.ru.
        week_number — номер недели для навигации; без него берётся текущая.
        Запрос к ЛК идёт через прокси (trust_env=True подхватывает HTTP(S)_PROXY из env).
        """
        URL = "https://lk.sut.ru/cabinet/project/cabinet/forms/raspisanie.php"
        if week_number:
            URL += f"?week={week_number}"
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "https://lk.sut.ru/cabinet/",
            "Connection": "keep-alive",
        }

        timeout_cfg = aiohttp.ClientTimeout(total=40)

        # Небольшой кэш для текущей недели, чтобы напоминание "за 10 минут" и клик
        # не дёргали страницу слишком часто. Для конкретной недели кэш не используем.
        use_cache = not week_number
        if use_cache and self._raw_timetable_cache_html is not None and self._raw_timetable_cache_ts is not None:
            if (time_module.time() - self._raw_timetable_cache_ts) < 30:
                return self._raw_timetable_cache_html

        async with get_lk_semaphore():
            async with aiohttp.ClientSession(
                timeout=timeout_cfg,
                headers=headers,
                trust_env=True,
                cookie_jar=self.cookie_jar,
                connector=aiohttp.TCPConnector(force_close=True),
            ) as session:
                status, text = await _lk_fetch(session, "GET", URL)
                if status == 403:
                    # Оставляем текст как есть (он будет задемплен выше по стеку),
                    # но логируем маленький кусок для быстрого понимания.
                    logging.error("403 Forbidden при получении raspisanie.php. Первые 200 символов: %s", (text or "")[:200])
                if status >= 400:
                    # Страница ошибки (502 от прокси и т.п.) — не расписание: раньше её
                    # кэшировали, gate читал в ней «пары нет» и молча пропускал клик.
                    raise LKUnavailable(f"ЛК ответил {status} на raspisanie.php")
                # ЛК иногда возвращает короткое сообщение вместо HTML при протухшей сессии.
                # Бросаем здесь же (а не отдаём текст ошибки как есть) — единая точка для
                # ВСЕХ вызывающих (get_timetable, get_current_lesson_details,
                # click_start_lesson...). Раньше это решал каждый вызывающий сам, и
                # get_current_lesson_details тихо парсил ERR_MSG как «пары сегодня нет»
                # (искал <table>, не находил, отдавал None) — истёкшая сессия была
                # неотличима от легитимного отсутствия пары, и переавторизация никогда
                # не запускалась (регрессия хотфикса 5f2bfba, gate дергает именно этот
                # путь раньше click_start_lesson).
                # DEBUG, не WARNING: SessionExpired и так попадёт в лог у вызывающего —
                # одной строкой; на мёртвой сессии gate ходит сюда каждую минуту пары.
                if (text or "").strip() == ERR_MSG:
                    logging.debug("ЛК вернул ERR_MSG вместо расписания — похоже, сессия истекла.")
                    raise SessionExpired("Session expired - ERR_MSG from LK. Need to re-authenticate.")
                # Второй сигнал протухшей сессии — редирект на login=no. Тот же
                # аргумент, что и для ERR_MSG выше: раньше это проверял только
                # click_start_lesson, а get_current_lesson_details/
                # get_upcoming_start_lesson_details тихо не находили <table> в
                # этом HTML и отдавали None — неотличимо от «пары сегодня нет».
                if "login=no" in (text or ""):
                    logging.debug("ЛК вернул редирект на login=no — сессия истекла.")
                    raise SessionExpired("Session expired - redirect to login=no. Need to re-authenticate.")
                self._refresh_cookies_view()
                if use_cache:
                    self._raw_timetable_cache_html = text
                    self._raw_timetable_cache_ts = time_module.time()
                return text

    def _parse_today_start_lesson_details(
        self, timetable_html: str, today_date_str: str, target_pair_number: int
    ) -> Optional[dict]:
        """
        Парсит raspisanie.php и ищет "Начать занятие" для сегодняшнего дня и заданной пары (1..7).
        today_date_str формат: 'DD.MM.YYYY' из ЛК.
        """
        if not timetable_html:
            return None

        soup = BeautifulSoup(timetable_html, "html.parser")

        table = soup.find("table", class_="simple-little-table")
        if not table:
            return None

        current_day = None
        # Пробуем распарсить все tr из tbody
        tbody = table.find("tbody")
        if not tbody:
            return None

        for tr in tbody.find_all("tr"):
            tds = tr.find_all("td")
            if not tds:
                continue

            # Заголовок дня: td[colspan=6] + <b>День</b> + <small><br/>DD.MM.YYYY</small>
            if len(tds) == 1 and tds[0].has_attr("colspan") and "6" in str(tds[0].get("colspan")):
                day_text = tds[0].get_text(" ", strip=True)
                m = re.search(r"(\d{2}\.\d{2}\.\d{4})", day_text)
                current_day = m.group(1) if m else None
                continue

            # Строка занятия обычно имеет несколько td
            if current_day != today_date_str:
                continue

            # В примере: [0]=пара, [1]=предмет, [2]=пусто/тип, [3]=кабинет, [4]=преподаватель, [5]=ссылки + кнопка
            if len(tds) < 6:
                continue

            pair_cell_text = tds[0].get_text(" ", strip=True)
            # Пример: "3 (13:00-14:35)"
            m_pair = re.search(r"(\d+)\s*\(", pair_cell_text)
            if not m_pair:
                continue
            pair_number = int(m_pair.group(1))
            if pair_number != target_pair_number:
                continue

            # Ищем "Начать занятие" (open_zan) внутри последней ячейки.
            # Для напоминаний нам кнопка может НЕ быть видна ещё (препод/время),
            # поэтому не возвращаем None, если ссылки нет.
            rasp = None
            week_param = None
            start_a = None
            last_td = tds[-1]
            for a in last_td.find_all("a"):
                a_text = a.get_text(" ", strip=True)
                onclick = a.get("onclick", "") or ""
                if "Начать занятие" in a_text and "open_zan" in onclick:
                    start_a = a
                    break
            if start_a:
                m_onclick = re.search(
                    r"open_zan\(\s*(\d+)\s*,\s*(\d+)\s*\)",
                    start_a.get("onclick", "") or "",
                )
                if m_onclick:
                    rasp = m_onclick.group(1)
                    week_param = m_onclick.group(2)

            # Предмет/кабинет
            subject = None
            b_tag = tds[1].find("b")
            if b_tag:
                subject = b_tag.get_text(" ", strip=True)
            else:
                subject = tds[1].get_text(" ", strip=True)

            room = tds[3].get_text(" ", strip=True) if len(tds) > 3 else None
            teacher = tds[4].get_text(" ", strip=True) if len(tds) > 4 else None

            return {
                "pair_number": pair_number,
                "subject": subject,
                "room": room,
                "teacher": teacher,
                "rasp": rasp,
                "week_param": week_param,
            }

        return None

    async def get_upcoming_start_lesson_details(
        self, now_dt: datetime, target_pair_index: int, window_minutes: int = 15
    ) -> Optional[dict]:
        """
        Возвращает детали пары (pair_number/room/subject) если:
        - до начала пары осталось <= window_minutes
        - и в raspisanie.php для сегодняшнего дня есть "Начать занятие" именно этой пары.
        target_pair_index: 0..6 (как в lesson_intervals)
        """
        start_time, end_time = LESSON_INTERVALS[target_pair_index]
        start_dt = datetime.combine(now_dt.date(), start_time, tzinfo=now_dt.tzinfo)
        delta_min = (start_dt - now_dt).total_seconds() / 60.0
        if delta_min < 0 or delta_min > window_minutes:
            return None

        today_date_str = now_dt.strftime("%d.%m.%Y")
        target_pair_number = target_pair_index + 1

        html_text = await self.get_raw_timetable()
        return self._parse_today_start_lesson_details(html_text, today_date_str, target_pair_number)

    async def get_current_lesson_details(
        self, now_dt: datetime, target_pair_index: int
    ) -> Optional[dict]:
        """
        Возвращает детали пары (pair_number/room/subject/teacher) для указанной пары (0..6)
        без проверок по времени (только парсинг строки в raspisanie.php).
        """
        today_date_str = now_dt.strftime("%d.%m.%Y")
        target_pair_number = target_pair_index + 1
        html_text = await self.get_raw_timetable()
        return self._parse_today_start_lesson_details(html_text, today_date_str, target_pair_number)

    def last_known_lesson_details(self, now_dt: datetime, target_pair_index: int) -> dict | bool | None:
        """
        Есть ли сегодня пара target_pair_index (0..6) — по последней удачно
        загруженной странице текущей недели, без запроса в ЛК (ЛК не отвечает):
        - dict деталей, как у get_current_lesson_details, — пара есть;
        - False — страница покрывает сегодня, но этой пары на ней нет;
        - None — неизвестно: страницы нет или в ней нет сегодняшней даты.
        """
        html_text = self._raw_timetable_cache_html
        today_date_str = now_dt.strftime("%d.%m.%Y")
        if not html_text or today_date_str not in html_text:
            return None
        details = self._parse_today_start_lesson_details(html_text, today_date_str, target_pair_index + 1)
        return details or False

    def _extract_lesson_ids_fallback(self, timetable_html: str) -> tuple[str, ...]:
        """Запасной поиск lesson_id по id='knopXXXX' (см. parsers.extract_lesson_ids_fallback)."""
        return parsers.extract_lesson_ids_fallback(timetable_html)

    async def click_start_lesson(self, user_id=None) -> int:
        URL = "https://lk.sut.ru/cabinet/project/cabinet/forms/raspisanie.php"

        # ERR_MSG и login=no (сессия протухла) теперь ловит и бросает сам
        # get_raw_timetable — единая точка для всех вызывающих, см. его комментарий.
        timetable = await self.get_raw_timetable()

        # Отдельный кейс: в ЛК нет назначенной группы -> расписания и кнопок не будет
        if "Ваша группа не определена" in (timetable or ""):
            raise ValueError("LK group not defined - cannot auto-click")

        # Номер недели — для логов; week_param — для POST (open=1&rasp=...&week=...)
        week_number = self._get_week_safe(timetable)
        week_param = self._get_week_param_safe(timetable)

        # Здоровье парсера: на валидной странице расписания week_param есть всегда
        # (сессионные/групповые кейсы отсеяны выше). Отсутствие = вёрстка ЛК
        # изменилась — фиксируем сбой; при всплеске придёт алерт админам.
        if not week_param:
            await _note_parser_failure(user_id)

        # Самый надежный набор кандидатов: только реальные кнопки "Начать занятие"
        lesson_ids = self._extract_start_lesson_ids(timetable)

        # Fallback: если на странице нет "Начать занятие" (например, рано), пробуем старые варианты
        if not lesson_ids:
            parsed_ids = await parser.get_lesson_id(timetable)
            lesson_ids = tuple(parsed_ids or ())
            if not lesson_ids:
                lesson_ids = self._extract_lesson_ids_fallback(timetable)

        logging.debug(
            "Неделя №%s (week_param=%s), найдено %s кандидат(ов) для клика: %s",
            week_number,
            week_param,
            len(lesson_ids),
            lesson_ids,
        )

        if not lesson_ids:
            # Сохраняем HTML для анализа: сайт мог поменять верстку.
            dump_path = save_debug_dump("no_candidates", timetable or "")
            if dump_path:
                logging.warning("Не найдено кандидатов для клика. HTML сохранен в %s", dump_path)
            else:
                logging.warning("Не найдено кандидатов для клика (debug-дамп не сохранён)")
            return 0

        if not week_param:
            # Без week_param клики не сработают (сервер ждёт внутренний индекс showweek(...))
            dump_path = save_debug_dump("no_week_param", timetable or "")
            if dump_path:
                logging.error("Не удалось извлечь week_param. HTML сохранен в %s", dump_path)
            else:
                logging.error("Не удалось извлечь week_param (debug-дамп не сохранён)")
            return 0

        clicked = 0
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": URL,
        }
        async with get_lk_semaphore():
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(40),
                headers=headers,
                trust_env=True,
                cookie_jar=self.cookie_jar,
                connector=aiohttp.TCPConnector(force_close=True),
            ) as session:
                for lesson_id in lesson_ids:
                    data = {"open": 1, "rasp": lesson_id, "week": week_param}
                    status, text = await _lk_fetch(session, "POST", URL, data=data)

                    # Проверяем ответ на ошибку авторизации
                    if text and ("login=no" in text or "index.php?login=no" in text):
                        raise ValueError(
                            "Session expired during lesson click - redirect to login=no. Need to re-authenticate."
                        )

                    if status == 200:
                        clicked += 1

                    logging.debug(
                        "Ответ на клик урока %s: статус %s, первые 200 символов: %s",
                        lesson_id,
                        status,
                        text[:200],
                    )

        self._refresh_cookies_view()
        return clicked

    async def get_messages_page(self, page: int = 1) -> dict:
        """
        Загружает ОДНУ страницу входящих сообщений ЛК (~20 шт).
        Возвращает {'messages': [...], 'total_pages': int}.

        Постраничная загрузка нужна для ленивой подгрузки в боте: страница 1
        отдаётся сразу, остальные — по мере листания. Мёртвая сессия —
        SessionExpired (повторный вход: lk_messages.fresh_call).
        """
        BASE_URL = 'https://lk.sut.ru/cabinet/project/cabinet/forms/message.php'
        empty = {'messages': [], 'total_pages': 1}

        headers = {
            **BROWSER_HEADERS,
            'Accept-Encoding': 'gzip, deflate, br',
            'Referer': 'https://lk.sut.ru/cabinet/',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        }
        page = max(1, page)
        page_url = f'{BASE_URL}?type=in' if page == 1 else f'{BASE_URL}?page={page}&type=in'

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(40), trust_env=True, headers=BROWSER_HEADERS, connector=aiohttp.TCPConnector(force_close=True)) as session:
                # Прогрев сессии — только для первой страницы (необязательный шаг).
                if page == 1:
                    try:
                        async with session.get('https://lk.sut.ru/cabinet/', cookies=self.cookies, headers=headers) as cab_response:
                            cab_response.raise_for_status()
                    except Exception as e:
                        logging.debug("Инициализация кабинета пропущена: %s", e)

                # Запрос страницы — через _lk_fetch: разовый сетевой сбой
                # повторяется, а не превращается в ложное «нет сообщений».
                status, text = await _lk_fetch(
                    session, "GET", page_url, cookies=self.cookies, headers=headers)

            if status >= 400:
                logging.warning("HTTP %s на странице %s сообщений", status, page)
                return empty

            if 'ERRNO:' in text or 'Undefined index' in text:
                logging.warning("Ошибка PHP на странице %s сообщений", page)
                return empty

            messages = parsers.parse_message_rows(text)
            # Без живой сессии ЛК отдаёт вместо страницы ERR_MSG или короткий
            # <script> с редиректом на login=no — раньше это читалось как пустой
            # ящик. Смотрим только страницу без писем: письма видны лишь в живой
            # сессии, а тема письма может сама содержать ссылку с login=no.
            if not messages and ("login=no" in text or text.strip() == ERR_MSG):
                raise SessionExpired(f"Session expired - message.php (страница {page}): ERR_MSG/login=no")
            total_pages = parsers.parse_total_message_pages(text)
            logging.debug("Страница %s сообщений: %s шт (всего страниц: %s)", page, len(messages), total_pages)
            return {'messages': messages, 'total_pages': total_pages}
        except SessionExpired:
            raise
        except Exception as e:
            log_lk_failure('Ошибка при получении страницы %s сообщений', page, error=e)
            return empty

    async def get_group_files_page(self, page: int = 1) -> str:
        """
        HTML одной страницы «Файлов группы» ЛК (20 записей, новые сверху;
        разбор — parsers.parse_group_files / parse_total_group_files_pages).

        HTTP >= 400 — LKUnavailable. Мёртвая сессия, как и у message.php,
        отдаёт вместо списка ERR_MSG или <script> с редиректом на login=no —
        SessionExpired (повторный вход: lk_messages.fresh_call).
        """
        page_url = GROUP_FILES_URL if page <= 1 else f'{GROUP_FILES_URL}?page={page}'
        headers = {**BROWSER_HEADERS, 'Referer': 'https://lk.sut.ru/cabinet/'}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(40), trust_env=True, headers=BROWSER_HEADERS, connector=aiohttp.TCPConnector(force_close=True)) as session:
            status, text = await _lk_fetch(session, "GET", page_url, cookies=self.cookies, headers=headers)
        if status >= 400:
            raise LKUnavailable(f"ЛК ответил {status} на files_group_pr.php (страница {page})")
        # Как у message.php: заглушку ищем только на странице без записей —
        # тема или текст записи сами могут содержать ссылку с login=no.
        if not parsers.parse_group_files(text) and ("login=no" in text or text.strip() == ERR_MSG):
            raise SessionExpired(f"Session expired - files_group_pr.php (страница {page}): ERR_MSG/login=no")
        return text

    async def download_lk_file(self, url: str) -> bytes:
        """
        Скачивает файл ЛК по ссылке из списка (вложение письма или записи
        «Файлов группы»). Письмо при этом не открывается — прочитанным в ЛК
        оно не становится.

        Файл идёт кусками по LK_FILE_PIECE_BYTES (почему — там же), каждый
        кусок — отдельное соединение. Читает не больше LK_FILE_MAX_BYTES,
        файл больше — FileTooLarge; HTTP >= 400 — LKUnavailable; заглушка
        мёртвой сессии вместо файла — SessionExpired. Без _lk_fetch: тот
        читает тело целиком и как текст.
        """
        # sock_read ловит зависший кусок, total — потолок для ЛК, отдавшего
        # файл целиком.
        timeout = aiohttp.ClientTimeout(total=300, sock_read=20)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True, headers=BROWSER_HEADERS, connector=aiohttp.TCPConnector(force_close=True)) as session:
            data, total = await self._lk_file_piece(session, url, 0)
            if total is not None:
                if total > LK_FILE_MAX_BYTES:
                    raise FileTooLarge(f"{total} байт: {url}")
                starts = range(len(data), total, LK_FILE_PIECE_BYTES)
                for i in range(0, len(starts), LK_FILE_PIECES_AT_ONCE):
                    batch = starts[i:i + LK_FILE_PIECES_AT_ONCE]
                    pieces = await asyncio.gather(*(self._lk_file_piece(session, url, s) for s in batch))
                    for start, (piece, _) in zip(batch, pieces):
                        if len(piece) != min(LK_FILE_PIECE_BYTES, total - start):
                            raise LKUnavailable(f"ЛК прислал {len(piece)} байт вместо куска с {start}: {url}")
                        data += piece
        if any(marker in data for marker in _SESSION_STUB_MARKERS):
            raise SessionExpired(f"Session expired - файл ЛК {url}: ERR_MSG/login=no")
        return bytes(data)

    async def _lk_file_piece(self, session, url: str, start: int) -> tuple[bytearray, Optional[int]]:
        """
        Кусок файла ЛК с байта start и размер всего файла. ЛК, не понявший
        Range, отдаёт файл целиком (200) — тогда размер None. Зависший кусок
        запрашивается заново, всего до LK_FILE_PIECE_TRIES раз.
        """
        headers = {**BROWSER_HEADERS, 'Referer': 'https://lk.sut.ru/cabinet/',
                   'Range': f'bytes={start}-{start + LK_FILE_PIECE_BYTES - 1}'}
        for attempt in range(1, LK_FILE_PIECE_TRIES + 1):
            try:
                async with session.get(url, cookies=self.cookies, headers=headers, proxy=None) as response:
                    if response.status >= 400:
                        raise LKUnavailable(f"ЛК ответил {response.status} на файл {url}")
                    if response.status != 206:
                        return await _read_whole_lk_file(response, url), None
                    total = int(response.headers.get('Content-Range', '').rpartition('/')[2])
                    return bytearray(await response.read()), total
            except (asyncio.TimeoutError, aiohttp.ClientError):
                if attempt == LK_FILE_PIECE_TRIES:
                    raise

    async def get_message(self, message_id: str) -> dict:
        """Получить конкретное сообщение ЛК по ID (клиент уже авторизован)."""
        URL = 'https://lk.sut.ru/cabinet/project/cabinet/forms/sendto2.php'

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(40), trust_env=True, headers=BROWSER_HEADERS, connector=aiohttp.TCPConnector(force_close=True)) as session:
                data = {
                    'id': message_id,
                    'prosmotr': ''
                }
                # Просмотр сообщения идемпотентен — _lk_fetch повторит запрос
                # при разовом сетевом сбое.
                status, text = await _lk_fetch(
                    session, "POST", URL, cookies=self.cookies, data=data)

            if status >= 400:
                logging.warning("HTTP %s при получении сообщения ЛК %s", status, message_id)
                return {}

            # Парсим JSON ответ
            try:
                message_data = json.loads(text)
                # Декодируем HTML сущности в текстовых полях
                if 'annotation' in message_data:
                    message_data['annotation'] = html.unescape(message_data['annotation'])
                if 'name' in message_data:
                    message_data['name'] = html.unescape(message_data['name'])
                return message_data
            except json.JSONDecodeError:
                # Без живой сессии sendto2.php отдаёт ERR_MSG (или редирект на
                # login=no) вместо JSON — раньше это открывалось как пустое
                # письмо. Только для не-JSON: в JSON письма login=no может
                # оказаться просто ссылкой в тексте.
                if "login=no" in text or text.strip() == ERR_MSG:
                    raise SessionExpired(f"Session expired - sendto2.php (письмо {message_id}): ERR_MSG/login=no") from None
                # Если это не JSON, пытаемся парсить HTML
                soup = BeautifulSoup(text, 'html.parser')
                message_data = {
                    'id': message_id,
                    'annotation': '',
                    'name': '',
                    'viddok': '',
                    'otvet': 0,
                    'idinfo': 0,
                    'files': '',
                    'sendto': message_id,
                    'otpr': 0,
                    'history': 0
                }

                # Пытаемся извлечь данные из HTML
                name_elem = soup.find('input', {'name': 'name'}) or soup.find('h2') or soup.find('h3')
                if name_elem:
                    message_data['name'] = name_elem.get('value', '') or name_elem.text.strip()

                annotation_elem = soup.find('textarea', {'name': 'annotation'}) or soup.find('div', class_='annotation')
                if annotation_elem:
                    message_data['annotation'] = annotation_elem.get('value', '') or annotation_elem.text.strip()

                return message_data
        except SessionExpired:
            raise
        except Exception as e:
            log_lk_failure('Ошибка при получении сообщения ЛК %s', message_id, error=e)
            return {}


# Реестр API-инстансов по user_id. Изменяемый словарь — мутируется на месте,
# никогда не переприсваивается. Внешний доступ строго через lk_client.apis.
apis = {}  # Словарь для хранения экземпляров BonchAPI

# Экземпляр TimetableBonchAPI для работы с расписанием без авторизации.
# Переприсваивается лениво в get_timetable_api — внешний доступ строго
# через lk_client.timetable_api.
timetable_api = None  # Будет инициализирован при первом использовании


def _prune_debug_dumps(dump_dir: Path) -> None:
    """Оставляет в debug_dumps/ только N последних .html-файлов (DEBUG_DUMPS_KEEP)."""
    try:
        keep = max(1, int(os.getenv("DEBUG_DUMPS_KEEP", "30")))
    except ValueError:
        keep = 30
    try:
        dumps = sorted(
            dump_dir.glob("*.html"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in dumps[keep:]:
            stale.unlink(missing_ok=True)
    except Exception:
        logging.warning("Не удалось почистить старые debug-дампы", exc_info=True)


def save_debug_dump(prefix: str, content: str) -> Optional[Path]:
    """
    Сохраняет HTML-дамп в debug_dumps/ для отладки парсеров.
    Управляется через .env (по умолчанию ВЫКЛ — opt-in):
      DEBUG_DUMPS=1        — включить дампы;
      DEBUG_DUMPS_KEEP=30  — сколько последних файлов хранить.
    Возвращает путь к файлу либо None (дампы отключены / ошибка записи).
    """
    if os.getenv("DEBUG_DUMPS", "0").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    try:
        dump_dir = Path("debug_dumps")
        dump_dir.mkdir(exist_ok=True)
        ts = datetime.now(pytz.timezone("Europe/Moscow")).strftime("%Y%m%d_%H%M%S_%f")
        dump_path = dump_dir / f"{prefix}_{ts}.html"
        dump_path.write_text(content or "", encoding="utf-8")
        _prune_debug_dumps(dump_dir)
        return dump_path
    except Exception:
        logging.warning("Не удалось сохранить debug-дамп '%s'", prefix, exc_info=True)
        return None


async def get_timetable_api():
    """
    Получает или создает экземпляр BonchAPI для работы с расписанием без авторизации.
    Инициализирует API и загружает список групп, как в CLI версии.
    """
    global timetable_api
    if timetable_api is None:
        # Автоопределённый (из личного расписания ЛК) > ручной .env override >
        # захардкоженный fallback — см. timetable_cache.get_first_day().
        first_day = timetable_cache.get_first_day()
        timetable_api = TimetableBonchAPI(first_day=first_day)
        # Как в CLI версии: сначала загружаем schet и группы
        await timetable_api.get_schet()
        await timetable_api.get_groups()
        logging.info(f"Инициализирован TimetableBonchAPI с {len(timetable_api.groups_id)} группами")
    return timetable_api
