"""Тесты LessonController: тик автоотметки, гонка start/stop, переавторизация.

Извлечённый из start_lesson метод _run_tick (C.1) тестируется явными
сценариями — раньше решающая логика была заперта в фоновом цикле. Сеть и БД
замоканы фейками; время передаётся в _run_tick параметром.
"""
import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

from satanbonchbot import db
from satanbonchbot import lesson_controller
from satanbonchbot import lk_client
from satanbonchbot import login_service
from satanbonchbot import main
from satanbonchbot.lesson_controller import  LessonController


class _FakeApi:
    """Фейк DebuggableBonchAPI: фиксирует клики/логины без обращения к ЛК."""

    # Класс-атрибут (не аргумент __init__): reauthenticate() создаёт новый
    # экземпляр через lk_client.DebuggableBonchAPI() без аргументов, поэтому
    # неуспешный логин имитируется подклассом с login_result = False.
    login_result = True
    login_refused = False  # как у DebuggableBonchAPI: True — ЛК отверг пароль

    def __init__(self, click_result=0, upcoming_details=None, raw_timetable="",
                 current_details=None, last_known=None):
        self.click_result = click_result
        self.upcoming_details = upcoming_details
        self.raw_timetable = raw_timetable
        # Детали пары, которая сейчас идёт у пользователя (для gate автоотметки):
        # None ≡ «у юзера нет пары с этим номером сегодня».
        self.current_details = current_details
        # Ответ last_known_lesson_details (по последней удачной странице):
        # dict — пара есть, False — пары нет, None — неизвестно.
        self.last_known = last_known
        self.click_calls = 0
        self.current_details_calls = 0
        self.logged_in = None

    async def click_start_lesson(self, user_id):
        self.click_calls += 1
        if isinstance(self.click_result, BaseException):
            raise self.click_result
        return self.click_result

    async def get_upcoming_start_lesson_details(self, **kwargs):
        if isinstance(self.upcoming_details, BaseException):
            raise self.upcoming_details
        return self.upcoming_details

    async def get_current_lesson_details(self, now_dt, target_pair_index):
        self.current_details_calls += 1
        if isinstance(self.current_details, BaseException):
            raise self.current_details
        return self.current_details

    def last_known_lesson_details(self, now_dt, target_pair_index):
        return self.last_known

    async def get_raw_timetable(self):
        if isinstance(self.raw_timetable, BaseException):
            raise self.raw_timetable
        return self.raw_timetable

    async def login(self, email, password):
        self.logged_in = (email, password)
        return type(self).login_result


class _FakeBot:
    def __init__(self):
        self.sent = []
        self.kwargs = []

    async def send_message(self, user_id, text, **kwargs):
        self.sent.append((user_id, text))
        self.kwargs.append(kwargs)


def _notify(monkeypatch, enabled, minutes=10):
    monkeypatch.setattr(lesson_controller, "get_notify_settings",
                        lambda user_id: (enabled, minutes))


def _controller(api=None, bot=None):
    return LessonController(api=api, bot=bot, user_id=1)


# --- _run_tick: клик/простой -------------------------------------------------

def test_tick_idle_outside_lesson_does_not_click(monkeypatch):
    """Вне времени пар тик не кликает и не шлёт сообщений, сбрасывает notified."""
    _notify(monkeypatch, enabled=False)
    api, bot = _FakeApi(), _FakeBot()
    c = _controller(api, bot)
    c.notified = True

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 7, 0)))

    assert api.click_calls == 0
    assert bot.sent == []
    assert c.notified is False


def _lesson_details(pair_number=1, subject="Матан", room="ауд. 101", teacher="Иванов И.И."):
    """Хелпер: типичный ответ get_current_lesson_details для существующей пары."""
    return {"pair_number": pair_number, "subject": subject, "room": room, "teacher": teacher}


def test_tick_clicks_during_lesson_and_notifies_success(monkeypatch):
    """В интервале пары тик кликает; при clicked>0 шлёт сообщение об автоотметке."""
    _notify(monkeypatch, enabled=False)
    api, bot = _FakeApi(click_result=1, current_details=_lesson_details()), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))

    assert api.click_calls == 1
    assert len(bot.sent) == 1
    assert "Автоотметка" in bot.sent[0][1]


