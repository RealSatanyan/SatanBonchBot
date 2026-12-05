"""Тесты опроса «Файлов группы» ЛК: новые записи и их файлы приходят сами.

Сеть замокана: lk_messages.get_message_api отдаёт фейковый клиент ЛК. Его
страницы — HTML по настоящей вёрстке (разбирает настоящий парсер), а
скачивание отдаёт заданные байты или бросает заданное исключение. Telegram —
фейковый messages_service.bot; паузы (asyncio.sleep) записываются, а не ждутся.
"""
import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendDocument

from satanbonchbot import db
from satanbonchbot import lk_client
from satanbonchbot import lk_messages
from satanbonchbot import messages_service
from satanbonchbot.messages_service import check_new_group_files_for_user

SENDER = "Петров Пётр Петрович"


def _url(item_id, n=0):
    return f"https://lk.sut.ru/cabinet/ini/subconto/sendto/101/{item_id}/f{n}"


def _row(item_id, subject="Физика", files=("Задание.pdf",), text="Решить к пятнице", date="23-11-2026"):
    """Строка записи «Файлов группы» по вёрстке ЛК (8 <td>) + строка формы ответа."""
    links = "<br>".join(
        f'<a href="{_url(item_id, n)}" target="_blank">{name}</a>' for n, name in enumerate(files))
    return (
        f'<tr id="tr_{item_id}" onclick="tr_click({item_id});"><td>1</td><td>{SENDER}</td>'
        f'<td>{date} <small>17:09:33</small></td><td>{subject}</td><td>{text}</td>'
        f'<td>{links}</td><td></td><td>Ответить</td></tr>'
        f'<tr><td></td><td><div id="otvet_{item_id}"><textarea></textarea></div></td></tr>'
    )


def _page(rows, total_pages=1):
    pager = "".join(
        f"<a onclick=\"openpage('files_group_pr.php?page={n}')\"> {n} </a>" for n in range(2, total_pages + 1))
    return f"<html><body>{pager}<table>{''.join(rows)}</table></body></html>"


class _FakeBot:
    """Фейк aiogram Bot: сообщения и документы — в один список, по порядку отправки."""

    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})

    async def send_document(self, chat_id, document, **kwargs):
        self.sent.append({"chat_id": chat_id, "filename": document.filename, "data": document.data, **kwargs})


class _FakeApi:
    """Фейк клиента ЛК: pages — {номер: HTML}, downloads — {url: байты | исключение}."""

    def __init__(self, pages, downloads=None):
        self.pages = pages
        self.downloads = downloads or {}
        self.requested_pages = []
        self.downloaded = []

    async def get_group_files_page(self, page=1):
        self.requested_pages.append(page)
        return self.pages[page]

    async def download_lk_file(self, url):
        self.downloaded.append(url)
        result = self.downloads.get(url, b"file-bytes")
        if isinstance(result, BaseException):
            raise result
        return result


