"""Тесты привязки пользователь → учебная группа (задача C.0).

Группа определяется из ЛК (страница raspisanie.php) и хранится в users.group_name.
Нужна для уведомлений об изменении расписания (C.1).
"""
import asyncio
import logging

from satanbonchbot import db
from satanbonchbot import parsers
from satanbonchbot import timetable_cache
from satanbonchbot.login_service import  detect_user_group

# Та же страница, что видит пользователь после логина: несёт номер недели и
# её календарный диапазон в заголовке — источник автоопределения FIRST_DAY.
RASPISANIE_WITH_WEEK_HTML = """
<html><body>
<h3> Расписание занятий на неделю № 1 (24-08-2026 / 30-08-2026) </h3>
<table class="simple-little-table"><tbody></tbody></table>
</body></html>
"""


RASPISANIE_HTML = """
<html><body>
<table class="simple-little-table"><tbody></tbody></table>
<div><br>Ваши учебные группы по расписанию на текущий семестр:
  <b><a target="_blank"
        href="https://lk.sut.ru/cabinet/project/cabinet/forms/spisok_stud_sql.php?groups=56252">
    <b>ИБТС-41</b></a></b>
</div>
</body></html>
"""


def _groups_page(*names):
    """Страница raspisanie.php, где в блоке «Ваши учебные группы…» несколько групп."""
    links = ", ".join(
        f'<b><a target="_blank" href="https://lk.sut.ru/cabinet/project/cabinet/forms/'
        f'spisok_stud_sql.php?groups={9000 + i}"><b>{name}</b></a></b>'
        for i, name in enumerate(names)
    )
    return ("<html><body><div><br>Ваши учебные группы по расписанию на текущий семестр: "
            f"{links}</div></body></html>")


# --- parse_user_groups -------------------------------------------------------

def test_parse_user_groups_extracts_name():
    assert parsers.parse_user_groups(RASPISANIE_HTML) == ["ИБТС-41"]


def test_parse_user_groups_lists_every_group_in_page_order_without_duplicates():
    """На странице ЛК бывает несколько групп, и первая из них бывает чужой."""
    html = _groups_page("ТСТ-101", "ПРБ-22", "ТСТ-101")

    assert parsers.parse_user_groups(html) == ["ТСТ-101", "ПРБ-22"]


def test_parse_user_groups_empty_when_no_group_link():
    assert parsers.parse_user_groups("<html><body>нет группы</body></html>") == []


def test_parse_user_groups_empty_html():
    assert parsers.parse_user_groups("") == []
    assert parsers.parse_user_groups(None) == []


# --- db.get_user_group / set_user_group --------------------------------------

def test_user_group_none_by_default(temp_db):
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (1, 'e', 'p')")
    temp_db.commit()
    assert db.get_user_group(1) is None


def test_set_and_get_user_group(temp_db):
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (1, 'e', 'p')")
    temp_db.commit()

    db.set_user_group(1, "ИКВТ-21")

    assert db.get_user_group(1) == "ИКВТ-21"


# --- detect_user_group -------------------------------------------------------

class _FakeApi:
    def __init__(self, html):
        self._html = html

    async def get_raw_timetable(self):
        return self._html


def test_detect_user_group_stores_group(temp_db):
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (5, 'e', 'p')")
    temp_db.commit()

    asyncio.run(detect_user_group(5, _FakeApi(RASPISANIE_HTML)))

    assert db.get_user_group(5) == "ИБТС-41"


def test_detect_user_group_no_group_keeps_none(temp_db):
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (6, 'e', 'p')")
    temp_db.commit()

    asyncio.run(detect_user_group(6, _FakeApi("<html>пусто</html>")))

    assert db.get_user_group(6) is None


def _add_user(conn, user_id, group=None, manual=0):
    conn.execute(
        "INSERT INTO users (user_id, email, password, group_name, group_manual) VALUES (?, 'e', 'p', ?, ?)",
        (user_id, group, manual),
    )
    conn.commit()


def test_detect_user_group_never_overwrites_manual_group(temp_db):
    """Группу, заданную вручную (/group), определение по ЛК не трогает — ни при
    входе, ни при ежедневном переопределении."""
    _add_user(temp_db, 10, group="ПРБ-22", manual=1)

    asyncio.run(detect_user_group(10, _FakeApi(_groups_page("ТСТ-101"))))

    assert db.get_user_group(10) == "ПРБ-22"
    assert db.get_user_group_manual(10) is True


def test_detect_user_group_keeps_stored_group_found_among_several(temp_db, caplog):
    """Несколько групп на странице: сохранённая среди них — остаётся. Все
    найденные и оставленная — одной строкой INFO."""
    _add_user(temp_db, 11, group="ПРБ-22")

    with caplog.at_level(logging.INFO):
        asyncio.run(detect_user_group(11, _FakeApi(_groups_page("ТСТ-101", "ПРБ-22"))))

    assert db.get_user_group(11) == "ПРБ-22"
    lines = [r.getMessage() for r in caplog.records if "ТСТ-101" in r.getMessage()]
    assert len(lines) == 1
    assert "ПРБ-22" in lines[0].split("оставлена")[0] and "оставлена ПРБ-22" in lines[0]


def test_detect_user_group_takes_first_when_stored_group_is_gone(temp_db):
    """Сохранённой группы на странице нет (скажем, новый семестр) — как раньше, первая."""
    _add_user(temp_db, 12, group="ОЛД-11")

    asyncio.run(detect_user_group(12, _FakeApi(_groups_page("ТСТ-101", "ПРБ-22"))))

    assert db.get_user_group(12) == "ТСТ-101"


def test_detect_user_group_also_detects_first_day(temp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(timetable_cache, "FIRST_DAY_CACHE_FILE", tmp_path / "first_day.json")
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (8, 'e', 'p')")
    temp_db.commit()

    asyncio.run(detect_user_group(8, _FakeApi(RASPISANIE_WITH_WEEK_HTML)))

    assert timetable_cache.get_first_day() == "2026-08-17"


def test_detect_user_group_no_week_header_leaves_first_day_cache_untouched(temp_db, tmp_path, monkeypatch):
    cache_path = tmp_path / "first_day.json"
    monkeypatch.setattr(timetable_cache, "FIRST_DAY_CACHE_FILE", cache_path)
    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (9, 'e', 'p')")
    temp_db.commit()

    asyncio.run(detect_user_group(9, _FakeApi(RASPISANIE_HTML)))

    assert not cache_path.exists()


def test_detect_user_group_swallows_errors(temp_db):
    class _BrokenApi:
        async def get_raw_timetable(self):
            raise ConnectionError("ЛК недоступен")

    temp_db.execute("INSERT INTO users (user_id, email, password) VALUES (7, 'e', 'p')")
    temp_db.commit()

    # Не должно бросать исключение — определение группы не ломает вход.
    asyncio.run(detect_user_group(7, _BrokenApi()))

    assert db.get_user_group(7) is None
