"""Тесты чистых парсеров (parsers.py).

Парсинг lk.sut.ru / cabinet.sut.ru хрупкий — при изменении вёрстки сайта
парсер ломается молча. Эти тесты фиксируют ожидаемое поведение: если разбор
сломается, тест упадёт явно, а не вернёт «0 групп без ошибки».
"""
from datetime import date, datetime

from satanbonchbot import parsers


# --- parse_id_name_pairs -----------------------------------------------------

def test_parse_id_name_pairs_basic():
    result = parsers.parse_id_name_pairs("1,Физика;2,Химия")
    assert result == {"1": "Физика", "2": "Химия"}


def test_parse_id_name_pairs_empty_input_returns_empty_dict():
    assert parsers.parse_id_name_pairs("") == {}
    assert parsers.parse_id_name_pairs(None) == {}


def test_parse_id_name_pairs_skips_malformed_chunks():
    # Чанк без запятой, пустое значение и лишние пробелы — отбрасываются.
    result = parsers.parse_id_name_pairs("  1 , Физика ;  плохо  ; 2, ;3,Химия")
    assert result == {"1": "Физика", "3": "Химия"}


def test_parse_id_name_pairs_keeps_comma_inside_name():
    # partition по первой запятой: запятая внутри названия остаётся в значении.
    result = parsers.parse_id_name_pairs("7,Группа, спецкурс")
    assert result == {"7": "Группа, спецкурс"}


# --- parse_week_number -------------------------------------------------------

def test_parse_week_number_from_h3_header(load_fixture):
    html = load_fixture("raspisanie_with_lessons.html")
    assert parsers.parse_week_number(html) == 15


def test_parse_week_number_empty_html_returns_zero():
    assert parsers.parse_week_number("") == 0


def test_parse_week_number_missing_header_returns_zero():
    assert parsers.parse_week_number("<html><body><p>нет недели</p></body></html>") == 0


def test_parse_week_number_fallback_to_page_text():
    # Нет h3/h2, но в тексте страницы есть "Неделя №7".
    html = "<html><body><div>Расписание. Неделя №7. Дальше...</div></body></html>"
    assert parsers.parse_week_number(html) == 7


# --- parse_week_start_date ---------------------------------------------------

def test_parse_week_start_date_from_h3_header(load_fixture):
    # Фикстура: "...неделя № 15 (18-05-2026 / 24-05-2026)" — 18-05-2026 понедельник.
    html = load_fixture("raspisanie_with_lessons.html")
    assert parsers.parse_week_start_date(html) == date(2026, 5, 18)


def test_parse_week_start_date_missing_header_returns_none():
    assert parsers.parse_week_start_date("<html><body><p>нет диапазона</p></body></html>") is None


def test_parse_week_start_date_empty_html_returns_none():
    assert parsers.parse_week_start_date("") is None
    assert parsers.parse_week_start_date(None) is None


# --- compute_first_day -------------------------------------------------------

def test_compute_first_day_from_week_and_monday():
    # Неделя №15, понедельник 18-05-2026 → FIRST_DAY на 15 недель раньше.
    assert parsers.compute_first_day(15, date(2026, 5, 18)) == date(2026, 2, 2)


def test_compute_first_day_week_one():
    # Неделя №1: FIRST_DAY на неделю раньше реального понедельника недели 1.
    assert parsers.compute_first_day(1, date(2026, 8, 31)) == date(2026, 8, 24)


# --- parse_week_param --------------------------------------------------------

def test_parse_week_param_from_bold_showweek(load_fixture):
    # Текущая неделя помечена <b> внутри ссылки showweek(38).
    html = load_fixture("raspisanie_with_lessons.html")
    assert parsers.parse_week_param(html) == 38


def test_parse_week_param_empty_html_returns_zero():
    assert parsers.parse_week_param("") == 0