def test_tick_skips_click_when_pair_absent_from_schedule(monkeypatch):
    """Регрессия 2026-05-20: время попало в сетку пар, но у пользователя нет
    пары с этим номером сегодня → клик НЕ делаем и ✅ НЕ шлём.

    До фикса click_start_lesson постила все 'Начать занятие' с недельной
    страницы, что в 9:00 кликало вечерние пары и спамило ложные ✅.
    """
    _notify(monkeypatch, enabled=False)
    api, bot = _FakeApi(click_result=1, current_details=None), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))

    assert api.click_calls == 0
    assert bot.sent == []


def test_tick_click_returns_zero_no_success_message(monkeypatch):
    """clicked==0 (кандидатов нет) — клик был, но сообщения об успехе нет."""
    _notify(monkeypatch, enabled=False)
    api, bot = _FakeApi(click_result=0, current_details=_lesson_details()), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))

    assert api.click_calls == 1
    assert bot.sent == []


def test_tick_propagates_value_error_from_click(monkeypatch):
    """ValueError из click_start_lesson (истёкшая сессия) пробрасывается из тика —
    цикл start_lesson ловит его и запускает переавторизацию."""
    _notify(monkeypatch, enabled=False)
    api = _FakeApi(click_result=ValueError("Session expired"),
                   current_details=_lesson_details())
    c = _controller(api, _FakeBot())

    with pytest.raises(ValueError):
        asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))


def test_tick_propagates_value_error_from_current_lesson_details(monkeypatch):
    """Регрессия хотфикса 'gate автоотметки по расписанию' (5f2bfba): gate дергает
    get_current_lesson_details ДО click_start_lesson, и его bare except Exception
    глотал ValueError об истёкшей сессии так же, как и обычное 'пары сегодня нет' —
    переавторизация никогда не запускалась, автоклик молча умирал навсегда.
    ValueError должен пробрасываться из тика точно так же, как из click."""
    _notify(monkeypatch, enabled=False)
    api = _FakeApi(current_details=ValueError("Session expired - ERR_MSG from LK."))
    c = _controller(api, _FakeBot())

    with pytest.raises(ValueError):
        asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))


# --- _run_tick: ЛК не отвечает во время пары ---------------------------------

def _lk_down_api(last_known):
    """Фейк API, у которого gate падает сетевой ошибкой — ЛК не отвечает."""
    return _FakeApi(current_details=aiohttp.ClientConnectionError("ЛК не отвечает"), last_known=last_known)


def test_tick_warns_once_when_lk_down_during_scheduled_pair(monkeypatch):
    """Регрессия: ЛК через прокси выпадает на 30–90 минут — gate падал по сети,
    тик молча выходил, и пользователь не знал, что отметки не будет. Теперь на
    LK_DOWN_ALERT_TICKS-м сбое подряд — одно предупреждение на пару, и оно не
    повторяется: ни дальше, ни после успеха и новых сбоев в той же паре."""
    _notify(monkeypatch, enabled=False)
    api, bot = _lk_down_api(last_known=_lesson_details(subject="Матан")), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))
    assert bot.sent == []  # один сбой — ещё не повод
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 33)))
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 36)))

    assert bot.sent == [(1, "⚠️ ЛК не отвечает, а сейчас 1-я пара: Матан. Бот пробует "
                            "отметить каждую минуту — если можешь, отметься вручную.")]

    api.current_details = None  # ЛК ненадолго ожил…
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 40)))
    api.current_details = aiohttp.ClientConnectionError("ЛК не отвечает")  # …и снова упал
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 43)))
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 46)))

    # ожил — одно «✅ ЛК снова отвечает.», новые сбои в той же паре не повторяют ни то, ни другое
    assert [t for _, t in bot.sent[1:]] == ["✅ ЛК снова отвечает."]
    assert bot.kwargs == [{"disable_notification": True}] * 2  # без звука: это сигнал и агенту владельца
    assert api.click_calls == 0


def test_tick_lk_down_warns_when_schedule_unknown(monkeypatch):
    """Удачной страницы нет или в ней нет сегодняшней даты — есть ли пара,
    неизвестно: предупреждаем с оговоркой «если пара есть»."""
    _notify(monkeypatch, enabled=False)
    bot = _FakeBot()
    c = _controller(_lk_down_api(last_known=None), bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 13, 10)))
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 13, 13)))

    assert bot.sent == [(1, "⚠️ ЛК не отвечает во время 3-й пары. Бот пробует отметить "
                            "каждую минуту — если пара есть, отметься вручную.")]


