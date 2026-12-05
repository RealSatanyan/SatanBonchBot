"""Тесты lk_messages: переавторизация при протухших cookies (get_message_api)
и повторный вход при мёртвой сессии (relogin).

Сеть замокана: DebuggableBonchAPI подменяется фейком с настраиваемым
результатом login(), реальный ЛК не трогается.
"""
import asyncio

from satanbonchbot import db
from satanbonchbot import lesson_controller
from satanbonchbot import lk_client
from satanbonchbot import lk_messages
from satanbonchbot.lesson_controller import LessonController


class _FakeApi:
    """Фейк DebuggableBonchAPI с настраиваемым результатом login()."""

    def __init__(self, cookies=None, login_result=True, login_refused=False):
        self.cookies = cookies
        self.login_result = login_result
        # Как у DebuggableBonchAPI.login(): True — ЛК отверг пароль, False — сбой сети/HTTP.
        self.login_refused = login_refused
        self.login_calls = []

    async def login(self, email, password):
        self.login_calls.append((email, password))
        if self.login_result:
            self.cookies = "fresh-cookie"
        return self.login_result


def _add_user(user_id=1, email="user@sut.ru", password="encrypted"):
    db.cursor.execute(
        "INSERT INTO users (user_id, email, password) VALUES (?, ?, ?)",
        (user_id, email, password),
    )
    db.conn.commit()


def test_get_message_api_reauthenticates_when_cookies_missing(monkeypatch, temp_db, reset_registries):
    """Нет cookies у уже созданного API — переавторизуется по данным из БД и
    возвращает тот же инстанс, если логин прошёл успешно."""
    _add_user()
    monkeypatch.setattr(lk_messages, "decrypt_password", lambda p: "plain-pw")
    api = _FakeApi(cookies=None, login_result=True)
    lk_client.apis[1] = api

    result = asyncio.run(lk_messages.get_message_api(1))

    assert result is api
    assert api.login_calls == [("user@sut.ru", "plain-pw")]


def test_get_message_api_returns_none_when_reauth_login_fails(monkeypatch, temp_db, reset_registries):
    """Регрессия: раньше провал login() при переавторизации проверялся по
    cookies-truthiness, а не по возвращаемому bool, так что неудачный релогин
    молча трактовался как успех — поиск/отправка сообщений потом работали
    против неавторизованной сессии без единого сигнала пользователю."""
    _add_user()
    monkeypatch.setattr(lk_messages, "decrypt_password", lambda p: "plain-pw")
    api = _FakeApi(cookies=None, login_result=False)
    lk_client.apis[1] = api

    result = asyncio.run(lk_messages.get_message_api(1))

    assert result is None


# --- relogin: повторный вход при мёртвой сессии ------------------------------

def _patch_relogin(monkeypatch, login_result, login_refused=False):
    """relogin строит НОВЫЙ клиент через lk_client.DebuggableBonchAPI — подменяем
    фабрикой фейков, паузу изолируем. Возвращает список созданных клиентов."""
    created = []

    def _new_api():
        api = _FakeApi(login_result=login_result, login_refused=login_refused)
        created.append(api)
        return api

    monkeypatch.setattr(lk_client, "DebuggableBonchAPI", _new_api)
    monkeypatch.setattr(lesson_controller, "decrypt_password", lambda p: "plain-pw")
    monkeypatch.setattr(lesson_controller, "_relogin_paused_until", {})
    return created


def test_relogin_refused_password_blocks_for_six_hours_then_retries(monkeypatch, temp_db, reset_registries,
                                                                     relogin_clock):
    """ЛК отверг пароль (сменился) — пользователя не удаляем, а 6 часов не
    пытаемся (антибот ЛК), потом снова."""
    _add_user()
    created = _patch_relogin(monkeypatch, login_result=False, login_refused=True)

    assert asyncio.run(lk_messages.relogin(1)) is None
    relogin_clock[0] += 6 * 3600 - 1
    assert asyncio.run(lk_messages.relogin(1)) is None  # пауза: даже не логинимся
    assert len(created) == 1

    relogin_clock[0] += 1  # прошло 6 ч
    assert asyncio.run(lk_messages.relogin(1)) is None
    assert len(created) == 2
    assert created[1].login_calls == [("user@sut.ru", "plain-pw")]


def test_relogin_after_network_failure_retries_in_five_minutes(monkeypatch, temp_db, reset_registries,
                                                               relogin_clock):
    """Таймаут, HTTP >= 400 или сбой прокси при входе — не повод ждать 6 ч:
    сбой ночного опроса писем в 04:00 держал вход автоотметки до 10:00.
    Сбой — пауза 5 минут."""
    _add_user()
    created = _patch_relogin(monkeypatch, login_result=False, login_refused=False)

    assert asyncio.run(lk_messages.relogin(1)) is None
    relogin_clock[0] += 5 * 60 - 1
    assert asyncio.run(lk_messages.relogin(1)) is None  # пауза: даже не логинимся
    assert len(created) == 1

    relogin_clock[0] += 1  # прошло 5 минут
    assert asyncio.run(lk_messages.relogin(1)) is None
    assert len(created) == 2


def test_relogin_swaps_registry_and_controller_api(monkeypatch, temp_db, reset_registries):
    """Удачный повторный вход подменяет клиент и в реестре, и в контроллере
    автоотметки — иначе его цикл так и ходил бы в ЛК с мёртвыми куками."""
    _add_user()
    created = _patch_relogin(monkeypatch, login_result=True)
    dead = _FakeApi(cookies="dead-cookie")
    lk_client.apis[1] = dead
    controller = LessonController(api=dead, bot=None, user_id=1)
    lesson_controller.controllers[1] = controller

    api = asyncio.run(lk_messages.relogin(1))

    assert api is created[0]
    assert lk_client.apis[1] is api
    assert controller.api is api
