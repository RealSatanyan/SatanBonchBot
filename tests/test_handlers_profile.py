"""Тесты обработчиков профиля (handlers/profile.py, задача C.2 №7–8).

№7 — напоминания о парах (вкл/выкл, выбор минут), выход из ЛК.
№8 — тумблеры уведомлений бота B.1 (изменения расписания / сообщения ЛК).
БД — temp_db; реестры lk_client.apis / controllers — reset_registries.
"""
import asyncio
from types import SimpleNamespace

from satanbonchbot import db
from satanbonchbot import lk_client
from satanbonchbot import timetable_service
from satanbonchbot.handlers.profile import  (
    cb_notify_toggle,
    cb_notify_minutes,
    cb_logout,
    cb_subs_settings,
    cb_subs_toggle,
    cmd_group,
)


class FakeMessage:
    def __init__(self, user_id=1, text=None):
        self.text = text
        self.from_user = SimpleNamespace(id=user_id)
        self.answers = []
        self.edits = []

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})

    async def edit_text(self, text, **kwargs):
        self.edits.append({"text": text, **kwargs})

    async def edit_reply_markup(self, **kwargs):
        pass


class FakeCallbackQuery:
    def __init__(self, data="", user_id=1):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeMessage(user_id=user_id)
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


class FakeState:
    async def clear(self):
        pass


def _register(conn, user_id):
    conn.execute(
        "INSERT INTO users (user_id, email, password) VALUES (?, 'e', 'p')", (user_id,)
    )
    conn.commit()


# --- C.2 №7: напоминания о парах + выход -------------------------------------

def test_notify_toggle_flips_db_flag(temp_db):
    """Тумблер напоминаний о парах переключает notify_enabled в БД."""
    _register(temp_db, 1)
    assert db.get_notify_settings(1)[0] is True

    asyncio.run(cb_notify_toggle(FakeCallbackQuery(data="m:notify:toggle", user_id=1), FakeState()))

    assert db.get_notify_settings(1)[0] is False


def test_notify_minutes_sets_chosen_value(temp_db):
    _register(temp_db, 1)

    asyncio.run(cb_notify_minutes(FakeCallbackQuery(data="m:notify:min:15", user_id=1), FakeState()))

    assert db.get_notify_settings(1)[1] == 15


def test_logout_removes_user_and_session(temp_db, reset_registries):
    """Выход из ЛК удаляет пользователя из БД и из реестра API-сессий."""
    _register(temp_db, 1)
    lk_client.apis[1] = object()

    asyncio.run(cb_logout(FakeCallbackQuery(data="m:profile:logout", user_id=1), FakeState()))

    assert db.is_registered(1) is False
    assert 1 not in lk_client.apis


# --- C.2 №8: тумблеры уведомлений бота (B.1) ---------------------------------

def test_subs_settings_screen_opens(temp_db):
    _register(temp_db, 1)
    cb = FakeCallbackQuery(data="m:profile:subs", user_id=1)

    asyncio.run(cb_subs_settings(cb, FakeState()))

    assert any("Уведомления бота" in a["text"] for a in cb.message.answers)


def test_subs_toggle_schedule_flips_db_flag(temp_db):
    """Тумблер уведомлений об изменении расписания переключает флаг в БД."""
    _register(temp_db, 1)
    assert db.get_notify_schedule_enabled(1) is True

    asyncio.run(cb_subs_toggle(FakeCallbackQuery(data="m:subs:toggle:schedule", user_id=1), FakeState()))

    assert db.get_notify_schedule_enabled(1) is False
    assert db.get_notify_messages_enabled(1) is True  # второй тумблер не задет


def test_subs_toggle_messages_flips_db_flag(temp_db):
    """Тумблер уведомлений о новых сообщениях ЛК переключает флаг в БД."""
    _register(temp_db, 1)

    asyncio.run(cb_subs_toggle(FakeCallbackQuery(data="m:subs:toggle:messages", user_id=1), FakeState()))

    assert db.get_notify_messages_enabled(1) is False
    assert db.get_notify_schedule_enabled(1) is True


# --- /group: учебная группа вручную ------------------------------------------

def _register_with_group(conn, user_id, group, manual=0):
    conn.execute(
        "INSERT INTO users (user_id, email, password, group_name, group_manual) VALUES (?, 'e', 'p', ?, ?)",
        (user_id, group, manual),
    )
    conn.commit()


def _group_reply(text, user_id=1):
    message = FakeMessage(user_id=user_id, text=text)
    asyncio.run(cmd_group(message))
    return message.answers[-1]["text"]


class _OneGroupPageApi:
    """Клиент ЛК, чья страница raspisanie.php называет одну группу."""

    async def get_raw_timetable(self):
        return ('<a href="https://lk.sut.ru/cabinet/project/cabinet/forms/'
                'spisok_stud_sql.php?groups=9001">ТСТ-101</a>')


def test_group_shows_group_and_where_it_came_from(temp_db):
    _register_with_group(temp_db, 1, "ПРБ-22")

    reply = _group_reply("/group")
    assert "ПРБ-22" in reply and "по ЛК" in reply

    db.set_user_group(1, "ПРБ-22", manual=True)
    assert "вручную" in _group_reply("/group")


def test_group_sets_known_group_by_hand(temp_db, monkeypatch):
    """Регистр и пробелы — как в расписании групп; определение по ЛК такую
    группу больше не трогает."""
    _register_with_group(temp_db, 1, "ТСТ-101")
    monkeypatch.setattr(timetable_service, "all_groups_timetable_cache", {"ТСТ-101": [], "ПРБ-22м": []})

    reply = _group_reply("/group  прб - 22М ")

    assert db.get_user_group(1) == "ПРБ-22м"
    assert db.get_user_group_manual(1) is True
    assert "ПРБ-22м" in reply


def test_group_rejects_name_missing_from_group_timetables(temp_db, monkeypatch):
    _register_with_group(temp_db, 1, "ТСТ-101")
    monkeypatch.setattr(timetable_service, "all_groups_timetable_cache", {"ТСТ-101": [], "ПРБ-22": []})

    reply = _group_reply("/group ЯЯЯ-99")

    assert reply.startswith("❌")
    assert db.get_user_group(1) == "ТСТ-101"
    assert db.get_user_group_manual(1) is False


def test_group_without_group_timetables_accepts_group_like_names_only(temp_db, monkeypatch):
    """Расписание групп ещё не загружено — сверить не с чем: берём по образцу."""
    _register_with_group(temp_db, 1, None)
    monkeypatch.setattr(timetable_service, "all_groups_timetable_cache", None)

    assert _group_reply("/group привет").startswith("❌")
    assert db.get_user_group(1) is None

    _group_reply("/group ябв-12")
    assert db.get_user_group(1) == "ЯБВ-12"


def test_group_auto_redetects_at_once_when_logged_in(temp_db, reset_registries):
    _register_with_group(temp_db, 1, "ПРБ-22", manual=1)
    lk_client.apis[1] = _OneGroupPageApi()

    reply = _group_reply("/group auto")

    assert db.get_user_group_manual(1) is False
    assert db.get_user_group(1) == "ТСТ-101"
    assert "ТСТ-101" in reply


def test_group_auto_without_lk_client_waits_for_next_login(temp_db, reset_registries):
    _register_with_group(temp_db, 1, "ПРБ-22", manual=1)

    reply = _group_reply("/group auto")

    assert db.get_user_group_manual(1) is False
    assert db.get_user_group(1) == "ПРБ-22"
    assert "вход" in reply