def test_tick_lk_down_silent_when_pair_not_scheduled(monkeypatch):
    """По последней странице этой пары сегодня нет — ЛК лежит, но молчим."""
    _notify(monkeypatch, enabled=False)
    bot = _FakeBot()
    c = _controller(_lk_down_api(last_known=False), bot)

    for minute in (30, 33, 36):
        asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, minute)))

    assert bot.sent == []


def test_tick_lk_down_count_resets_on_new_pair(monkeypatch):
    """Сбои считаются по паре (дата + номер интервала): по одному сбою в 1-й
    и во 2-й паре — это не два подряд; второй сбой во 2-й — уже тревога."""
    _notify(monkeypatch, enabled=False)
    bot = _FakeBot()
    c = _controller(_lk_down_api(last_known=None), bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 10, 30)))  # 1-я пара
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 10, 50)))  # 2-я пара
    assert bot.sent == []

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 10, 53)))
    assert len(bot.sent) == 1
    assert "2-й пары" in bot.sent[0][1]


def test_tick_lk_down_count_resets_after_success(monkeypatch):
    """Удачная проверка gate'а между сбоями обнуляет счётчик."""
    _notify(monkeypatch, enabled=False)
    api, bot = _lk_down_api(last_known=None), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))
    api.current_details = None  # ЛК ответил
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 31)))
    api.current_details = aiohttp.ClientConnectionError("ЛК не отвечает")
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 32)))

    assert bot.sent == []


def test_tick_lk_down_warning_send_failure_does_not_raise(monkeypatch):
    """Предупреждение не ушло в Telegram — только лог, тик не падает."""
    _notify(monkeypatch, enabled=False)

    class _BrokenBot:
        async def send_message(self, user_id, text):
            raise RuntimeError("Telegram недоступен")

    c = _controller(_lk_down_api(last_known=None), _BrokenBot())

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 33)))


# --- _run_tick: напоминание о паре -------------------------------------------

def test_tick_sends_upcoming_reminder(monkeypatch):
    """За 9 минут до пары, что есть в расписании, тик шлёт напоминание."""
    _notify(monkeypatch, enabled=True, minutes=10)
    details = {"room": "ауд. 101", "subject": "Матан", "teacher": "Иванов И.И."}
    api, bot = _FakeApi(upcoming_details=details), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 8, 51)))

    assert len(bot.sent) == 1
    assert "пара" in bot.sent[0][1]


def test_tick_propagates_value_error_from_upcoming_reminder(monkeypatch):
    """Тот же класс регрессии, что и у gate'а автоклика (см. тест выше), но в
    блоке напоминания 'за N минут': его except Exception глотал ValueError об
    истёкшей сессии, если она обнаруживалась именно в окне напоминания, до
    того как её успевал поймать gate текущей пары."""
    _notify(monkeypatch, enabled=True, minutes=10)
    api = _FakeApi(upcoming_details=ValueError("Session expired - ERR_MSG from LK."))
    c = _controller(api, _FakeBot())

    with pytest.raises(ValueError):
        asyncio.run(c._run_tick(datetime(2026, 5, 19, 8, 51)))


def test_tick_no_reminder_when_pair_absent(monkeypatch):
    """Окно напоминания, но пары нет в расписании — молчим, ключ не фиксируем."""
    _notify(monkeypatch, enabled=True, minutes=10)
    api, bot = _FakeApi(upcoming_details=None), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 8, 51)))

    assert bot.sent == []
    assert c._last_upcoming_lesson_key is None


def test_tick_does_not_repeat_reminder(monkeypatch):
    """Повторный тик в ту же минуту не шлёт второе напоминание о той же паре."""
    _notify(monkeypatch, enabled=True, minutes=10)
    details = {"room": "ауд. 101", "subject": "Матан", "teacher": "Иванов И.И."}
    api, bot = _FakeApi(upcoming_details=details), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 8, 51)))
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 8, 51)))

    assert len(bot.sent) == 1


# --- start(): идемпотентность и отсутствие гонки -----------------------------

def test_start_returns_true_and_creates_task(monkeypatch):
    _notify(monkeypatch, enabled=False)

    async def scenario():
        c = _controller(_FakeApi(), _FakeBot())
        created = c.start()
        task = c.task
        await c.stop_lesson(1)
        return created, task

    created, task = asyncio.run(scenario())
    assert created is True
    assert task is not None


