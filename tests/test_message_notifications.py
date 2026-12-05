"""Тесты уведомлений о новых сообщениях ЛК (задача C.2) и их вложений.

Сеть замокана: lk_messages.get_message_api подменяется фейком, не ходящим в ЛК.
Отправка в Telegram замокана фейковым messages_service.bot, паузы между
отправками — записываются, а не ждутся.
"""
import asyncio
from datetime import date
from types import SimpleNamespace

from satanbonchbot import lk_messages
from satanbonchbot import messages_service
from satanbonchbot.messages_service import  check_new_messages_for_user


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({'chat_id': chat_id, 'text': text})

    async def send_document(self, chat_id, document, **kwargs):
        self.sent.append({'chat_id': chat_id, 'filename': document.filename, **kwargs})


class _FakeApi:
    def __init__(self, messages, broken_urls=()):
        self._messages = messages
        self._broken_urls = set(broken_urls)

    async def get_messages_page(self, page=1):
        return {'messages': self._messages, 'total_pages': 1}

    async def download_lk_file(self, url):
        if url in self._broken_urls:
            raise ConnectionError("сеть недоступна")
        return b"file-bytes"


def _msg(msg_id, sender="Деканат", title="Тема"):
    return {'id': msg_id, 'sender': sender, 'title': title}


def _msg_with_files(msg_id, when, files, sender="Деканат (каф. ИБ)", title="Тема"):
    """Письмо от даты when («ДД.ММ.ГГГГ ЧЧ:ММ», как отдаёт парсер) с файлами files."""
    return {
        'id': msg_id, 'sender': sender, 'title': title, 'date': when,
        'files': [{'name': name, 'url': f"https://lk.sut.ru/cabinet/ini/subconto/sendto/101/{msg_id}/{n}"}
                  for n, name in enumerate(files)],
    }


def _patch(monkeypatch, messages, broken_urls=()):
    """Замокать get_message_api, bot и паузы; вернуть фейковый bot для проверок."""
    fake_bot = _FakeBot()
    monkeypatch.setattr(messages_service, "bot", fake_bot)

    async def fake_get_message_api(user_id):
        return _FakeApi(messages, broken_urls) if messages is not None else None

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(lk_messages, "get_message_api", fake_get_message_api)
    monkeypatch.setattr(messages_service, "asyncio", SimpleNamespace(sleep=no_sleep))
    monkeypatch.setattr(messages_service, "_moscow_today", lambda: date(2026, 12, 5))
    return fake_bot


def _add_user(temp_db, user_id):
    temp_db.execute(
        "INSERT INTO users (user_id, email, password) VALUES (?, 'e', 'p')", (user_id,)
    )
    temp_db.commit()


# --- первый опрос ------------------------------------------------------------

