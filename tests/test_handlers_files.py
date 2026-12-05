"""Тесты браузера «📁 Файлы группы» (handlers/messages/files.py).

Сеть замокана, как у входящих: lk_messages.get_message_api отдаёт фейковый
клиент ЛК, первая страница — фикстура group_files.html (3 записи, 3 страницы).
Telegram — фейковые message/callback и messages_service.bot; паузы между
отправками записываются, а не ждутся.
"""
import asyncio
from types import SimpleNamespace

import pytest

from satanbonchbot import lk_client
from satanbonchbot import lk_messages
from satanbonchbot import messages_service
from satanbonchbot.handlers.messages.files import cmd_files, handle_group_files_callback

PAGE_2_ITEM_ID = 4000999


def _page_2():
    """Вторая страница: одна запись по вёрстке ЛК."""
    return (
        f'<table><tr id="tr_{PAGE_2_ITEM_ID}"><td>21</td><td>Кузнецов Олег Игоревич</td>'
        f'<td>01-11-2026 <small>08:00:00</small></td><td>Высшая математика</td><td>-</td>'
        f'<td><a href="https://lk.sut.ru/cabinet/ini/subconto/sendto/101/{PAGE_2_ITEM_ID}/f">Билеты.pdf</a></td>'
        f'<td></td><td>Ответить</td></tr></table>'
    )


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})

    async def send_document(self, chat_id, document, **kwargs):
        self.sent.append({"chat_id": chat_id, "filename": document.filename, **kwargs})


class _FakeApi:
    def __init__(self, pages):
        self.pages = pages
        self.requested_pages = []

    async def get_group_files_page(self, page=1):
        self.requested_pages.append(page)
        result = self.pages[page]
        if isinstance(result, BaseException):
            raise result
        return result

    async def download_lk_file(self, url):
        return b"file-bytes"


class _FakeMessage:
    def __init__(self, user_id=1):
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=user_id)
        self.answers = []
        self.edits = []
        self.replies = []
        self.deleted = False

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})
        reply = _FakeMessage(user_id=self.from_user.id)
        self.replies.append(reply)
        return reply

    async def edit_text(self, text, **kwargs):
        self.edits.append({"text": text, **kwargs})

    async def delete(self):
        self.deleted = True


class _FakeCallback:
    def __init__(self, data, user_id=1):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = _FakeMessage(user_id=user_id)
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append({"text": text, **kwargs})


@pytest.fixture
def env(monkeypatch, load_fixture):
    """Фейковые bot и клиент ЛК; group_files_states изолирован."""
    state = SimpleNamespace(bot=_FakeBot(), api=_FakeApi({1: load_fixture("group_files.html"), 2: _page_2()}))

    async def fake_get_message_api(user_id):
        return state.api

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(messages_service, "bot", state.bot)
    monkeypatch.setattr(messages_service, "group_files_states", {})
    monkeypatch.setattr(messages_service, "asyncio", SimpleNamespace(sleep=no_sleep))
    monkeypatch.setattr(lk_messages, "get_message_api", fake_get_message_api)
    return state


def _buttons(sent):
    return {b.text: b.callback_data for row in sent["reply_markup"].inline_keyboard for b in row}


def _open(env):
    asyncio.run(cmd_files(_FakeMessage()))
    env.bot.sent.clear()


# --- /files и кнопка меню ------------------------------------------------------

def test_cmd_files_shows_first_item_with_files_and_buttons(env):
    msg = _FakeMessage()

    asyncio.run(cmd_files(msg))

    assert env.api.requested_pages == [1]
    assert msg.replies[0].deleted  # статус «⏳ Загружаю…» убран
    shown = env.bot.sent[0]
    assert shown["parse_mode"] == "HTML"
    text = shown["text"]
    assert "1 из ≈9" in text  # 3 записи на странице × 3 страницы
    assert "Петров Пётр Петрович" in text
    assert "23.11.2026 17:09" in text
    assert "Основы схемотехники. Методичка к лабораторной" in text
    assert "Методичка к лабораторной №3 во вложении." in text
    assert "Методичка_к_лабораторной_3.pdf" in text and "Пример отчёта.docx" in text
    assert _buttons(shown) == {
        "Вперёд ▶️": "gf_next_0",
        "📥 Скачать файлы": "gf_dl_5000203",
        "🔄 Обновить": "gf_refresh",
    }