def test_start_twice_does_not_spawn_second_task(monkeypatch):
    """Повторный start при уже работающем контроллере не плодит вторую задачу
    и не теряет handle первой (C.1 — устранение гонки start)."""
    _notify(monkeypatch, enabled=False)

    async def scenario():
        c = _controller(_FakeApi(), _FakeBot())
        assert c.start() is True
        first_task = c.task
        assert c.start() is False  # повторный старт отклонён
        assert c.task is first_task  # handle первой задачи сохранён
        await c.stop_lesson(1)
        return first_task

    first_task = asyncio.run(scenario())
    assert first_task.done()  # задача корректно завершилась после stop


def test_stop_lesson_waits_for_running_task():
    """stop_lesson возвращает «остановлено» только ПОСЛЕ фактического завершения
    задачи — а не пока тик ещё висит в click_start_lesson (C.1)."""
    progress = []

    async def scenario():
        c = _controller(_FakeApi(), _FakeBot())

        async def hanging_tick():
            try:
                await asyncio.sleep(3600)  # имитация зависшего click_start_lesson
            finally:
                progress.append("task_finished")

        c.is_running = True
        c.task = asyncio.create_task(hanging_tick())
        await asyncio.sleep(0)  # дать задаче дойти до await

        result = await c.stop_lesson(1)
        progress.append("stop_returned")
        return result

    result = asyncio.run(scenario())
    assert result == "Автокликалка остановлена."
    assert progress == ["task_finished", "stop_returned"]


def test_stop_lesson_idempotent_when_not_running():
    c = _controller(_FakeApi(), _FakeBot())
    assert asyncio.run(c.stop_lesson(1)) == "Автокликалка уже остановлена."


# --- reauthenticate ----------------------------------------------------------

def test_reauthenticate_success(monkeypatch, temp_db, reset_registries):
    """Успешная переавторизация создаёт новый API, логинится и обновляет self.api."""
    db.cursor.execute(
        "INSERT INTO users (user_id, email, password) VALUES (?, ?, ?)",
        (1, "user@sut.ru", "encrypted"),
    )
    db.conn.commit()
    monkeypatch.setattr(lesson_controller, "decrypt_password", lambda p: "plain-pw")
    monkeypatch.setattr(lk_client, "DebuggableBonchAPI", _FakeApi)

    c = _controller(api=_FakeApi(), bot=_FakeBot())
    asyncio.run(c.reauthenticate())

    assert isinstance(c.api, _FakeApi)
    assert c.api.logged_in == ("user@sut.ru", "plain-pw")
    assert lk_client.apis[1] is c.api


def test_reauthenticate_raises_when_user_missing(temp_db):
    """Нет данных пользователя в БД — переавторизация падает с ValueError."""
    c = _controller(api=_FakeApi(), bot=_FakeBot())
    with pytest.raises(ValueError):
        asyncio.run(c.reauthenticate())


def test_reauthenticate_raises_when_login_fails(monkeypatch, temp_db, reset_registries):
    """login() вернул False (неверный/сменившийся пароль, сбой ЛК) — реальный
    провал переавторизации раньше проглатывался: reauthenticate() отбрасывал
    bool от login() и всегда «успешно» подменял self.api на неавторизованный
    клиент, из-за чего start_lesson() рапортовал 'Переавторизация успешна' и
    каждую минуту заново ловил тот же 'Session expired', никогда не доходя
    до уведомления пользователю про /login."""
    db.cursor.execute(
        "INSERT INTO users (user_id, email, password) VALUES (?, ?, ?)",
        (1, "user@sut.ru", "encrypted"),
    )
    db.conn.commit()
    monkeypatch.setattr(lesson_controller, "decrypt_password", lambda p: "plain-pw")
    _FailingLoginApi = type("_FailingLoginApi", (_FakeApi,), {"login_result": False})
    monkeypatch.setattr(lk_client, "DebuggableBonchAPI", _FailingLoginApi)

    c = _controller(api=_FakeApi(), bot=_FakeBot())

    with pytest.raises(ValueError):
        asyncio.run(c.reauthenticate())