def test_parse_week_param_fallback_to_open_zan():
    # Нет выделенной showweek-ссылки — берём week из open_zan(rasp, week).
    html = '<a onclick="open_zan(500, 42)">Начать занятие</a>'
    assert parsers.parse_week_param(html) == 42


def test_parse_week_param_fallback_to_raw_open_zan_regex():
    # Нет тегов <a> вообще — week_param берётся regex'ом по сырому HTML.
    html = '<script>var s = "open_zan(1, 77)";</script>'
    assert parsers.parse_week_param(html) == 77


def test_parse_week_param_no_data_returns_zero():
    assert parsers.parse_week_param("<html><body>нет недели</body></html>") == 0


# --- extract_start_lesson_ids ------------------------------------------------

def test_extract_start_lesson_ids_dedupes_and_filters(load_fixture):
    html = load_fixture("raspisanie_with_lessons.html")
    # 1001 встречается дважды -> схлопывается; update_zan(9999) не попадает.
    assert parsers.extract_start_lesson_ids(html) == ("1001", "1002")


def test_extract_start_lesson_ids_no_candidates(load_fixture):
    html = load_fixture("raspisanie_no_candidates.html")
    assert parsers.extract_start_lesson_ids(html) == ()


def test_extract_start_lesson_ids_empty_html():
    assert parsers.extract_start_lesson_ids("") == ()


def test_extract_start_lesson_ids_requires_button_text():
    # open_zan есть, но текст ссылки не «Начать занятие» — не кандидат.
    html = '<a onclick="open_zan(7, 1)">Что-то другое</a>'
    assert parsers.extract_start_lesson_ids(html) == ()


# --- extract_lesson_ids_fallback ---------------------------------------------

def test_extract_lesson_ids_fallback_from_knop_ids(load_fixture):
    html = load_fixture("raspisanie_with_lessons.html")
    assert parsers.extract_lesson_ids_fallback(html) == ("1001", "1002")


def test_extract_lesson_ids_fallback_no_knop_returns_empty(load_fixture):
    html = load_fixture("raspisanie_no_candidates.html")
    assert parsers.extract_lesson_ids_fallback(html) == ()


# --- parse_timetable_table ---------------------------------------------------

FIRST_DAY = datetime(2026, 2, 3)


def test_parse_timetable_table_missing_table_returns_message():
    assert parsers.parse_timetable_table("<html></html>", "ИКВ-11", FIRST_DAY) == "Расписание не найдено"


def test_parse_timetable_table_empty_html_returns_message():
    assert parsers.parse_timetable_table("", "ИКВ-11", FIRST_DAY) == "Расписание не найдено"


def test_parse_timetable_table_extracts_all_lessons(load_fixture):
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    # МатАнализ недели 1 и 2 (пн), Физика неделя 2 (ср), Информатика неделя 1 (пн).
    assert len(lessons) == 4


def test_parse_timetable_table_sorted_by_week_then_day(load_fixture):
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    keys = [(x["Номер недели"], x["Номер дня недели"]) for x in lessons]
    assert keys == sorted(keys)


def test_parse_timetable_table_lesson_fields(load_fixture):
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    matan = next(x for x in lessons if x["Предмет"] == "Математический анализ" and x["Номер недели"] == 1)
    assert matan["Группа"] == "ИКВ-11"
    assert matan["День недели"] == "Понедельник"
    assert matan["Номер занятия"] == "1"
    assert matan["Время занятия"] == "09:00-10:35"
    assert matan["Тип занятия"] == "лекция"
    assert matan["ФИО преподавателя"] == "Иванов И.И."
    assert matan["Номер кабинета"] == "401"
    # first_day + 1 неделя * 7 + день 0 = 2026-02-10
    assert matan["Число"] == "2026.02.10"


def test_parse_timetable_table_extracts_full_name_and_building(load_fixture):
    """Полное ФИО из title span.teacher и корпус из span.aud (задача B.1)."""
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    matan = next(x for x in lessons if x["Предмет"] == "Математический анализ" and x["Номер недели"] == 1)
    assert matan["ФИО преподавателя (полное)"] == "Иванов Иван Иванович"
    assert matan["Корпус"] == "Б22/1"


