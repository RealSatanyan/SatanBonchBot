"""Тесты BonchAPI из public_timetable.py: разбор времени, фильтры, JSON, неделя."""
import asyncio
import json
import logging

import pytest

from satanbonchbot.public_timetable import  BonchAPI


SAMPLE_TIMETABLE = {
    "ИКВ-11": [
        {
            "ФИО преподавателя": "Иванов И.И.", "Номер кабинета": "ауд. 401",
            "Номер недели": 1, "Номер дня недели": 1, "Время занятия": "13:00-14:35",
            "Предмет": "Физика",
        },
        {
            "ФИО преподавателя": "Иванов И.И.", "Номер кабинета": "ауд. 401",
            "Номер недели": 1, "Номер дня недели": 0, "Время занятия": "09:00-10:35",
            "Предмет": "Матанализ",
        },
    ],
    "ИКВ-12": [
        {
            "ФИО преподавателя": "Петров П.П.", "Номер кабинета": "ауд. 512",
            "Номер недели": 2, "Номер дня недели": 0, "Время занятия": "10:45-12:20",
            "Предмет": "Химия",
        },
    ],
}


# --- parse_lesson_time -------------------------------------------------------

def test_parse_lesson_time_extracts_start_time():
    assert BonchAPI.parse_lesson_time("13:00-14:35").strftime("%H:%M") == "13:00"


def test_parse_lesson_time_empty_returns_midnight():
    assert BonchAPI.parse_lesson_time("").strftime("%H:%M") == "00:00"
    assert BonchAPI.parse_lesson_time(None).strftime("%H:%M") == "00:00"


def test_parse_lesson_time_garbage_returns_midnight():
    assert BonchAPI.parse_lesson_time("не время").strftime("%H:%M") == "00:00"


# --- teacher_timetable -------------------------------------------------------

def test_teacher_timetable_collects_lessons_across_groups():
    lessons = BonchAPI.teacher_timetable(SAMPLE_TIMETABLE, "Иванов")
    assert len(lessons) == 2
    assert {l["Предмет"] for l in lessons} == {"Физика", "Матанализ"}


def test_teacher_timetable_sorted_by_week_day_time():
    lessons = BonchAPI.teacher_timetable(SAMPLE_TIMETABLE, "Иванов")
    keys = [(l["Номер недели"], l["Номер дня недели"]) for l in lessons]
    assert keys == sorted(keys)


def test_teacher_timetable_unknown_teacher_returns_empty():
    assert BonchAPI.teacher_timetable(SAMPLE_TIMETABLE, "Сидоров") == []


def test_teacher_timetable_caches_result_for_repeated_same_query():
    """Регрессия: полный линейный скан по всем занятиям всех групп (в проде —
    расписание всего вуза, ~58 МБ) повторялся заново на КАЖДЫЙ клик навигации
    по неделям для одного и того же преподавателя, блокируя event loop для
    всех пользователей ради уже посчитанного мгновение назад результата.
    Одинаковый timetable-объект + то же имя -> тот же объект-список, без
    пересчёта."""
    first = BonchAPI.teacher_timetable(SAMPLE_TIMETABLE, "Иванов")
    second = BonchAPI.teacher_timetable(SAMPLE_TIMETABLE, "Иванов")
    assert first is second


def test_teacher_timetable_cache_invalidated_by_new_timetable_object():
    """После рефреша расписания all_groups_timetable_cache — НОВЫЙ dict-объект
    (см. timetable_service.py), а старый больше никогда не запрашивается.
    Кэш на такой рефреш должен отдавать корректный (не устаревший) результат
    по новому объекту, а не молча переиспользовать старый список."""
    stale_cached = BonchAPI.teacher_timetable(SAMPLE_TIMETABLE, "Иванов")

    refreshed_timetable = {**SAMPLE_TIMETABLE, "ИКВ-13": [{
        "ФИО преподавателя": "Иванов И.И.", "Номер кабинета": "ауд. 700",
        "Номер недели": 3, "Номер дня недели": 2, "Время занятия": "16:30-18:05",
        "Предмет": "Новый предмет",
    }]}
    fresh = BonchAPI.teacher_timetable(refreshed_timetable, "Иванов")

    assert fresh is not stale_cached
    assert len(fresh) == len(stale_cached) + 1
    assert "Новый предмет" in {l["Предмет"] for l in fresh}


# --- classroom_timetable -----------------------------------------------------

def test_classroom_timetable_filters_by_room_substring():
    lessons = BonchAPI.classroom_timetable(SAMPLE_TIMETABLE, "401")
    assert len(lessons) == 2
    assert all("401" in l["Номер кабинета"] for l in lessons)


def test_classroom_timetable_unknown_room_returns_empty():
    assert BonchAPI.classroom_timetable(SAMPLE_TIMETABLE, "999") == []


def test_classroom_timetable_caches_result_for_repeated_same_query():
    """Тот же кэш, что и у teacher_timetable, для навигации по аудитории."""
    first = BonchAPI.classroom_timetable(SAMPLE_TIMETABLE, "401")
    second = BonchAPI.classroom_timetable(SAMPLE_TIMETABLE, "401")
    assert first is second


# --- _parse_id_name_pairs (делегат в parsers) --------------------------------

def test_parse_id_name_pairs_delegates():
    assert BonchAPI._parse_id_name_pairs("1,Физика;2,Химия") == {"1": "Физика", "2": "Химия"}


# --- format_output -----------------------------------------------------------

def test_format_output_empty_timetable():
    assert "Нет занятий" in BonchAPI.format_output([])


