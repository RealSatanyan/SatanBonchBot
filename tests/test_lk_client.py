"""Тесты LK-клиента DebuggableBonchAPI: сценарии логина и переавторизации.

Сеть замокана — aiohttp.ClientSession подменяется фейком, не ходящим в ЛК.
Эти тесты — страховка для задачи A.1 (объединение клиентов ЛК): фиксируют
поведение login до рефакторинга.

DebuggableBonchAPI создаёт aiohttp.CookieJar в __init__, поэтому экземпляр
создаётся внутри event loop (через asyncio.run).
"""
import asyncio
import logging
from datetime import datetime

import aiohttp
import pytest

from satanbonchbot import lk_client
from satanbonchbot import lk_messages


class _FakeResponse:
    """Заглушка ответа aiohttp с настраиваемым статусом и телом."""

    def __init__(self, status=200, text="OK"):
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self, encoding=None, errors="strict"):
        return self._text

    async def read(self):
        return self._text.encode("utf-8", errors="replace")

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


class _FakeLoginSession:
    """Заглушка ClientSession для login: GET — статус-страницы, POST — AUTH."""

    get_status = 200
    post_status = 200
    auth_text = "1"

    def __init__(self, **kwargs):
        self.gets = []
        self.posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.gets.append(url)
        return _FakeResponse(type(self).get_status, "<html>cabinet</html>")

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return _FakeResponse(type(self).post_status, type(self).auth_text)


def _patch_session(monkeypatch, session_cls):
    monkeypatch.setattr(lk_client.aiohttp, "ClientSession", session_cls)
    monkeypatch.setattr(lk_client.aiohttp, "TCPConnector", lambda **kw: object())