def test_parse_timetable_table_full_name_falls_back_when_no_title(load_fixture):
    """Без title у span.teacher полное ФИО — None, краткое остаётся."""
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    informatika = next(x for x in lessons if x["Предмет"] == "Информатика")
    assert informatika["ФИО преподавателя (полное)"] is None
    assert informatika["ФИО преподавателя"] == "Сидоров С.С."


def test_parse_timetable_table_building_none_when_aud_has_no_building(load_fixture):
    """span.aud без «;» — корпус None, номер кабинета — весь текст."""
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    informatika = next(x for x in lessons if x["Предмет"] == "Информатика")
    assert informatika["Номер кабинета"] == "100"
    assert informatika["Корпус"] is None


def test_parse_timetable_table_seventh_lesson_gets_fixed_time(load_fixture):
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    informatika = next(x for x in lessons if x["Предмет"] == "Информатика")
    assert informatika["Номер занятия"] == "7"
    assert informatika["Время занятия"] == "20:00-21:35"


def test_parse_timetable_table_expands_multiple_weeks(load_fixture):
    html = load_fixture("group_timetable.html")
    lessons = parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY)
    matan_weeks = sorted(x["Номер недели"] for x in lessons if x["Предмет"] == "Математический анализ")
    assert matan_weeks == [1, 2]


def test_parse_timetable_table_skips_non_numeric_weeks():
    # Некорректный номер недели не должен ронять разбор — занятие пропускается.
    html = """
    <table class="simple-little-table"><tbody>
      <tr>
        <td>1 (09:00-10:35)</td>
        <td>
          <div class="pair">
            <span class="subect"><strong>Физика</strong></span>
            <span class="weeks">(битоен)</span>
          </div>
        </td>
        <td></td><td></td><td></td><td></td><td></td>
      </tr>
    </tbody></table>
    """
    assert parsers.parse_timetable_table(html, "ИКВ-11", FIRST_DAY) == []


# --- _clean_teacher_full / _split_room_building (задача B.1) -----------------

def test_clean_teacher_full_strips_trailing_separator():
    assert parsers._clean_teacher_full("Иванов Иван Иванович; ") == "Иванов Иван Иванович"


def test_clean_teacher_full_joins_multiple_names():
    title = "Враге Евгения Викторовна; Астафьев Василий Вячеславович; "
    assert parsers._clean_teacher_full(title) == "Враге Евгения Викторовна; Астафьев Василий Вячеславович"


def test_clean_teacher_full_empty_returns_none():
    assert parsers._clean_teacher_full(None) is None
    assert parsers._clean_teacher_full("") is None
    assert parsers._clean_teacher_full("  ;  ") is None


def test_split_room_building_splits_room_and_building():
    assert parsers.split_room_building("131; Б22/1") == ("131", "Б22/1")


def test_split_room_building_no_building():
    assert parsers.split_room_building("ДОТ") == ("ДОТ", None)


def test_split_room_building_empty():
    assert parsers.split_room_building("") == ("", None)
    assert parsers.split_room_building(None) == (None, None)


# --- intern_strings (задача D.1) ---------------------------------------------

def test_intern_strings_dedups_equal_values():
    """Одинаковые строки из разных словарей становятся одним объектом."""
    a = parsers.intern_strings({"Предмет": "Высшая математика"})
    b = parsers.intern_strings({"Предмет": "Высшая " + "математика"})
    assert a["Предмет"] is b["Предмет"]  # один объект в памяти


def test_intern_strings_keeps_non_string_values():
    result = parsers.intern_strings({"Номер недели": 3, "Корпус": None, "Предмет": "Физика"})
    assert result == {"Номер недели": 3, "Корпус": None, "Предмет": "Физика"}


# --- parse_message_rows ------------------------------------------------------