@pytest.fixture
def lk(monkeypatch, temp_db):
    """Пользователь 1 в БД, фейковые bot и клиент ЛК (env.api), записанные паузы."""
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (1, 'e', 'p')")
    temp_db.commit()
    env = SimpleNamespace(bot=_FakeBot(), api=None, sleeps=[])

    async def fake_get_message_api(user_id):
        return env.api

    async def fake_sleep(seconds):
        env.sleeps.append(seconds)

    monkeypatch.setattr(messages_service, "bot", env.bot)
    monkeypatch.setattr(messages_service, "_moscow_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(lk_messages, "get_message_api", fake_get_message_api)
    monkeypatch.setattr(messages_service, "asyncio", SimpleNamespace(sleep=fake_sleep))
    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", set())
    return env


def _texts(sent):
    return [s["text"] for s in sent if "text" in s]


# --- первый опрос: только точка отсчёта ----------------------------------------

def test_first_run_only_remembers_max_id_and_sends_nothing(lk):
    lk.api = _FakeApi({1: _page([_row(30), _row(20), _row(10)])})

    assert asyncio.run(check_new_group_files_for_user(1)) == 0

    assert lk.bot.sent == []
    assert lk.api.downloaded == []
    assert db.get_last_seen_group_file_id(1) == 30


# --- новые записи --------------------------------------------------------------

def test_new_items_sent_once_oldest_first_with_exact_texts_and_captions(lk):
    db.set_last_seen_group_file_id(1, 10)
    lk.api = _FakeApi({1: _page([
        _row(30, subject="Физика", files=("Задачи.pdf", "Ответы.pdf")),
        _row(20, subject="Защита информации", files=("Лаба.docx",), text="-"),
        _row(10),
    ])}, downloads={_url(30, 1): b"answers"})

    assert asyncio.run(check_new_group_files_for_user(1)) == 2

    assert lk.bot.sent == [
        {"chat_id": 1, "disable_notification": False,
         "text": f"📁 Новое в «Файлах группы»\n📚 Защита информации\n👤 {SENDER} · 23.11.2026 17:09"},
        {"chat_id": 1, "disable_notification": False, "filename": "Лаба.docx", "data": b"file-bytes",
         "caption": f"📁 Защита информации\n👤 {SENDER} · 23.11.2026"},
        {"chat_id": 1, "disable_notification": False,
         "text": f"📁 Новое в «Файлах группы»\n📚 Физика\n👤 {SENDER} · 23.11.2026 17:09\nРешить к пятнице"},
        {"chat_id": 1, "disable_notification": False, "filename": "Задачи.pdf", "data": b"file-bytes",
         "caption": f"📁 Физика\n👤 {SENDER} · 23.11.2026"},
        {"chat_id": 1, "disable_notification": False, "filename": "Ответы.pdf", "data": b"answers",
         "caption": f"📁 Физика\n👤 {SENDER} · 23.11.2026"},
    ]
    assert db.get_last_seen_group_file_id(1) == 30

    # Следующий опрос той же страницы — ничего нового.
    lk.bot.sent.clear()
    assert asyncio.run(check_new_group_files_for_user(1)) == 0
    assert lk.bot.sent == []


def test_pause_about_one_second_after_each_send(lk):
    """В один чат Telegram пропускает ~1 сообщение в секунду — между документами пауза."""
    db.set_last_seen_group_file_id(1, 10)
    lk.api = _FakeApi({1: _page([_row(20, files=("a.pdf", "b.pdf", "c.pdf"))])})

    asyncio.run(check_new_group_files_for_user(1))

    assert messages_service.SEND_PAUSE_SEC == 1
    assert len(lk.bot.sent) == 4
    assert lk.sleeps == [1, 1, 1, 1]


def test_teacher_text_comes_whole_and_only_telegrams_limit_clips_it(lk):
    """Преподы пишут в «Файлах группы» сами задания: бригады, даты, аудитории —
    обрезка на 600 знаках теряла конец. Режет только предел Telegram (4096)."""
    db.set_last_seen_group_file_id(1, 10)
    task = "05.11 а. 432/1 подготовить протокол. Работа 2, стр. 13: 1 бригада (Иванов, Петров).\n" * 9
    lk.api = _FakeApi({1: _page([_row(20, text=task), _row(21, text="а" * 5000)])})

    asyncio.run(check_new_group_files_for_user(1))

    whole, clipped = (m["text"] for m in lk.bot.sent if m.get("text", "").startswith("📁 Новое"))
    assert whole.endswith(task.strip())
    assert len(clipped) <= 4096 and clipped.endswith("…")


def test_at_most_ten_items_per_poll_then_more_in_lk_line(lk):
    db.set_last_seen_group_file_id(1, 100)
    lk.api = _FakeApi({1: _page([_row(i, subject=f"Тема {i}") for i in range(113, 100, -1)])})

    assert asyncio.run(check_new_group_files_for_user(1)) == 10

    headers = [t for t in _texts(lk.bot.sent) if t.startswith("📁 Новое")]
    assert [h.split("\n")[1] for h in headers] == [f"📚 Тема {i}" for i in range(101, 111)]
    assert _texts(lk.bot.sent)[-1] == "…и ещё 3 в ЛК"
    # Остальные три — «в ЛК»: следующий опрос их не пришлёт.
    assert db.get_last_seen_group_file_id(1) == 113


# --- сбои ----------------------------------------------------------------------

def test_failed_or_too_large_download_sends_fallback_line_and_goes_on(lk):
    db.set_last_seen_group_file_id(1, 10)
    lk.api = _FakeApi({1: _page([_row(20, files=("Видео.zip", "Методичка.pdf", "Битый.pdf"))])}, downloads={
        _url(20, 0): lk_client.FileTooLarge("60 МБ"),
        _url(20, 2): lk_client.LKUnavailable("ЛК ответил 502"),
    })

    asyncio.run(check_new_group_files_for_user(1))

    assert [s.get("filename") or s["text"] for s in lk.bot.sent[1:]] == [
        "📎 Видео.zip — не скачался, он в ЛК → «Файлы группы»",
        "Методичка.pdf",
        "📎 Битый.pdf — не скачался, он в ЛК → «Файлы группы»",
    ]
    assert db.get_last_seen_group_file_id(1) == 20


def test_telegram_retry_after_waits_and_retries_once(lk, monkeypatch):
    class _FloodOnceBot(_FakeBot):
        flooded = False

        async def send_document(self, chat_id, document, **kwargs):
            if not self.flooded:
                self.flooded = True
                raise TelegramRetryAfter(SendDocument(chat_id=chat_id, document="x"), "Flood", retry_after=7)
            await super().send_document(chat_id, document, **kwargs)

    bot = _FloodOnceBot()
    monkeypatch.setattr(messages_service, "bot", bot)
    db.set_last_seen_group_file_id(1, 10)
    lk.api = _FakeApi({1: _page([_row(20, files=("a.pdf",))])})

    asyncio.run(check_new_group_files_for_user(1))

    assert [s.get("filename") for s in bot.sent] == [None, "a.pdf"]
    assert 7 in lk.sleeps


def test_second_retry_after_gives_up_on_that_document_only(lk, monkeypatch):
    calls = []

    class _AlwaysFloodBot(_FakeBot):
        async def send_document(self, chat_id, document, **kwargs):
            calls.append(document.filename)
            if document.filename == "a.pdf":
                raise TelegramRetryAfter(SendDocument(chat_id=chat_id, document="x"), "Flood", retry_after=3)
            await super().send_document(chat_id, document, **kwargs)

    bot = _AlwaysFloodBot()
    monkeypatch.setattr(messages_service, "bot", bot)
    db.set_last_seen_group_file_id(1, 10)
    lk.api = _FakeApi({1: _page([_row(20, files=("a.pdf", "b.pdf"))])})

    asyncio.run(check_new_group_files_for_user(1))

    assert calls == ["a.pdf", "a.pdf", "b.pdf"]  # один повтор, дальше — следующий файл
    assert [s.get("filename") for s in bot.sent] == [None, "b.pdf"]


# --- разовая выгрузка архива (LK_FILES_BACKFILL_USERS) ----------------------------

def _three_pages():
    """Архив на 3 страницы: 21 запись, id 40…20, новые сверху."""
    return {
        1: _page([_row(i) for i in range(40, 32, -1)], total_pages=3),
        2: _page([_row(i) for i in range(32, 24, -1)], total_pages=3),
        3: _page([_row(i) for i in range(24, 19, -1)], total_pages=3),
    }


def test_backfill_for_listed_user_sends_all_pages_silently_then_stores_max(lk, monkeypatch):
    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", {1})
    lk.api = _FakeApi(_three_pages())

    assert asyncio.run(check_new_group_files_for_user(1)) == 21

    assert lk.api.requested_pages == [1, 2, 3]
    # Все записи, без предела в 10 и без «…и ещё», старые первыми.
    assert lk.api.downloaded == [_url(i) for i in range(20, 41)]
    assert not any(t.startswith("…и ещё") for t in _texts(lk.bot.sent))
    assert len(lk.bot.sent) == 42  # 21 сообщение + 21 документ
    assert all(s["disable_notification"] is True for s in lk.bot.sent)
    assert db.get_last_seen_group_file_id(1) == 40


def test_backfill_sends_only_this_semester(lk, monkeypatch):
    """06.12 архив начался с записи 2024 года: «это ж файл с самого начала
    учёбы». Разовая выгрузка — только текущий семестр."""
    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", {1})
    lk.api = _FakeApi({1: _page([_row(30, date="29-10-2026"), _row(25, date="01-09-2026"),
                                 _row(20, date="31-08-2026"), _row(10, date="06-10-2024")])})

    assert asyncio.run(check_new_group_files_for_user(1)) == 2

    assert lk.api.downloaded == [_url(25), _url(30)]  # старые первыми
    assert db.get_last_seen_group_file_id(1) == 30


def test_backfill_with_nothing_this_semester_still_sets_the_baseline(lk, monkeypatch):
    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", {1})
    lk.api = _FakeApi({1: _page([_row(20, date="31-08-2026"), _row(10, date="06-10-2024")])})

    assert asyncio.run(check_new_group_files_for_user(1)) == 0

    assert lk.bot.sent == []
    assert db.get_last_seen_group_file_id(1) == 20  # иначе архив грузился бы каждый опрос


def test_semester_starts():
    start = messages_service._semester_start
    assert start(date(2026, 12, 6)) == date(2026, 9, 1)
    assert start(date(2027, 1, 20)) == date(2026, 9, 1)  # январь — сессия осеннего семестра
    assert start(date(2027, 3, 1)) == date(2027, 2, 1)
    assert start(date(2026, 9, 1)) == date(2026, 9, 1)


def test_backfill_is_one_time(lk, monkeypatch):
    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", {1})
    lk.api = _FakeApi(_three_pages())
    asyncio.run(check_new_group_files_for_user(1))
    lk.bot.sent.clear()
    lk.api.requested_pages.clear()

    assert asyncio.run(check_new_group_files_for_user(1)) == 0

    assert lk.bot.sent == []
    assert lk.api.requested_pages == [1]  # дальше — обычный опрос первой страницы


def test_unlisted_user_gets_silent_first_run(lk, monkeypatch):
    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", {2})
    lk.api = _FakeApi(_three_pages())

    assert asyncio.run(check_new_group_files_for_user(1)) == 0

    assert lk.bot.sent == []
    assert lk.api.requested_pages == [1]
    assert db.get_last_seen_group_file_id(1) == 40


def test_backfill_page_failure_sends_nothing_and_retries_next_poll(lk, monkeypatch):
    """Страница архива не загрузилась — ничего не шлём и точку отсчёта не
    ставим: иначе записи с этой страницы пропали бы навсегда."""

    class _BrokenPageApi(_FakeApi):
        async def get_group_files_page(self, page=1):
            if page == 2:
                raise lk_client.LKUnavailable("ЛК ответил 502")
            return await super().get_group_files_page(page)

    monkeypatch.setattr(messages_service, "LK_FILES_BACKFILL_USERS", {1})
    lk.api = _BrokenPageApi(_three_pages())

    with pytest.raises(lk_client.LKUnavailable):
        asyncio.run(check_new_group_files_for_user(1))

    assert lk.bot.sent == []
    assert db.get_last_seen_group_file_id(1) is None


# --- тумблер и отсутствие клиента ------------------------------------------------

def test_messages_notifications_off_skips_lk_entirely(lk):
    db.set_notify_messages_enabled(1, False)
    lk.api = _FakeApi({1: _page([_row(30)])})

    assert asyncio.run(check_new_group_files_for_user(1)) == 0

    assert lk.api.requested_pages == []
    assert db.get_last_seen_group_file_id(1) is None


def test_no_lk_client_returns_zero_and_keeps_no_baseline(lk):
    lk.api = None

    assert asyncio.run(check_new_group_files_for_user(1)) == 0
    assert db.get_last_seen_group_file_id(1) is None


# --- фоновый цикл ----------------------------------------------------------------

def test_poll_loop_checks_group_files_in_own_try(monkeypatch, reset_registries):
    """Сбой опроса сообщений не отменяет опрос «Файлов группы» того же пользователя."""
    calls = []

    async def failing_messages_check(user_id):
        calls.append(("messages", user_id))
        raise RuntimeError("ЛК упал")

    async def group_files_check(user_id):
        calls.append(("files", user_id))
        return 0

    class _Stop(Exception):
        pass

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:  # первая пауза — интервал опроса, вторая — после пользователя
            raise _Stop

    monkeypatch.setattr(messages_service, "check_new_messages_for_user", failing_messages_check)
    monkeypatch.setattr(messages_service, "check_new_group_files_for_user", group_files_check)
    monkeypatch.setattr(messages_service, "asyncio", SimpleNamespace(sleep=fake_sleep))
    lk_client.apis[1] = object()

    with pytest.raises(_Stop):
        asyncio.run(messages_service.message_poll_loop())

    assert calls == [("messages", 1), ("files", 1)]


# --- подпись-контракт ------------------------------------------------------------

def test_caption_first_line_stays_one_line_when_lk_wraps_subject():
    """Шлюз владельца читает тему из первой строки подписи — перенос строки
    или лишние пробелы из вёрстки ЛК не должны её разрывать."""
    item = {"subject": "Основы\n   радиотехники", "sender": "Петров  Пётр\nПетрович", "date": "23.11.2026 17:09"}
    msg = {"title": "Пересдача\nэкзамена", "sender": "Деканат (каф. ИБ)", "date": "05.12.2026 10:00"}

    assert messages_service.group_file_caption(item) == "📁 Основы радиотехники\n👤 Петров Пётр Петрович · 23.11.2026"
    assert messages_service.message_file_caption(msg) == "✉️ Пересдача экзамена\n👤 Деканат · 05.12.2026"