def test_format_output_no_lessons_for_requested_week():
    lesson = {"Номер недели": 1}
    assert "Нет занятий для недели 5" in BonchAPI.format_output([lesson], week_number=5)


# --- save_to_json / load_from_json -------------------------------------------

def test_save_and_load_json_roundtrip(tmp_path):
    path = str(tmp_path / "timetable.json")
    BonchAPI.save_to_json(SAMPLE_TIMETABLE, path)
    assert BonchAPI.load_from_json(path) == SAMPLE_TIMETABLE


def test_save_to_json_writes_valid_utf8(tmp_path):
    path = tmp_path / "tt.json"
    BonchAPI.save_to_json({"ИКВ-11": []}, str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "ИКВ-11" in data


def test_load_from_json_missing_file_returns_none(tmp_path):
    assert BonchAPI.load_from_json(str(tmp_path / "missing.json")) is None


# --- set_current_week --------------------------------------------------------

def test_current_week_zero_when_first_day_in_future():
    api = BonchAPI("2099-01-01")
    assert api.cur_week == 0


def test_constructor_parses_first_day():
    api = BonchAPI("2026-02-03")
    assert api.first_day.year == 2026
    assert api.first_day.month == 2
    assert api.first_day.day == 3


# --- _get_timetable_once: устойчивость к битому ответу -----------------------

class _FakeResponse:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        return self._body


class _FakeSession:
    def __init__(self, response):
        self._response = response

    def post(self, url, data=None):
        return self._response


def _get_once(response):
    api = BonchAPI("2026-02-03")
    api.groups_id = {"1": "ИКВ-11"}
    return asyncio.run(api._get_timetable_once(_FakeSession(response), "1", "1"))


def test_get_timetable_once_survives_non_utf8_body():
    """Тело, не декодируемое как UTF-8, не должно ронять разбор (UnicodeDecodeError)."""
    result = _get_once(_FakeResponse(200, b"\xff\xfe\x00\xc2\xc2 broken"))
    # Не падаем; битый ответ просто не распарсился в таблицу.
    assert result == "Расписание не найдено"


def test_get_timetable_once_non_200_returns_server_error():
    assert _get_once(_FakeResponse(503, b"")) == "Ошибка сервера"


def test_get_timetable_once_logs_failure_at_debug(caplog):
    """Сбой одной группы повторяется (get_timetable и проходы рефреша) — это
    DEBUG: ~50 тыс. таких WARNING в неделю вытесняли из лога всё остальное."""
    class _BrokenSession:
        def post(self, url, data=None):
            raise ConnectionError("cabinet.sut.ru не ответил")

    api = BonchAPI("2026-02-03")
    api.groups_id = {"1": "ИКВ-11"}
    with caplog.at_level(logging.DEBUG):
        result = asyncio.run(api._get_timetable_once(_BrokenSession(), "1", "1"))

    assert result == "Ошибка сервера"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(r.levelno == logging.DEBUG and "группы 1" in r.getMessage() for r in caplog.records)


def test_get_timetable_once_parses_valid_html(load_fixture):
    html = load_fixture("group_timetable.html")
    result = _get_once(_FakeResponse(200, html.encode("utf-8")))
    assert isinstance(result, list)
    assert len(result) == 4


# --- get_groups: защитное чтение списка факультетов/групп --------------------

import aiohttp  # noqa: E402


class _FakeGroupsResponse:
    """Ответ cabinet.sut.ru для get_groups: read() + raise_for_status()."""

    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        return self._body

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientError(f"HTTP {self.status}")


class _FakeGroupsSession:
    """Подменяет aiohttp.ClientSession в get_groups — всегда отдаёт заданный ответ."""

    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, data=None):
        return self._response


def _read_pairs(response):
    return asyncio.run(BonchAPI._read_id_name_pairs(response))


def test_read_id_name_pairs_parses_valid_body():
    result = _read_pairs(_FakeGroupsResponse(200, "1,Физика;2,Химия".encode("utf-8")))
    assert result == {"1": "Физика", "2": "Химия"}


def test_read_id_name_pairs_survives_non_utf8_body():
    """Битый ответ списка групп не должен ронять разбор (UnicodeDecodeError)."""
    result = _read_pairs(_FakeGroupsResponse(200, b"\xff\xfe\x00\xc2 broken"))
    assert result == {}


def test_read_id_name_pairs_handles_http_error():
    """HTTP-ошибка на списке групп гасится в пустой словарь, а не пробрасывается."""
    assert _read_pairs(_FakeGroupsResponse(503, b"")) == {}


def test_get_groups_survives_broken_faculties_response(monkeypatch):
    """Битый ответ на список факультетов → get_groups не падает с трейсбеком."""
    broken = _FakeGroupsResponse(200, b"\xff\xfe broken")
    monkeypatch.setattr(
        "satanbonchbot.public_timetable.aiohttp.ClientSession",
        lambda *a, **k: _FakeGroupsSession(broken),
    )
    api = BonchAPI("2026-02-03")
    asyncio.run(api.get_groups())
    assert api.groups_id == {}


def test_get_groups_keeps_previous_groups_when_response_broken(monkeypatch):
    """Битый ответ не затирает ранее загруженные группы."""
    broken = _FakeGroupsResponse(200, b"\xff\xfe broken")
    monkeypatch.setattr(
        "satanbonchbot.public_timetable.aiohttp.ClientSession",
        lambda *a, **k: _FakeGroupsSession(broken),
    )
    api = BonchAPI("2026-02-03")
    api.groups_id = {"7": "ИКВ-11"}
    asyncio.run(api.get_groups())
    assert api.groups_id == {"7": "ИКВ-11"}