def test_parse_message_rows_no_table_returns_empty():
    assert parsers.parse_message_rows("<html><body>пусто</body></html>") == []


def test_parse_message_rows_extracts_all_messages(load_fixture):
    messages = parsers.parse_message_rows(load_fixture("messages.html"))
    # Строка id="header" не начинается с tr_ и не попадает в результат.
    assert [m["id"] for m in messages] == ["3737509", "3737510", "3737511"]


def test_parse_message_rows_unread_message_fields(load_fixture):
    messages = parsers.parse_message_rows(load_fixture("messages.html"))
    unread = next(m for m in messages if m["id"] == "3737509")
    assert unread["title"] == "Важное объявление о сессии"
    assert unread["sender"] == "Деканат ИКСС"
    assert unread["is_unread"] is True
    assert unread["has_files"] is True


def test_parse_message_rows_date_with_time_from_small(load_fixture):
    """ЛК пишет дату как «18-05-2026 <small>09:15:00</small>» — раньше get_text
    склеивал её в «18-05-202609:15:00»."""
    messages = parsers.parse_message_rows(load_fixture("messages.html"))
    assert [m["date"] for m in messages] == ["18.05.2026 09:15", "17.05.2026 18:40", "16.05.2026 08:00"]


def test_parse_message_rows_date_without_time_kept():
    html = '<table id="mytable"><tr id="tr_1"><td>18.05.2026</td><td>Т</td><td></td><td>О</td></tr></table>'
    assert parsers.parse_message_rows(html)[0]["date"] == "18.05.2026"


def test_parse_message_rows_files_have_names_and_absolute_urls(load_fixture):
    """Имя файла — текст ссылки, URL — абсолютный: по нему файл скачивается,
    не открывая письмо (открытие отметило бы его прочитанным)."""
    messages = parsers.parse_message_rows(load_fixture("messages.html"))
    unread = next(m for m in messages if m["id"] == "3737509")
    assert unread["files"] == [
        {"name": "Расписание сессии.pdf",
         "url": "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/3737509/Raspisanie"},
        {"name": "Приложение.docx",
         "url": "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/3737509/Prilozhenie"},
    ]


def test_parse_message_rows_read_message_without_files(load_fixture):
    messages = parsers.parse_message_rows(load_fixture("messages.html"))
    read = next(m for m in messages if m["id"] == "3737510")
    assert read["is_unread"] is False
    assert read["has_files"] is False
    assert read["files"] == []


def test_parse_message_rows_applies_defaults_for_blank_cells(load_fixture):
    messages = parsers.parse_message_rows(load_fixture("messages.html"))
    blank = next(m for m in messages if m["id"] == "3737511")
    assert blank["title"] == "Без названия"
    assert blank["sender"] == "Неизвестно"


# --- parse_total_message_pages -----------------------------------------------

def test_parse_total_pages_from_count_text():
    # «1-20 из 658» -> ceil(658 / 20) = 33 страницы.
    html = "<center>Показано 1-20 из 658 сообщений</center>"
    assert parsers.parse_total_message_pages(html) == 33


def test_parse_total_pages_from_last_page_link():
    html = '<center><a onclick="show(\'page=35\'); return false; // >>">»</a></center>'
    assert parsers.parse_total_message_pages(html) == 35


def test_parse_total_pages_no_pagination_returns_one():
    assert parsers.parse_total_message_pages("<html><body>нет</body></html>") == 1
    assert parsers.parse_total_message_pages("") == 1


def test_parse_total_pages_single_page_fixture(load_fixture):
    # В фикстуре messages.html нет блока пагинации — значит одна страница.
    assert parsers.parse_total_message_pages(load_fixture("messages.html")) == 1


# --- parse_group_files («Файлы группы») ---------------------------------------

def test_parse_group_files_ids_newest_first_skipping_reply_rows(load_fixture):
    items = parsers.parse_group_files(load_fixture("group_files.html"))
    # Строки с формой ответа и шапка из <th> в результат не попадают.
    assert [i["id"] for i in items] == [5000203, 5000150, 5000101]