def test_cmd_files_without_lk_client_prompts_login(env):
    env.api = None
    msg = _FakeMessage()

    asyncio.run(cmd_files(msg))

    assert any("/login" in e["text"] for e in msg.replies[0].edits)
    assert env.bot.sent == []


def test_cmd_files_empty_list(env):
    env.api = _FakeApi({1: "<table></table>"})
    msg = _FakeMessage()

    asyncio.run(cmd_files(msg))

    assert any("ничего нет" in e["text"] for e in msg.replies[0].edits)


def test_cmd_files_lk_unavailable_reports_error(env):
    env.api = _FakeApi({1: lk_client.LKUnavailable("ЛК ответил 502")})
    msg = _FakeMessage()

    asyncio.run(cmd_files(msg))

    assert any("Не удалось загрузить" in a["text"] for a in msg.answers)


def test_screen_escapes_html_from_lk(env):
    env.api = _FakeApi({1: _page_2().replace("Высшая математика", "Тема &lt;важно&gt; A&amp;B")})

    asyncio.run(cmd_files(_FakeMessage()))

    assert "Тема &lt;важно&gt; A&amp;B" in env.bot.sent[0]["text"]


# --- листание ------------------------------------------------------------------

def test_next_and_prev_within_loaded_page(env):
    _open(env)

    asyncio.run(handle_group_files_callback(_FakeCallback("gf_next_0")))
    assert "Защита информации" in env.bot.sent[-1]["text"]
    assert _buttons(env.bot.sent[-1])["◀️ Назад"] == "gf_prev_1"

    asyncio.run(handle_group_files_callback(_FakeCallback("gf_prev_1")))
    assert "Основы схемотехники" in env.bot.sent[-1]["text"]
    assert env.api.requested_pages == [1]  # без лишних запросов в ЛК


def test_next_past_loaded_page_lazy_loads_next_lk_page(env):
    _open(env)

    asyncio.run(handle_group_files_callback(_FakeCallback("gf_next_2")))

    assert env.api.requested_pages == [1, 2]
    state = messages_service.group_files_states[1]
    assert [i["id"] for i in state["items"]][-1] == PAGE_2_ITEM_ID
    assert state["loaded_pages"] == 2
    assert "Высшая математика" in env.bot.sent[-1]["text"]


def test_next_page_load_failure_does_not_mark_page_loaded(env):
    _open(env)
    env.api.pages[2] = "<table></table>"
    cb = _FakeCallback("gf_next_2")

    asyncio.run(handle_group_files_callback(cb))

    assert messages_service.group_files_states[1]["loaded_pages"] == 1
    assert cb.answers[-1]["show_alert"] is True
    assert env.bot.sent == []


def test_navigation_without_state_asks_to_reopen(env):
    cb = _FakeCallback("gf_next_0")

    asyncio.run(handle_group_files_callback(cb))

    assert "заново" in cb.answers[-1]["text"]
    assert env.bot.sent == []


# --- «📥 Скачать файлы» и «🔄 Обновить» ------------------------------------------

def test_download_sends_item_files_with_group_caption(env):
    _open(env)

    asyncio.run(handle_group_files_callback(_FakeCallback("gf_dl_5000203")))

    assert env.bot.sent == [
        {"chat_id": 1, "filename": "Методичка_к_лабораторной_3.pdf", "disable_notification": False,
         "caption": "📁 Основы схемотехники. Методичка к лабораторной\n👤 Петров Пётр Петрович · 23.11.2026"},
        {"chat_id": 1, "filename": "Пример отчёта.docx", "disable_notification": False,
         "caption": "📁 Основы схемотехники. Методичка к лабораторной\n👤 Петров Пётр Петрович · 23.11.2026"},
    ]


def test_download_with_lost_state_asks_to_reopen(env):
    cb = _FakeCallback("gf_dl_5000203")

    asyncio.run(handle_group_files_callback(cb))

    assert "заново" in cb.answers[-1]["text"]
    assert env.bot.sent == []


def test_refresh_reloads_first_page(env):
    _open(env)
    messages_service.group_files_states[1]["items"].pop(0)

    asyncio.run(handle_group_files_callback(_FakeCallback("gf_refresh")))

    assert env.api.requested_pages == [1, 1]
    assert len(messages_service.group_files_states[1]["items"]) == 3
    assert "1 из ≈9" in env.bot.sent[-1]["text"]