def test_first_poll_records_baseline_without_notifying(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    fake_bot = _patch(monkeypatch, [_msg("m3"), _msg("m2"), _msg("m1")])

    notified = asyncio.run(check_new_messages_for_user(1))

    assert notified == 0
    assert fake_bot.sent == []
    assert db.get_last_seen_message_id(1) == "m3"


# --- нет новых ---------------------------------------------------------------

def test_no_new_messages_does_not_notify(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m3")
    fake_bot = _patch(monkeypatch, [_msg("m3"), _msg("m2"), _msg("m1")])

    notified = asyncio.run(check_new_messages_for_user(1))

    assert notified == 0
    assert fake_bot.sent == []


# --- есть новые --------------------------------------------------------------

def test_new_messages_are_notified(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m1")
    fake_bot = _patch(monkeypatch, [_msg("m3"), _msg("m2"), _msg("m1")])

    notified = asyncio.run(check_new_messages_for_user(1))

    assert notified == 2
    assert len(fake_bot.sent) == 1
    assert "Новых сообщений в ЛК: 2" in fake_bot.sent[0]['text']
    assert db.get_last_seen_message_id(1) == "m3"


def test_last_seen_not_on_page_treats_all_as_new(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "very-old-id")
    _patch(monkeypatch, [_msg("m3"), _msg("m2"), _msg("m1")])

    notified = asyncio.run(check_new_messages_for_user(1))

    assert notified == 3


# --- крайние случаи ----------------------------------------------------------

def test_no_api_returns_zero(monkeypatch, temp_db):
    _add_user(temp_db, 1)
    fake_bot = _patch(monkeypatch, None)

    assert asyncio.run(check_new_messages_for_user(1)) == 0
    assert fake_bot.sent == []


def test_empty_inbox_returns_zero(monkeypatch, temp_db):
    _add_user(temp_db, 1)
    _patch(monkeypatch, [])

    assert asyncio.run(check_new_messages_for_user(1)) == 0


# --- мёртвая сессия ЛК -------------------------------------------------------

def test_expired_session_relogs_in_once_and_notifies_from_retry(monkeypatch, temp_db, reset_registries):
    """Регрессия: сессии ЛК неделями мертвы — get_message_api верил мёртвым
    кукам, а заглушку login=no разбирали как пустой ящик, и опрос молча
    рапортовал «новых нет». Теперь мёртвая страница — SessionExpired: ровно
    один повторный вход и уведомление по повтору."""
    from satanbonchbot import db, lk_client
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m1")
    fake_bot = _FakeBot()
    monkeypatch.setattr(messages_service, "bot", fake_bot)
    monkeypatch.setattr(lk_messages, "decrypt_password", lambda p: "plain-pw")
    monkeypatch.setattr(lk_messages, "_relogin_failed_at", {})

    class _DeadApi:
        cookies = "dead-cookie"  # куки есть — get_message_api им верит

        async def get_messages_page(self, page=1):
            raise lk_client.SessionExpired("Session expired - redirect to login=no")

    logins = []

    class _FreshApi(_FakeApi):
        def __init__(self):
            super().__init__([_msg("m3"), _msg("m2"), _msg("m1")])

        async def login(self, email, password):
            logins.append((email, password))
            return True

    lk_client.apis[1] = _DeadApi()
    monkeypatch.setattr(lk_client, "DebuggableBonchAPI", _FreshApi)

    notified = asyncio.run(check_new_messages_for_user(1))

    assert logins == [("e", "plain-pw")]
    assert notified == 2
    assert "Новых сообщений в ЛК: 2" in fake_bot.sent[0]['text']


# --- тумблер уведомлений о сообщениях (B.1) ----------------------------------

def test_messages_notifications_off_skips_poll_entirely(monkeypatch, temp_db):
    """Тумблер B.1 выключен — ЛК не опрашивается, пуша нет."""
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_notify_messages_enabled(1, False)
    db.set_last_seen_message_id(1, "m1")
    fake_bot = _patch(monkeypatch, [_msg("m3"), _msg("m2"), _msg("m1")])

    notified = asyncio.run(check_new_messages_for_user(1))

    assert notified == 0
    assert fake_bot.sent == []


# --- вложения новых писем --------------------------------------------------------

def test_new_message_files_sent_after_summary_only_for_last_three_days(monkeypatch, temp_db):
    """У вернувшихся после недель мёртвой сессии «новым» разом становится весь
    ящик — файлы шлём только из писем за последние 3 дня, старые первыми."""
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m1")
    fake_bot = _patch(monkeypatch, [
        _msg_with_files("m4", "05.12.2026 10:00", ["Пересдача.pdf"], title="Пересдача"),
        _msg_with_files("m3", "02.12.2026 09:00", ["Граница.pdf", "Приложение.docx"]),
        _msg_with_files("m2", "01.12.2026 23:59", ["Старый.pdf"]),
        _msg("m1"),
    ])

    notified = asyncio.run(check_new_messages_for_user(1))

    assert notified == 3
    assert "Новых сообщений в ЛК: 3" in fake_bot.sent[0]['text']  # сводка — первой
    docs = fake_bot.sent[1:]
    assert [d['filename'] for d in docs] == ["Граница.pdf", "Приложение.docx", "Пересдача.pdf"]
    assert docs[2]['caption'] == "✉️ Пересдача\n👤 Деканат · 05.12.2026"
    assert docs[0]['caption'] == "✉️ Тема\n👤 Деканат · 02.12.2026"


def test_new_message_files_capped_at_ten_per_poll(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m1")
    fake_bot = _patch(monkeypatch, [
        _msg_with_files("m2", "05.12.2026 10:00", [f"Файл{n}.pdf" for n in range(12)]),
        _msg("m1"),
    ])

    asyncio.run(check_new_messages_for_user(1))

    docs = [s for s in fake_bot.sent if 'filename' in s]
    assert [d['filename'] for d in docs] == [f"Файл{n}.pdf" for n in range(10)]
    assert fake_bot.sent[-1]['text'] == "…и ещё 2 в ЛК"


def test_new_message_file_download_failure_points_to_messages(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m1")
    broken = "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/m2/0"
    fake_bot = _patch(monkeypatch, [
        _msg_with_files("m2", "05.12.2026 10:00", ["Битый.pdf", "Целый.pdf"]),
        _msg("m1"),
    ], broken_urls=[broken])

    asyncio.run(check_new_messages_for_user(1))

    assert [s.get('filename') or s['text'] for s in fake_bot.sent[1:]] == [
        "📎 Битый.pdf — не скачался, он в ЛК → «Сообщения»",
        "Целый.pdf",
    ]


def test_first_poll_sends_no_message_files(monkeypatch, temp_db):
    from satanbonchbot import db
    _add_user(temp_db, 1)
    fake_bot = _patch(monkeypatch, [_msg_with_files("m2", "05.12.2026 10:00", ["Свежий.pdf"])])

    asyncio.run(check_new_messages_for_user(1))

    assert fake_bot.sent == []
    assert db.get_last_seen_message_id(1) == "m2"


# --- сводка о новых письмах: точный текст --------------------------------------

SUMMARY_7 = (
    "📨 Новых сообщений в ЛК: 7\n\n"
    "👤 Петров Пётр Петрович\n📋 Пересдача\n\n"
    f"👤 Деканат\n📋 {'Т' * 77}...\n\n"
    "👤 Деканат\n📋 Тема\n\n"
    "👤 Деканат\n📋 Тема\n\n"
    "👤 Деканат\n📋 Тема\n\n"
    "…и ещё 2\n\n"
    "Открой «✉️ Сообщения», чтобы прочитать."
)


def _seven_new_messages():
    """7 новых писем над последним виденным m1: хвост в скобках у отправителя,
    длинная тема — всё, что сводка обрезает."""
    return [
        _msg("m8", sender="Петров Пётр Петрович (каф. ИБ)", title="Пересдача"),
        _msg("m7", title="Т" * 90),
        *[_msg(f"m{n}") for n in range(6, 1, -1)],
        _msg("m1"),
    ]


def test_summary_text_is_exact(monkeypatch, temp_db):
    """Сводка — точный текст: для тех, кому не шлём полные тексты писем, она не меняется."""
    from satanbonchbot import db
    _add_user(temp_db, 1)
    db.set_last_seen_message_id(1, "m1")
    fake_bot = _patch(monkeypatch, _seven_new_messages())

    assert asyncio.run(check_new_messages_for_user(1)) == 7

    assert fake_bot.sent == [{'chat_id': 1, 'text': SUMMARY_7}]