def test_parse_group_files_item_fields(load_fixture):
    item = parsers.parse_group_files(load_fixture("group_files.html"))[0]
    assert item["sender"] == "Петров Пётр Петрович"
    assert item["date"] == "23.11.2026 17:09"
    assert item["subject"] == "Основы схемотехники. Методичка к лабораторной"
    # <br> — перенос строки, переносы и отступы исходника — нет.
    assert item["text"] == "Добрый день!\nМетодичка к лабораторной №3 во вложении."


def test_parse_group_files_files_named_by_link_text(load_fixture):
    items = parsers.parse_group_files(load_fixture("group_files.html"))
    assert items[0]["files"] == [
        {"name": "Методичка_к_лабораторной_3.pdf",
         "url": "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/5000203/Metodichka_k_lab"},
        {"name": "Пример отчёта.docx",
         "url": "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/5000203/Primer"},
    ]
    assert [len(i["files"]) for i in items] == [2, 1, 3]


def test_parse_group_files_unread_by_bold_row(load_fixture):
    items = parsers.parse_group_files(load_fixture("group_files.html"))
    assert [i["unread"] for i in items] == [True, False, False]


def test_parse_group_files_dash_means_no_text(load_fixture):
    items = parsers.parse_group_files(load_fixture("group_files.html"))
    assert items[1]["text"] == ""
    assert items[2]["text"] == "Задачи к контрольной"


def test_parse_group_files_relative_link_made_absolute():
    html = ('<table><tr id="tr_7"><td>1</td><td>О</td><td>01-12-2026 <small>10:00:00</small></td>'
            '<td>Т</td><td>-</td><td><a href="/cabinet/ini/subconto/sendto/101/7/f">f.pdf</a></td>'
            '<td></td><td>Ответить</td></tr></table>')
    assert parsers.parse_group_files(html)[0]["files"] == [
        {"name": "f.pdf", "url": "https://lk.sut.ru/cabinet/ini/subconto/sendto/101/7/f"}]


def test_parse_group_files_no_rows_returns_empty():
    assert parsers.parse_group_files("") == []
    assert parsers.parse_group_files('<script>location.href="/index.php?login=no";</script>') == []


def test_parse_total_group_files_pages_from_pager(load_fixture):
    assert parsers.parse_total_group_files_pages(load_fixture("group_files.html")) == 3


def test_parse_total_group_files_pages_without_pager_is_one():
    assert parsers.parse_total_group_files_pages("<table></table>") == 1
    assert parsers.parse_total_group_files_pages("") == 1


# --- parse_recipients --------------------------------------------------------

def test_parse_recipients_extracts_id_name_pairs(load_fixture):
    recipients = parsers.parse_recipients(load_fixture("recipients.html"))
    assert recipients == [
        {"id": 101, "label": "Иванов Иван Иванович (id=101)"},
        {"id": 202, "label": "Петрова Анна Сергеевна (id=202)"},
    ]


def test_parse_recipients_empty_input_returns_empty_list():
    assert parsers.parse_recipients("") == []
    assert parsers.parse_recipients(None) == []


def test_parse_recipients_ignores_rows_without_id():
    html = "<td>Просто текст без идентификатора</td>"
    assert parsers.parse_recipients(html) == []


# --- message_html_to_text (текст письма ЛК) ----------------------------------

def test_message_html_to_text_unescapes_and_strips_tags():
    """Конвертер «📖 Открыть сообщение»: сущности раскодированы, теги убраны,
    переносы строк из самого текста письма остаются."""
    assert parsers.message_html_to_text("<p>Сдать лабу &laquo;№3&raquo;</p>\nБригады: 1&ndash;4") == (
        "Сдать лабу «№3»\nБригады: 1–4")


def test_message_html_to_text_empty():
    assert parsers.message_html_to_text("") == ""
    assert parsers.message_html_to_text(None) == ""