def _run_login(session_cls, monkeypatch, email="user@sut.ru", password="secret"):
    _patch_session(monkeypatch, session_cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.login(email, password)

    return asyncio.run(scenario())


# --- login: успех ------------------------------------------------------------

def test_login_success_when_server_returns_one(monkeypatch):
    assert _run_login(_FakeLoginSession, monkeypatch) is True


def test_login_success_tolerates_whitespace_in_response(monkeypatch):
    """ЛК иногда отдаёт '\\n1' вместо '1' — login обрезает пробелы."""
    cls = type("_WhitespaceSession", (_FakeLoginSession,), {"auth_text": "\n1 "})
    assert _run_login(cls, monkeypatch) is True


# --- login: отказ ------------------------------------------------------------

def test_login_fails_on_wrong_credentials(monkeypatch):
    cls = type("_RejectSession", (_FakeLoginSession,), {"auth_text": "0"})
    assert _run_login(cls, monkeypatch) is False


def test_login_fails_on_wrong_credentials_leaves_cookies_falsy(monkeypatch):
    """Анонимные GET на CABINET/CABINET?login=no уже кладут PHPSESSION в
    cookie_jar ДО отправки кредов. Если после этого _refresh_cookies_view()
    вызывается и на неуспешном пути логина, api.cookies становится truthy,
    хотя авторизация провалилась — вызывающий код, который смотрит на
    cookies вместо bool от login() (lk_messages.get_message_api), решит,
    что сессия рабочая."""
    cls = type("_RejectSession", (_FakeLoginSession,), {"auth_text": "0"})
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        ok = await api.login("user@sut.ru", "wrong-password")
        return ok, api.cookies

    ok, cookies = asyncio.run(scenario())

    assert ok is False
    assert not cookies


def test_login_fails_on_forbidden(monkeypatch):
    cls = type("_ForbiddenSession", (_FakeLoginSession,), {"get_status": 403})
    assert _run_login(cls, monkeypatch) is False


def test_login_fails_on_network_error(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)

    class _BrokenSession(_FakeLoginSession):
        def get(self, url, **kwargs):
            raise ConnectionError("сеть недоступна")

    assert _run_login(_BrokenSession, monkeypatch) is False


class _AuthTimeoutSession(_FakeLoginSession):
    def post(self, url, **kwargs):
        raise asyncio.TimeoutError()


class _ProxyDownSession(_FakeLoginSession):
    def get(self, url, **kwargs):
        raise aiohttp.ClientConnectionError("прокси не ответил")


@pytest.mark.parametrize("session_cls, refused", [
    (type("_RejectSession", (_FakeLoginSession,), {"auth_text": "0"}), True),
    (type("_ForbiddenSession", (_FakeLoginSession,), {"get_status": 403}), False),
    (type("_AuthBadGatewaySession", (_FakeLoginSession,), {"post_status": 502}), False),
    (_AuthTimeoutSession, False),
    (_ProxyDownSession, False),
], ids=["wrong_password", "http_403", "auth_502", "timeout", "proxy_down"])
def test_login_failure_tells_refused_password_from_outage(monkeypatch, session_cls, refused):
    """По login_refused relogin выбирает паузу: 6 ч — только если ЛК отверг
    пароль (AUTH ответил не «1»), таймаут, HTTP >= 400, сбой прокси — 5 минут."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    _patch_session(monkeypatch, session_cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.login("user@sut.ru", "secret"), api.login_refused

    assert asyncio.run(scenario()) == (False, refused)


# --- login: в логах user_id, не email; ожидаемый сбой — без трассировки -------

def _login_logs(session_cls, monkeypatch, caplog):
    _patch_session(monkeypatch, session_cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        api.user_id = 7
        return await api.login("student@sut.ru", "secret")

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(scenario()) is False
    return caplog.records


@pytest.mark.parametrize("session_cls", [
    type("_RejectSession", (_FakeLoginSession,), {"auth_text": "0"}),
    type("_ForbiddenSession", (_FakeLoginSession,), {"get_status": 403}),
], ids=["wrong_password", "http_403"])
def test_login_failure_logs_user_id_not_email(monkeypatch, caplog, session_cls):
    records = _login_logs(session_cls, monkeypatch, caplog)

    assert not [r for r in records if "student@sut.ru" in r.getMessage()]
    assert any("7" in r.getMessage() for r in records if r.levelno == logging.WARNING)
    assert not [r for r in records if r.exc_info or r.levelno >= logging.ERROR]


def test_login_network_error_is_one_warning_without_traceback(monkeypatch, caplog):
    """Сеть или прокси легли — ожидаемо: одна строка WARNING, без трассировки и email."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)

    class _BrokenSession(_FakeLoginSession):
        def get(self, url, **kwargs):
            raise aiohttp.ClientConnectionError("сеть недоступна")

    records = _login_logs(_BrokenSession, monkeypatch, caplog)

    assert not [r for r in records if r.exc_info or r.levelno >= logging.ERROR]
    assert not [r for r in records if "student@sut.ru" in r.getMessage()]


# --- log_lk_failure: ожидаемый сбой — строка, неожиданный — трассировка -------

@pytest.mark.parametrize("error", [
    lk_client.SessionExpired("Session expired - ERR_MSG from LK."),
    lk_client.LKUnavailable("ЛК ответил 502 на raspisanie.php"),
    asyncio.TimeoutError(),
    aiohttp.ClientConnectionError("соединение оборвалось"),
], ids=["session_expired", "lk_unavailable", "timeout", "network"])
def test_log_lk_failure_expected_error_is_one_warning_line(caplog, error):
    with caplog.at_level(logging.DEBUG):
        lk_client.log_lk_failure("Не удалось определить группу пользователя %s", 7, error=error)

    assert [(r.levelno, r.exc_info) for r in caplog.records] == [(logging.WARNING, None)]
    assert "пользователя 7" in caplog.records[0].getMessage()
    assert type(error).__name__ in caplog.records[0].getMessage()


@pytest.mark.parametrize("error", [
    KeyError("messages"),
    FileNotFoundError(2, "No such file or directory", "/tmp/attach.pdf"),
    PermissionError(13, "Permission denied", "/tmp/attach.pdf"),
    OSError(28, "No space left on device"),
], ids=["key_error", "file_not_found", "permission", "disk_full"])
def test_log_lk_failure_unexpected_error_keeps_traceback(caplog, error):
    """Локальные сбои (нет файла, нет прав, кончился диск в lk_upload_file) —
    это баги, а не ЛК: трассировка нужна, а OSError целиком их прятал."""
    with caplog.at_level(logging.DEBUG):
        lk_client.log_lk_failure("Ошибка опроса сообщений ЛК для %s", 7, error=error)

    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert caplog.records[0].exc_info


# --- login: креды идут в теле POST, не в query-строке ------------------------

def test_login_sends_credentials_in_post_body(monkeypatch):
    """AUTH — POST с телом {users, parole}, как реальный jQuery $.post со
    страницы логина (js_new/ajax.js: putLoginTo), а не query-строка.

    POST с кредами в URL и пустым телом отличим от AJAX-запроса браузера и
    ловит 403 от WAF lk.sut.ru — даже с валидными данными и рабочим прокси.
    Заодно спецсимволы (`&`/`#`/пробел) не бьются вручную quote() в URL —
    aiohttp сам корректно кодирует form-тело.
    """
    captured = []

    class _CapturingSession(_FakeLoginSession):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            captured.append(self)

    _patch_session(monkeypatch, _CapturingSession)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.login("user+a@sut.ru", "p&ss#1 x")

    asyncio.run(scenario())

    auth_url, auth_kwargs = next(entry for s in captured for entry in s.posts)
    assert "users=" not in auth_url
    assert "parole=" not in auth_url
    assert auth_kwargs["data"] == {"users": "user+a@sut.ru", "parole": "p&ss#1 x"}
    assert auth_kwargs["headers"]["X-Requested-With"] == "XMLHttpRequest"


# --- get_raw_timetable: переавторизация --------------------------------------

class _ExpiredSessionStub(_FakeLoginSession):
    """ClientSession, чей GET всегда отдаёт страницу истёкшей сессии."""

    ERR = "У Вас нет прав доступа. Или необходимо перезагрузить приложение.."

    def get(self, url, **kwargs):
        self.gets.append(url)
        return _FakeResponse(200, type(self).ERR)


class _LoginNoRedirectStub(_FakeLoginSession):
    """ClientSession, чей GET всегда отдаёт редирект на login=no."""

    def get(self, url, **kwargs):
        self.gets.append(url)
        return _FakeResponse(200, "<html>index.php?login=no</html>")


def test_get_raw_timetable_raises_on_expired_session(monkeypatch):
    """get_raw_timetable сам бросает ValueError на ERR_MSG — единая точка
    обнаружения истёкшей сессии для ВСЕХ вызывающих (get_timetable,
    get_current_lesson_details, click_start_lesson...), а не только для
    click_start_lesson, который раньше проверял это отдельно."""
    _patch_session(monkeypatch, _ExpiredSessionStub)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_raw_timetable()

    with pytest.raises(ValueError, match="Session expired"):
        asyncio.run(scenario())


def test_get_raw_timetable_raises_on_login_no_redirect(monkeypatch):
    """Второй сигнал истёкшей сессии (помимо ERR_MSG) — редирект на login=no.
    Раньше это проверял только click_start_lesson; get_current_lesson_details/
    get_upcoming_start_lesson_details не находили <table> в этом HTML и тихо
    отдавали None — неотличимо от «пары сегодня нет», переавторизация никогда
    не запускалась."""
    _patch_session(monkeypatch, _LoginNoRedirectStub)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_raw_timetable()

    with pytest.raises(ValueError, match="login=no"):
        asyncio.run(scenario())


class _BadGatewayStub(_FakeLoginSession):
    """ClientSession, чей GET всегда отдаёт 502 от прокси."""

    def get(self, url, **kwargs):
        self.gets.append(url)
        return _FakeResponse(502, "<html><title>502 Bad Gateway</title></html>")


def test_get_raw_timetable_raises_on_http_error_and_keeps_last_good_page(monkeypatch):
    """Регрессия: прокси отвечал 502 (30 раз за неделю 28.11–05.12) — страница
    ошибки кэшировалась как расписание, gate читал в ней «пары сегодня нет» и
    молча пропускал клик: ни отметки, ни предупреждения. Ответ >= 400 — это
    «ЛК недоступен» (LKUnavailable, не ValueError: сессия тут ни при чём), а
    последняя удачная страница остаётся для last_known_lesson_details."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    _patch_session(monkeypatch, _BadGatewayStub)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        api._raw_timetable_cache_html, api._raw_timetable_cache_ts = "<html>good</html>", 1.0
        with pytest.raises(lk_client.LKUnavailable, match="502"):
            await api.get_raw_timetable()
        return api._raw_timetable_cache_html

    assert asyncio.run(scenario()) == "<html>good</html>"
    assert not issubclass(lk_client.LKUnavailable, ValueError)


# --- last_known_lesson_details: пара по последней удачной странице ----------

def test_last_known_lesson_details_answers_from_last_good_page(monkeypatch, load_fixture):
    """Когда ЛК не отвечает, есть ли пара — решаем по последней удачно
    загруженной странице текущей недели. Она переживает и 30-секундный кэш,
    и последующий сбой сети."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    page = load_fixture("raspisanie_today.html").encode("utf-8")
    _patch_session(monkeypatch, _scripted_session_cls([_FlakyResponse(200, page)], []))
    monday_pair_3 = datetime(2026, 5, 18, 13, 30)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        assert api.last_known_lesson_details(monday_pair_3, 2) is None  # страницы ещё нет
        await api.get_raw_timetable()
        api._raw_timetable_cache_ts = 0  # кэш протух…
        _patch_session(monkeypatch, _scripted_session_cls([ConnectionError("прокси")] * 3, []))
        with pytest.raises(ConnectionError):  # …а ЛК лежит
            await api.get_raw_timetable()
        return api

    api = asyncio.run(scenario())

    assert api.last_known_lesson_details(monday_pair_3, 2)["subject"] == "Базы данных"
    # 18.05 на странице есть, 7-й пары в нём нет — «пары нет».
    assert api.last_known_lesson_details(datetime(2026, 5, 18, 20, 30), 6) is False
    # 20.05 на странице нет — «неизвестно».
    assert api.last_known_lesson_details(datetime(2026, 5, 20, 9, 30), 0) is None


# --- get_timetable(week_offset=...): следующая/предыдущая неделя ------------

def test_get_timetable_with_offset_uses_current_plus_offset_not_first_week(monkeypatch):
    """Регресс: базовый BonchAPI.get_timetable считает
    desired_week = current_week + week_offset + self._first_week. С реальными
    данными (current_week=1, _first_week=23) это уводило «следующую неделю»
    на week=25 — несуществующую неделю почти на год вперёд, вместо
    настоящей next-недели week=2 (проверено вручную на живом расписании:
    week=2 у сайта — это буквально текст «Следующая» на странице week=1).
    Наше переопределение считает просто current_week + week_offset, как и
    сам сайт в своей пагинации.
    """
    requested_weeks = []

    async def fake_get_raw_timetable(self, week_number=False):
        requested_weeks.append(week_number)
        return f"html-for-week-{week_number}"

    async def fake_get_week(html):
        return 1  # «текущая неделя» с week_number=False парсится как 1

    async def fake_get_my_lessons(html):
        return [html]

    monkeypatch.setattr(lk_client.DebuggableBonchAPI, "get_raw_timetable", fake_get_raw_timetable)
    monkeypatch.setattr(lk_client.parser, "get_week", fake_get_week)
    monkeypatch.setattr(lk_client.parser, "get_my_lessons", fake_get_my_lessons)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        # Если бы _first_week использовался в формуле (как в базовом классе),
        # результат увело бы на week=1+1+23=25 вместо правильного week=2.
        api._first_week = 23
        return await api.get_timetable(week_offset=1)

    result = asyncio.run(scenario())

    assert requested_weeks == [False, 2]
    assert result == ["html-for-week-2"]


def test_get_timetable_without_offset_uses_get_my_lessons_directly(monkeypatch):
    """week_offset=0/False — как и раньше, без пересчёта недели."""
    async def fake_get_raw_timetable(self, week_number=False):
        return f"html-for-week-{week_number}"

    async def fake_get_my_lessons(html):
        return [html]

    monkeypatch.setattr(lk_client.DebuggableBonchAPI, "get_raw_timetable", fake_get_raw_timetable)
    monkeypatch.setattr(lk_client.parser, "get_my_lessons", fake_get_my_lessons)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_timetable(week_offset=0)

    result = asyncio.run(scenario())

    assert result == ["html-for-week-False"]


def test_click_start_lesson_raises_when_session_expired(monkeypatch):
    """click_start_lesson на ERR_MSG бросает ValueError — сигнал переавторизоваться."""
    _patch_session(monkeypatch, _ExpiredSessionStub)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.click_start_lesson(user_id=1)

    try:
        asyncio.run(scenario())
        raised = False
    except ValueError:
        raised = True
    assert raised is True


# --- сообщения ЛК (перенесены из public_timetable в A.1.2) -------------------

class _FakeMessageSession:
    """ClientSession для методов сообщений: GET кабинета — прогрев, остальное — page_text."""

    page_text = "<html></html>"
    post_text = "{}"

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        if url.rstrip("/").endswith("cabinet"):
            return _FakeResponse(200, "<html>cabinet</html>")
        return _FakeResponse(200, type(self).page_text)

    def post(self, url, **kwargs):
        return _FakeResponse(200, type(self).post_text)


def test_get_messages_page_returns_empty_on_php_error(monkeypatch):
    cls = type("_PhpErrorSession", (_FakeMessageSession,), {"page_text": "ERRNO: 1 Undefined index"})
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_messages_page(1)

    assert asyncio.run(scenario()) == {'messages': [], 'total_pages': 1}


def test_get_messages_page_returns_empty_on_network_error(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)

    class _BrokenSession(_FakeMessageSession):
        def get(self, url, **kwargs):
            raise ConnectionError("сеть недоступна")

    _patch_session(monkeypatch, _BrokenSession)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_messages_page(1)

    assert asyncio.run(scenario()) == {'messages': [], 'total_pages': 1}


def test_get_messages_page_raises_session_expired_on_login_no_stub(monkeypatch):
    """Регрессия: без живой сессии message.php отдаёт короткий <script> с
    редиректом на index.php?login=no. Раньше он разбирался как пустой ящик —
    опрос неделями молча рапортовал «новых нет» вместо повторного входа."""
    stub = '<script>window.location.href="https://lk.sut.ru/index.php?login=no";</script>'
    _patch_session(monkeypatch, type("_StubSession", (_FakeMessageSession,), {"page_text": stub}))

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_messages_page(1)

    with pytest.raises(lk_client.SessionExpired, match="Session expired"):
        asyncio.run(scenario())


def test_get_message_raises_session_expired_on_err_msg(monkeypatch):
    """sendto2.php без живой сессии отдаёт ERR_MSG вместо JSON — раньше это
    открывалось как пустое письмо «Без названия»."""
    _patch_session(monkeypatch, type(
        "_ErrSession", (_FakeMessageSession,),
        {"post_text": "У Вас нет прав доступа. Или необходимо перезагрузить приложение.."},
    ))

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_message("123")

    with pytest.raises(lk_client.SessionExpired, match="Session expired"):
        asyncio.run(scenario())


def test_get_message_json_with_login_no_link_is_live_session(monkeypatch):
    """JSON письма — признак живой сессии, даже если в тексте ссылка с login=no."""
    _patch_session(monkeypatch, type(
        "_JsonSession", (_FakeMessageSession,),
        {"post_text": '{"name": "Тема", "annotation": "вход: lk.sut.ru/cabinet/?login=no"}'},
    ))

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_message("123")

    assert asyncio.run(scenario())["name"] == "Тема"


def test_get_message_parses_json_and_unescapes_html(monkeypatch):
    cls = type(
        "_JsonMessageSession", (_FakeMessageSession,),
        {"post_text": '{"name": "&lt;Тема&gt;", "annotation": "&amp;текст"}'},
    )
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_message("123")

    result = asyncio.run(scenario())
    assert result["name"] == "<Тема>"
    assert result["annotation"] == "&текст"


# --- _lk_fetch: ретраи и устойчивое чтение (задача A.1) ----------------------

class _FlakyResponse:
    """Ответ aiohttp для _lk_fetch: статус + сырое тело (bytes), читается read()."""

    def __init__(self, status=200, body=b"OK"):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        return self._body

    async def text(self, encoding=None, errors="strict"):
        return self._body.decode(encoding or "utf-8", errors=errors)


class _ScriptedSession:
    """session, чьи GET/POST отыгрывают заданный сценарий шагов.

    Шаг — исключение (поднимается) либо _FlakyResponse (возвращается).
    """

    def __init__(self, steps):
        self._steps = list(steps)
        self.calls = 0
        self.urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _next(self, url, **kwargs):
        self.calls += 1
        self.urls.append(url)
        step = self._steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def get(self, url, **kwargs):
        return self._next(url, **kwargs)

    def post(self, url, **kwargs):
        return self._next(url, **kwargs)


def _scripted_session_cls(steps, sink):
    """Класс ClientSession-заглушки: каждый инстанс отыгрывает `steps`, кладётся в `sink`."""

    class _Cls(_ScriptedSession):
        def __init__(self, **kwargs):
            super().__init__(list(steps))
            sink.append(self)

    return _Cls


def test_lk_fetch_retries_network_error_then_succeeds(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    session = _ScriptedSession([ConnectionError("blip"), _FlakyResponse(200, b"OK")])

    status, text = asyncio.run(lk_client._lk_fetch(session, "GET", "https://lk"))

    assert (status, text) == (200, "OK")
    assert session.calls == 2  # одна неудача + успешный повтор


def test_lk_fetch_retries_server_error_then_succeeds(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    session = _ScriptedSession([
        _FlakyResponse(503, b""), _FlakyResponse(503, b""), _FlakyResponse(200, b"OK"),
    ])

    status, text = asyncio.run(lk_client._lk_fetch(session, "GET", "https://lk"))

    assert status == 200
    assert session.calls == 3


def test_lk_fetch_raises_after_exhausting_retries(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    session = _ScriptedSession([ConnectionError("x")] * 3)

    with pytest.raises(OSError):
        asyncio.run(lk_client._lk_fetch(session, "GET", "https://lk"))
    assert session.calls == 3  # повторяли, но все попытки провалились


def test_lk_fetch_returns_last_5xx_after_exhausting_retries(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    session = _ScriptedSession([_FlakyResponse(503, b"err")] * 3)

    status, _ = asyncio.run(lk_client._lk_fetch(session, "GET", "https://lk"))

    assert status == 503  # после исчерпания повторов отдаём последний ответ


def test_lk_fetch_decodes_broken_body_without_crash(monkeypatch):
    """Битое тело (не UTF-8) не роняет запрос в UnicodeDecodeError."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    session = _ScriptedSession([_FlakyResponse(200, b"\xff\xfe broken")])

    status, text = asyncio.run(lk_client._lk_fetch(session, "GET", "https://lk"))

    assert status == 200
    assert isinstance(text, str)


def test_lk_fetch_skips_body_when_read_body_false():
    """read_body=False — тело НЕ вычитывается (этапам логина нужен только статус).

    Регрессия A.1: страница ЛК после входа (?login=yes) большая/отдаётся
    медленно, response.read() на ней висел до таймаута — а тело там не нужно.
    """
    class _ExplodingReadResponse(_FlakyResponse):
        async def read(self):
            raise AssertionError("read() не должен вызываться при read_body=False")

    session = _ScriptedSession([_ExplodingReadResponse(200, b"unused")])

    status, text = asyncio.run(
        lk_client._lk_fetch(session, "GET", "https://lk", read_body=False)
    )

    assert status == 200
    assert text == ""


# --- login: устойчивость к сетевому сбою (частичный сбой) --------------------

def test_login_succeeds_after_transient_network_error(monkeypatch):
    """Разовый сетевой сбой на первом запросе входа не валит логин — он повторяется."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)

    class _FlakyLoginSession(_FakeLoginSession):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._first_get = True

        def get(self, url, **kwargs):
            if self._first_get:
                self._first_get = False
                raise ConnectionError("разовый сбой сети")
            self.gets.append(url)
            return _FakeResponse(200, "<html>cabinet</html>")

    assert _run_login(_FlakyLoginSession, monkeypatch) is True


# --- сообщения ЛК: ретраи при сетевом сбое (A.1) -----------------------------

def _connector_error(msg="отказ соединения"):
    """Строит aiohttp.ClientConnectorError — «доотправочный» сбой (запрос не ушёл)."""
    from aiohttp.client_reqrep import ConnectionKey

    key = ConnectionKey(host="lk.sut.ru", port=443, is_ssl=True, ssl=None,
                        proxy=None, proxy_auth=None, proxy_headers_hash=None)
    return aiohttp.ClientConnectorError(key, OSError(msg))


def test_get_messages_page_retries_transient_error_no_false_empty(monkeypatch):
    """Разовый сетевой сбой при опросе сообщений повторяется — ложного «нет сообщений» нет."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    cls = _scripted_session_cls(
        [ConnectionError("blip"), _FlakyResponse(200, b"<html></html>")], sink)
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_messages_page(2)

    asyncio.run(scenario())
    assert sink[0].calls == 2  # сбой + успешный повтор, а не «пустой» результат из except


def test_get_message_retries_transient_error(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    cls = _scripted_session_cls(
        [ConnectionError("blip"),
         _FlakyResponse(200, '{"name": "Тема"}'.encode("utf-8"))], sink)
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_message("123")

    result = asyncio.run(scenario())
    assert sink[0].calls == 2
    assert result["name"] == "Тема"


def test_lk_search_recipients_retries_transient_error(monkeypatch):
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    cls = _scripted_session_cls(
        [ConnectionError("blip"), _FlakyResponse(200, b"<html></html>")], sink)
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await lk_messages.lk_search_recipients(api, "Иванов")

    asyncio.run(scenario())
    assert sink[0].calls == 2


def test_lk_send_message_retries_pre_send_failure(monkeypatch):
    """«Доотправочный» сбой (соединение не установлено) безопасно повторяется."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    cls = _scripted_session_cls([_connector_error(), _FlakyResponse(200, b"")], sink)
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await lk_messages.lk_send_message(api, 42, "Тема", "Текст")

    assert asyncio.run(scenario()) is True
    assert sink[0].calls == 2


def test_lk_send_message_does_not_retry_ambiguous_failure(monkeypatch):
    """Неоднозначный сбой после отправки НЕ ретраится — иначе создаётся дубль сообщения."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    cls = _scripted_session_cls(
        [ConnectionError("оборвалось после POST"), _FlakyResponse(200, b"")], sink)
    _patch_session(monkeypatch, cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await lk_messages.lk_send_message(api, 42, "Тема", "Текст")

    assert asyncio.run(scenario()) is False
    assert sink[0].calls == 1  # ровно одна попытка — дубль не создаётся


# --- запись в ЛК без живой сессии: SessionExpired, повтор — в fresh_call -------

# Ответ ЛК на запрос без живой сессии: <script> с редиректом на login=no или ERR_MSG.
_LOGIN_STUBS = [
    b"<script>window.location.href='https://lk.sut.ru/cabinet/?login=no';</script>",
    lk_client.ERR_MSG.encode("utf-8"),
]


class _UploadResponse(_FlakyResponse):
    """Ответ на загрузку вложения: lk_upload_file зовёт raise_for_status()."""

    def raise_for_status(self):
        pass


@pytest.mark.parametrize("stub", _LOGIN_STUBS, ids=["login_no", "err_msg"])
@pytest.mark.parametrize("call", ["send", "search", "upload"])
def test_lk_write_raises_session_expired_on_login_stub(monkeypatch, tmp_path, stub, call):
    """Заглушка входа вместо ответа — ЛК ничего не принял: сообщение не ушло,
    файл не загружен, поиск не выполнен. Раньше это читалось как «не
    отправилось» / «никого не нашли» и повторного входа не было; теперь —
    SessionExpired, по которому fresh_call входит заново и повторяет."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    response = _UploadResponse(200, stub) if call == "upload" else _FlakyResponse(200, stub)
    _patch_session(monkeypatch, _scripted_session_cls([response], sink))
    attachment = tmp_path / "отчёт.pdf"
    attachment.write_bytes(b"%PDF")

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        if call == "send":
            return await lk_messages.lk_send_message(api, 42, "Тема", "Текст")
        if call == "search":
            return await lk_messages.lk_search_recipients(api, "Иванов")
        return await lk_messages.lk_upload_file(api, str(attachment))

    with pytest.raises(lk_client.SessionExpired):
        asyncio.run(scenario())
    assert sink[0].calls == 1


def test_lk_send_message_5xx_is_failure_without_retry(monkeypatch):
    """5xx после отправки — не заглушка входа: могло и уйти. Ни повтора, ни
    SessionExpired — честный False, чтобы не было дубля."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    _patch_session(monkeypatch, _scripted_session_cls(
        [_FlakyResponse(502, b"Bad Gateway"), _FlakyResponse(200, b"")], sink))

    async def scenario():
        return await lk_messages.lk_send_message(lk_client.DebuggableBonchAPI(), 42, "Тема", "Текст")

    assert asyncio.run(scenario()) is False
    assert sink[0].calls == 1


# --- «Файлы группы»: страница списка -----------------------------------------

_GROUP_FILES_URL = "https://lk.sut.ru/cabinet/project/cabinet/forms/files_group_pr.php"


def _get_group_files_page(monkeypatch, response, page=1):
    """Грузит страницу «Файлов группы» через заглушку; возвращает (html, URL запросов)."""
    monkeypatch.setattr(lk_client, "_LK_RETRY_BACKOFF_SEC", 0)
    sink = []
    _patch_session(monkeypatch, _scripted_session_cls([response], sink))

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        return await api.get_group_files_page(page)

    return asyncio.run(scenario()), sink[0].urls


def test_get_group_files_page_returns_html_of_first_page(monkeypatch, load_fixture):
    page = load_fixture("group_files.html")

    html, urls = _get_group_files_page(monkeypatch, _FlakyResponse(200, page.encode("utf-8")))

    assert html == page
    assert urls == [_GROUP_FILES_URL]


def test_get_group_files_page_requests_page_n(monkeypatch, load_fixture):
    page = load_fixture("group_files.html").encode("utf-8")

    _, urls = _get_group_files_page(monkeypatch, _FlakyResponse(200, page), page=3)

    assert urls == [f"{_GROUP_FILES_URL}?page=3"]


def test_get_group_files_page_raises_session_expired_on_login_no_stub(monkeypatch):
    """Без живой сессии ЛК отдаёт короткий <script> с редиректом на login=no,
    как и message.php, — это не «пустой список», а повод войти заново."""
    stub = b'<script>window.location.href="https://lk.sut.ru/index.php?login=no";</script>'

    with pytest.raises(lk_client.SessionExpired, match="Session expired"):
        _get_group_files_page(monkeypatch, _FlakyResponse(200, stub))


def test_get_group_files_page_raises_session_expired_on_err_msg(monkeypatch):
    with pytest.raises(lk_client.SessionExpired):
        _get_group_files_page(monkeypatch, _FlakyResponse(200, lk_client.ERR_MSG.encode("utf-8")))


def test_get_group_files_page_raises_lk_unavailable_on_http_error(monkeypatch):
    with pytest.raises(lk_client.LKUnavailable, match="404"):
        _get_group_files_page(monkeypatch, _FlakyResponse(404, b"Not Found"))


# --- скачивание файла ЛК -----------------------------------------------------

class _FakeFileResponse:
    """Ответ aiohttp для download_lk_file: тело отдаётся кусками через content.iter_chunked."""

    def __init__(self, status=200, body=b"", content_length=None):
        self.status = status
        self.content_length = content_length
        self.content = self
        self._body = body
        self.chunks_read = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def iter_chunked(self, size):
        for start in range(0, len(self._body), size):
            self.chunks_read += 1
            yield self._body[start:start + size]


def _download(monkeypatch, response, url="https://lk.sut.ru/cabinet/ini/subconto/sendto/101/7/f"):
    """Скачивает файл через заглушку; возвращает (байты, [(url, kwargs) запросов])."""
    gets = []

    class _FileSession:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            gets.append((url, kwargs))
            return response

    _patch_session(monkeypatch, _FileSession)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()
        api.cookies = {"PHPSESSID": "live"}
        return await api.download_lk_file(url)

    return asyncio.run(scenario()), gets


def test_download_lk_file_returns_bytes_with_session_cookies(monkeypatch):
    data, gets = _download(monkeypatch, _FakeFileResponse(200, b"%PDF-1.7 binary"))

    assert data == b"%PDF-1.7 binary"
    url, kwargs = gets[0]
    assert url == "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/7/f"
    assert kwargs["cookies"] == {"PHPSESSID": "live"}


def test_download_lk_file_too_large_by_content_length_is_not_read(monkeypatch):
    """Больше 50 МБ Bot API в sendDocument не примет — такой файл даже не читаем."""
    assert lk_client.LK_FILE_MAX_BYTES == 50 * 1024 * 1024
    response = _FakeFileResponse(200, b"x", content_length=lk_client.LK_FILE_MAX_BYTES + 1)

    with pytest.raises(lk_client.FileTooLarge):
        _download(monkeypatch, response)
    assert response.chunks_read == 0


def test_download_lk_file_stops_reading_past_limit(monkeypatch):
    """Без Content-Length предел ловится по ходу чтения — дальше не читаем."""
    monkeypatch.setattr(lk_client, "LK_FILE_MAX_BYTES", 100)
    response = _FakeFileResponse(200, b"x" * (4 * 64 * 1024))

    with pytest.raises(lk_client.FileTooLarge):
        _download(monkeypatch, response)
    assert response.chunks_read == 1


def test_download_lk_file_raises_session_expired_on_login_no_stub(monkeypatch):
    stub = b'<script>window.location.href="https://lk.sut.ru/index.php?login=no";</script>'

    with pytest.raises(lk_client.SessionExpired, match="Session expired"):
        _download(monkeypatch, _FakeFileResponse(200, stub))


def test_download_lk_file_raises_session_expired_on_err_msg_in_cp1251(monkeypatch):
    """Страницы ЛК — в cp1251; заглушка ERR_MSG вместо файла приходит так же."""
    with pytest.raises(lk_client.SessionExpired):
        _download(monkeypatch, _FakeFileResponse(200, lk_client.ERR_MSG.encode("cp1251")))


def test_download_lk_file_raises_lk_unavailable_on_http_error(monkeypatch):
    with pytest.raises(lk_client.LKUnavailable, match="502"):
        _download(monkeypatch, _FakeFileResponse(502, b"Bad Gateway"))


# --- download_lk_file: файл кусками мимо заморозки ТСПУ -------------------------

_TSPU_LIMIT = 16 * 1024  # 06.12: ответ ЛК через прокси встаёт примерно на 16 КБ


class _FileResponse:
    """Ответ ЛК с файлом через прокси: тело длиннее 16 КБ (или None) зависает, как под ТСПУ."""

    def __init__(self, status, body, content_range=None):
        self.status = status
        self._body = body
        self.headers = {"Content-Range": content_range} if content_range else {}
        self.content_length = None if body is None else len(body)
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def iter_chunked(self, size):
        body = self._body or b""
        for start in range(0, min(len(body), _TSPU_LIMIT), size):
            yield body[start:min(start + size, _TSPU_LIMIT)]
        if self._body is None or len(self._body) > _TSPU_LIMIT:
            raise asyncio.TimeoutError

    async def read(self):
        return b"".join([chunk async for chunk in self.iter_chunked(64 * 1024)])


def _lk_file_session(data, *, stall_once=(), honour_range=True):
    """
    ЛК с файлом data: с Range отдаёт кусок (206), без — весь файл (200).
    Кусок, начало которого в stall_once, один раз зависает. Возвращает класс
    сессии и журнал заголовков Range всех запросов.
    """
    asked, stalls = [], set(stall_once)

    class _Session(_FakeLoginSession):
        def get(self, url, headers=None, **kwargs):
            rng = (headers or {}).get("Range")
            asked.append(rng)
            if not (rng and honour_range):
                return _FileResponse(200, data)
            start, end = (int(x) for x in rng.removeprefix("bytes=").split("-"))
            if start in stalls:  # заголовки пришли, тело встало
                stalls.discard(start)
                return _FileResponse(206, None, f"bytes {start}-{end}/{len(data)}")
            body = data[start:end + 1]
            return _FileResponse(206, body, f"bytes {start}-{start + len(body) - 1}/{len(data)}")

    return _Session, asked


def _download_pieces(monkeypatch, session_cls):
    _patch_session(monkeypatch, session_cls)

    async def scenario():
        api = lk_client.DebuggableBonchAPI()  # CookieJar нужен работающий цикл
        return await api.download_lk_file("https://lk.sut.ru/cabinet/ini/subconto/sendto/101/1/f.pdf")

    return asyncio.run(scenario())


_FILE = bytes(range(256)) * 300  # 76 800 байт — несколько кусков


def test_download_lk_file_comes_in_pieces_each_below_the_16_kb_freeze(monkeypatch):
    session, asked = _lk_file_session(_FILE)
    assert _download_pieces(monkeypatch, session) == _FILE
    sizes = [int(b) - int(a) + 1 for a, b in (r.removeprefix("bytes=").split("-") for r in asked)]
    assert len(asked) > 1 and max(sizes) < _TSPU_LIMIT


def test_download_lk_file_asks_again_for_a_piece_that_froze(monkeypatch):
    piece = getattr(lk_client, "LK_FILE_PIECE_BYTES", 12 * 1024)
    session, asked = _lk_file_session(_FILE, stall_once={piece})
    assert _download_pieces(monkeypatch, session) == _FILE
    assert asked.count(f"bytes={piece}-{2 * piece - 1}") == 2


def test_download_lk_file_refuses_an_oversized_file_after_one_request(monkeypatch):
    monkeypatch.setattr(lk_client, "LK_FILE_MAX_BYTES", len(_FILE) - 1)
    session, asked = _lk_file_session(_FILE)
    with pytest.raises(lk_client.FileTooLarge):
        _download_pieces(monkeypatch, session)
    assert len(asked) == 1


def test_download_lk_file_takes_a_small_file_whole_when_lk_ignores_range(monkeypatch):
    session, _ = _lk_file_session(_FILE[:5000], honour_range=False)
    assert _download_pieces(monkeypatch, session) == _FILE[:5000]