def _add_user_with_messages_off(user_id=1):
    """Пользователь в БД с ВЫКЛЮЧЕННЫМИ уведомлениями о письмах: опрос писем
    (и его повторный вход) его не трогает — мёртвую сессию видит только
    автоотметка."""
    db.cursor.execute(
        "INSERT INTO users (user_id, email, password) VALUES (?, ?, ?)",
        (user_id, "user@sut.ru", "encrypted"),
    )
    db.conn.commit()
    db.set_notify_messages_enabled(user_id, False)


def _new_clients(monkeypatch, *clients):
    """relogin строит клиента через lk_client.DebuggableBonchAPI() — отдаём
    заготовленные по очереди. Возвращает список выданных (= попыток входа)."""
    queue, issued = list(clients), []

    def _factory():
        issued.append(queue.pop(0))
        return issued[-1]

    monkeypatch.setattr(lk_client, "DebuggableBonchAPI", _factory)
    monkeypatch.setattr(lesson_controller, "decrypt_password", lambda p: "plain-pw")
    return issued


class _LessonTime(datetime):
    """Часы цикла автоотметки: всегда вторник 09:30 — идёт 1-я пара."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 5, 19, 9, 30)


def _run_loop(monkeypatch, controller, ticks, clock=None):
    """Крутит настоящий цикл start_lesson ровно `ticks` минутных тиков —
    на каждом тике ровно одна пауза, она и останавливает цикл. Часы паузы
    повторного входа (фикстура relogin_clock) идут вместе с паузами цикла."""
    sleeps = []

    async def _sleep(sec):
        sleeps.append(sec)
        if clock is not None:
            clock[0] += sec
        if len(sleeps) >= ticks:
            controller.is_running = False

    monkeypatch.setattr(lesson_controller, "asyncio", SimpleNamespace(sleep=_sleep))
    monkeypatch.setattr(lesson_controller, "datetime", _LessonTime)
    controller.is_running = True
    asyncio.run(controller.start_lesson())


def test_reauthenticate_twice_within_backoff_logs_in_once(monkeypatch, temp_db, reset_registries):
    """Неверный или сменившийся пароль: переавторизация не входит в ЛК чаще
    раза в RELOGIN_BACKOFF_SEC — та же пауза, что у повторного входа писем."""
    _add_user_with_messages_off()
    failing = type("_RefusedLoginApi", (_FakeApi,), {"login_result": False, "login_refused": True})
    issued = _new_clients(monkeypatch, failing(), failing())
    c = _controller(api=_FakeApi(), bot=_FakeBot())

    for _ in range(2):
        with pytest.raises(ValueError):
            asyncio.run(c.reauthenticate())

    assert len(issued) == 1


def test_expired_session_relogs_in_once_then_clicks_next_tick(monkeypatch, temp_db, reset_registries):
    """Прод, 23.11–05.12: сессия владельца была мертва, а уведомления о письмах
    (и с ними повторный вход опроса писем) — не у всех. Автоотметка сама:
    gate поймал SessionExpired — один вход, на следующем тике — клик."""
    _notify(monkeypatch, enabled=False)
    _add_user_with_messages_off()
    dead = _FakeApi(current_details=lk_client.SessionExpired("Session expired - ERR_MSG from LK."))
    fresh = _FakeApi(click_result=1, current_details=_lesson_details())
    issued = _new_clients(monkeypatch, fresh)
    bot = _FakeBot()
    c = _controller(api=dead, bot=bot)
    lesson_controller.controllers[1] = c

    _run_loop(monkeypatch, c, ticks=2)

    assert issued == [fresh]
    assert fresh.logged_in == ("user@sut.ru", "plain-pw")
    assert c.api is fresh and lk_client.apis[1] is fresh
    assert fresh.click_calls == 1
    assert [text for _, text in bot.sent] == ["✅ Автоотметка: отметка выполнена."]


def test_failed_relogin_keeps_loop_alive_warns_once_logs_in_once(monkeypatch, temp_db, reset_registries):
    """Регрессия: одна неудачная переавторизация (ЛК или прокси не ответил в
    момент входа) ставила is_running=False — автоотметка молча стояла до
    ручного /login. Теперь цикл живёт: вход не чаще раза в 6 ч, пользователю —
    одно предупреждение, а не по сообщению на тик."""
    _notify(monkeypatch, enabled=False)
    _add_user_with_messages_off()
    dead = _FakeApi(current_details=lk_client.SessionExpired("Session expired - ERR_MSG from LK."))
    failing = type("_RefusedLoginApi", (_FakeApi,), {"login_result": False, "login_refused": True})
    issued = _new_clients(monkeypatch, failing(), failing(), failing())
    bot = _FakeBot()
    c = _controller(api=dead, bot=bot)
    lesson_controller.controllers[1] = c

    _run_loop(monkeypatch, c, ticks=3)

    assert dead.current_details_calls == 3  # все три тика дошли до gate
    assert len(issued) == 1
    assert len(bot.sent) == 1
    assert bot.sent[0][1].startswith("⚠️")
    assert "/login" in bot.sent[0][1]


def test_session_expired_on_replaced_client_does_not_relogin(monkeypatch, temp_db, reset_registries):
    """/login отдал циклу новый клиент, пока шла проверка на старом: заглушка
    входа от старого — не повод входить снова (лишний вход в ЛК или, в паузе,
    ложное «войти не получилось»). Следующий тик кликает новым."""
    _notify(monkeypatch, enabled=False)
    fresh = _FakeApi(click_result=1, current_details=_lesson_details())
    bot = _FakeBot()
    c = _controller(bot=bot)

    class _ReplacedMidCheck(_FakeApi):
        async def get_current_lesson_details(self, now_dt, target_pair_index):
            c.api = fresh  # /login: perform_login -> controller.api = новый клиент
            raise lk_client.SessionExpired("Session expired - ERR_MSG from LK.")

    c.api = _ReplacedMidCheck()
    relogins = []

    async def _relogin(user_id):
        relogins.append(user_id)

    monkeypatch.setattr(lesson_controller, "relogin", _relogin)

    _run_loop(monkeypatch, c, ticks=2)

    assert relogins == []
    assert fresh.click_calls == 1
    assert [text for _, text in bot.sent] == ["✅ Автоотметка: отметка выполнена."]


# --- вход на старте бота не удался: цикл автоотметки всё равно идёт ---------

_FailingLoginApi = type("_FailingLoginApi", (_FakeApi,), {"login_result": False})


def _start_bot_with_failing_login(monkeypatch, *clients):
    """Старт бота (main.auto_login_all_users) для пользователя с включённой
    автоотметкой. Клиенты ЛК выдаются по очереди — первый для входа на
    старте. Возвращает (выданные клиенты, фейк-бот контроллера)."""
    _add_user_with_messages_off()
    issued = _new_clients(monkeypatch, *clients)
    monkeypatch.setattr(login_service, "decrypt_password", lambda p: "plain-pw")
    bot = _FakeBot()
    monkeypatch.setattr(login_service, "bot", bot)
    monkeypatch.setattr(main, "LK_LOGIN_DELAY_SEC", 0)
    monkeypatch.setattr(main, "LK_LOGIN_JITTER_SEC", 0)
    return issued, bot


def test_startup_login_failure_still_runs_loop_that_logs_in_later_and_clicks(
        monkeypatch, temp_db, reset_registries, relogin_clock):
    """Прод: вход на старте не удался (ЛК или прокси не ответил) — и цикла
    автоотметки у пользователя не было до следующего перезапуска бота, хотя
    автоотметка включена. Теперь цикл запущен и без входа: когда пройдёт
    пауза (сбой — 5 минут), он сам входит и на следующем тике отмечает пару."""
    _notify(monkeypatch, enabled=False)
    fresh = _FakeApi(click_result=1, current_details=_lesson_details())
    issued, bot = _start_bot_with_failing_login(monkeypatch, _FailingLoginApi(), fresh)

    asyncio.run(main.auto_login_all_users())

    c = lesson_controller.controllers[1]
    assert c.is_running and c.task is not None
    _run_loop(monkeypatch, c, ticks=7, clock=relogin_clock)  # 5 минут паузы + вход + клик

    assert issued[1:] == [fresh]  # после входа на старте — ровно один, после паузы
    assert c.api is fresh and lk_client.apis[1] is fresh
    assert fresh.click_calls == 1
    assert [text for _, text in bot.sent] == ["✅ Автоотметка: отметка выполнена."]


@pytest.mark.parametrize("login_again", ["slash_login", "auto_login"])
def test_login_after_failed_startup_leaves_exactly_one_running_loop(
        monkeypatch, temp_db, reset_registries, login_again):
    """Вход на старте не удался, автологин из меню — тоже, потом вход удался
    (/login или автологин из меню). Раньше контроллер создавался без start(),
    и автоотметка молчала; а контроллер, выброшенный из реестра неудачным
    автологином, оставил бы цикл сиротой, и вход запустил бы рядом второй."""
    fresh = _FakeApi()
    _start_bot_with_failing_login(monkeypatch, _FailingLoginApi(), _FailingLoginApi(), fresh)
    loops = []

    async def _loop(self):
        loops.append(self)
        await asyncio.Event().wait()

    monkeypatch.setattr(LessonController, "start_lesson", _loop)

    async def scenario():
        await main.auto_login_all_users()
        assert await login_service.auto_login_user(1) is False
        if login_again == "slash_login":
            assert await login_service.perform_login(1, "user@sut.ru", "plain-pw") is True
        else:
            assert await login_service.auto_login_user(1) is True
        await asyncio.sleep(0)  # запущенные циклы делают первый шаг

    asyncio.run(scenario())

    assert loops == [lesson_controller.controllers[1]]
    assert loops[0].api is fresh and loops[0].is_running


# --- dump_timetable_snapshot / capture_debug_artifacts -----------------------

def test_dump_snapshot_raises_on_expired_session():
    """Редирект на login=no в расписании — снимок не сохраняется, бросается ValueError."""
    api = _FakeApi(raw_timetable="<html>index.php?login=no</html>")
    c = _controller(api=api, bot=_FakeBot())

    with pytest.raises(ValueError):
        asyncio.run(c.dump_timetable_snapshot("test"))


def test_dump_snapshot_saves_via_save_debug_dump(monkeypatch):
    """Нормальное расписание сохраняется через save_debug_dump."""
    saved = []
    monkeypatch.setattr(
        lesson_controller, "save_debug_dump",
        lambda uid, html: saved.append((uid, html)) or Path("dump.html"),
    )
    api = _FakeApi(raw_timetable="<html>расписание</html>")
    c = _controller(api=api, bot=_FakeBot())

    result = asyncio.run(c.dump_timetable_snapshot("reason"))

    assert result == Path("dump.html")
    assert saved == [("1", "<html>расписание</html>")]


def test_capture_artifacts_skips_on_expired_session(monkeypatch):
    """При истёкшей сессии capture_debug_artifacts не снимает дамп расписания."""
    calls = []

    async def _fake_dump(reason):
        calls.append(reason)

    c = _controller(api=_FakeApi(), bot=_FakeBot())
    monkeypatch.setattr(c, "dump_timetable_snapshot", _fake_dump)

    asyncio.run(c.capture_debug_artifacts(ValueError("Session expired")))

    assert calls == []


def test_capture_artifacts_dumps_on_nonetype_attribute_error(monkeypatch):
    """AttributeError по NoneType (сломан парсер недели) — снимаем дамп расписания."""
    calls = []

    async def _fake_dump(reason):
        calls.append(reason)

    c = _controller(api=_FakeApi(), bot=_FakeBot())
    monkeypatch.setattr(c, "dump_timetable_snapshot", _fake_dump)

    asyncio.run(c.capture_debug_artifacts(
        AttributeError("'NoneType' object has no attribute 'group'")))

    assert calls == ["parser_get_week_failed"]


def test_tick_no_recovery_message_without_a_warning(monkeypatch):
    """Один сбой (до LK_DOWN_ALERT_TICKS) и успех — ни предупреждения, ни «снова отвечает»."""
    _notify(monkeypatch, enabled=False)
    api, bot = _lk_down_api(last_known=_lesson_details()), _FakeBot()
    c = _controller(api, bot)

    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))
    api.current_details = None
    asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 33)))

    assert bot.sent == []


def test_tick_gate_network_failure_logs_one_line_without_traceback(monkeypatch, caplog):
    """Прокси до ЛК лежит 30–90 минут, gate проверяет раз в минуту — раньше
    каждый тик писал в лог полную трассировку."""
    import logging
    _notify(monkeypatch, enabled=False)
    c = _controller(_lk_down_api(last_known=False), _FakeBot())

    with caplog.at_level(logging.DEBUG):
        asyncio.run(c._run_tick(datetime(2026, 5, 19, 9, 30)))

    assert not [r for r in caplog.records if r.exc_info]
    assert [r.levelno for r in caplog.records if r.levelno >= logging.WARNING] == [logging.WARNING]
