"""Контроллер автоотметки занятий (задача 4.1, шаг 11).

Извлечён из main.py без изменения поведения. Содержит:
- `LessonController` — управляет фоновым циклом автоотметки и напоминаниями;
- `controllers` — реестр контроллеров {user_id: LessonController};
- `relogin` — повторный вход в ЛК при мёртвой сессии с паузой после неудачи
  (6 ч или 5 минут, `pause_relogin`), общий для цикла автоотметки и
  lk_messages.fresh_call (письма, файлы, расписание).

Направление зависимостей: lesson_controller -> lk_client / config / db /
security (вниз по слоям). Разделяемое изменяемое состояние lk_client.apis
и db.conn/db.cursor доступно через `import module; module.name`, чтобы подмена
в тестовых фикстурах была видна. Модуль НЕ импортирует main на уровне модуля —
цикла зависимостей нет.
"""
import asyncio
import logging
import time as time_module
from datetime import datetime, time
from pathlib import Path
from typing import Optional

import pytz

from satanbonchbot import db
from satanbonchbot import lk_client
from satanbonchbot.config import  LESSON_INTERVALS
from satanbonchbot.db import  get_notify_settings
from satanbonchbot.lk_client import  save_debug_dump
from satanbonchbot.security import  decrypt_password

# Реестр контроллеров автоотметки. Читается/пишется хэндлерами в main.py
# (auto_login_user, perform_login, меню автокликалки, on_shutdown) через
# модуль-квалифицированный доступ lesson_controller.controllers.
controllers = {}  # Словарь для хранения контроллеров

# Таймзона автоотметки. Вынесена на уровень модуля, чтобы цикл (start_lesson)
# и извлечённый тик (_run_tick) пользовались одним объектом.
MOSCOW_TZ = pytz.timezone('Europe/Moscow')

# Сколько проверок gate'а подряд в одной паре может упасть (ЛК не отвечает),
# прежде чем пользователя предупредят — один раз на пару (_note_gate_failure).
LK_DOWN_ALERT_TICKS = 2

# Пауза перед следующим автоматическим входом после неудачного (pause_relogin):
# ЛК отверг пароль (неверный или сменился) — 6 ч, чтобы не стучаться в ЛК
# заведомо плохим паролем (антибот); вход сорвался по таймауту, HTTP >= 400 или
# из-за прокси — 5 минут: раньше и это давало 6 ч, и сбой ночного опроса писем
# в 04:00 не пускал утреннюю автоотметку в ЛК до 10:00. Пауза одна на
# пользователя, кто бы ни заметил мёртвую сессию (цикл автоотметки или
# fresh_call); удачный вход (/login, автологин) её снимает.
# {user_id: time_module.monotonic() конца паузы}.
RELOGIN_BACKOFF_SEC = 6 * 3600
RELOGIN_RETRY_SEC = 5 * 60
_relogin_paused_until: dict[int, float] = {}

RELOGIN_FAILED_TEXT = (
    "⚠️ Сессия ЛК истекла, а войти заново не получилось — автоотметка сейчас не работает. "
    "Бот сам попробует войти снова позже. "
    "Если менял пароль от ЛК — выполни /login."
)


def pause_relogin(user_id: int, api) -> int:
    """
    Вход клиентом api не удался — пауза до следующего автоматического входа:
    RELOGIN_BACKOFF_SEC, если ЛК отверг пароль (api.login_refused), иначе
    RELOGIN_RETRY_SEC. Возвращает паузу в секундах.
    """
    pause = RELOGIN_BACKOFF_SEC if api.login_refused else RELOGIN_RETRY_SEC
    _relogin_paused_until[user_id] = time_module.monotonic() + pause
    return pause


async def relogin(user_id: int) -> Optional[lk_client.DebuggableBonchAPI]:
    """
    Заново входит в ЛК НОВЫМ клиентом, когда сессия мертва (SessionExpired).

    Удачно — подменяет клиент в lk_client.apis и в контроллере автоотметки
    (если он есть) и возвращает его. Неудачно — None и пауза (pause_relogin);
    пока она идёт, сразу None, без запроса в ЛК.

    Живёт здесь, а не в lk_messages: его зовут и цикл автоотметки, и
    lk_messages.fresh_call, а lesson_controller домен сообщений не импортирует.
    """
    paused_until = _relogin_paused_until.get(user_id)
    if paused_until is not None and time_module.monotonic() < paused_until:
        return None
    db.cursor.execute('SELECT email, password FROM users WHERE user_id = ?', (user_id,))
    result = db.cursor.fetchone()
    if not result:
        return None
    email, password = result
    api = lk_client.DebuggableBonchAPI()
    api.user_id = user_id  # в логах login() — user_id, не email
    if not await api.login(email, decrypt_password(password)):
        pause = pause_relogin(user_id, api)
        logging.warning("Повторный вход в ЛК для %s не удался — следующая попытка через %s мин",
                        user_id, pause // 60)
        return None
    lk_client.apis[user_id] = api
    controller = controllers.get(user_id)
    if controller is not None:
        controller.api = api
    logging.info("Сессия ЛК пользователя %s была мертва — вошёл заново", user_id)
    return api


class LessonController:
    def __init__(self, api, bot, user_id):
        self.api = api
        self.bot = bot
        self.user_id = user_id
        self.is_running = False
        self.task = None
        self.notified = False  # Флаг для отслеживания отправки уведомления
        self._last_success_lesson_key: Optional[str] = None
        self._last_upcoming_lesson_key: Optional[str] = None
        # «ЛК не отвечает»: пара текущей серии сбоев gate'а, их число подряд
        # и пара, о которой уже предупредили (см. _note_gate_failure).
        self._gate_fail_key: Optional[str] = None
        self._gate_failures = 0
        self._lk_down_alerted_key: Optional[str] = None
        self._lk_back_key: Optional[str] = None  # пара, в которой уже сказали «ЛК снова отвечает»
        # Мёртвый клиент, о котором уже предупредили «войти заново не вышло»
        # (см. _warn_relogin_failed).
        self._relogin_warned_api = None

        # Интервалы пар (начало и конец)
        self.lesson_intervals = LESSON_INTERVALS

    def _current_lesson_interval_index(self, now_time: time) -> Optional[int]:
        """
        Возвращает индекс интервала пары (0..6), если сейчас идёт пара, иначе None.
        """
        for i, (start_time, end_time) in enumerate(self.lesson_intervals):
            if self.is_time_between(start_time, end_time, now_time):
                return i
        return None

    def _upcoming_lesson_interval_index(
        self,
        now_dt: datetime,
        min_minutes_before_start: int = 9,
        max_minutes_before_start: int = 10,
    ) -> Optional[int]:
        """
        Возвращает индекс пары, если до её начала осталось от min до max минут.
        Нужен для стабильного напоминания "за 10 минут" с учётом минутного тика.
        """
        for i, (start_time, _end_time) in enumerate(self.lesson_intervals):
            # Используем дату now_dt и тот же TZ
            start_dt = datetime.combine(now_dt.date(), start_time, tzinfo=now_dt.tzinfo)
            delta_min = (start_dt - now_dt).total_seconds() / 60.0
            if min_minutes_before_start <= delta_min <= max_minutes_before_start:
                return i
        return None

    def is_time_between(self, start_time, end_time, now_time):
        """Проверка, находится ли текущее время в заданном интервале."""
        if start_time <= end_time:
            return start_time <= now_time <= end_time
        else:  # Интервал переходит через полночь
            return start_time <= now_time or now_time <= end_time

    def is_lesson_time(self, now_time):
        """Проверка, находится ли текущее время в интервале любой из пар."""
        for start_time, end_time in self.lesson_intervals:
            if self.is_time_between(start_time, end_time, now_time):
                return True
        return False

    async def _run_tick(self, now_dt: datetime) -> None:
        """Решающая логика одного тика автоотметки: напоминание о паре +
        клик/простой.

        Вынесено из start_lesson (C.1) — поведение тика дословно сохранено,
        цикл остаётся тонкой обёрткой. Тестируется явными сценариями.
        ValueError из click_start_lesson (истёкшая сессия) пробрасывается
        наверх — его обрабатывает цикл start_lesson.
        """
        now = now_dt.time()

        # Напоминание о начале пары (один раз на пару). Включение и
        # «за сколько минут» настраиваются пользователем в разделе «Профиль».
        # Диапазон (N-1)..N нужен из-за периодической проверки раз в минуту.
        notify_enabled, notify_minutes = get_notify_settings(self.user_id)
        upcoming_idx = self._upcoming_lesson_interval_index(
            now_dt,
            min_minutes_before_start=max(1, notify_minutes - 1),
            max_minutes_before_start=notify_minutes,
        ) if notify_enabled else None
        if upcoming_idx is not None:
            lesson_key = f"{now_dt.strftime('%Y-%m-%d')}_upcoming_{upcoming_idx}"
            if self._last_upcoming_lesson_key != lesson_key:
                try:
                    start_time, _end_time = self.lesson_intervals[upcoming_idx]
                    start_dt = datetime.combine(now_dt.date(), start_time, tzinfo=now_dt.tzinfo)
                    minutes_left = max(0, int((start_dt - now_dt).total_seconds() // 60))
                    human_idx = upcoming_idx + 1

                    details = await self.api.get_upcoming_start_lesson_details(
                        now_dt=now_dt,
                        target_pair_index=upcoming_idx,
                        window_minutes=notify_minutes,
                    )
                    # Интервалы пар (LESSON_INTERVALS) — это просто сетка времени.
                    # Уведомляем ТОЛЬКО если эта пара реально есть в расписании
                    # на сегодня (details найдены). Нет пары -> молчим, ключ не
                    # фиксируем, чтобы при сбое загрузки расписания был ретрай.
                    if not details:
                        logging.info(
                            "Пара %s в %s не отправлена: нет в расписании на сегодня (user_id=%s)",
                            human_idx,
                            now_dt.strftime("%H:%M"),
                            self.user_id,
                        )
                    else:
                        room = details.get("room") or "—"
                        subject = details.get("subject") or ""
                        teacher = details.get("teacher") or ""
                        subj_part = f"\n📚 {subject}" if subject else ""
                        room_part = f"\n🚪 Аудитория: {room}" if room and room != "—" else "\n🚪 Аудитория: —"
                        teacher_part = f"\n👨‍🏫 {teacher}" if teacher else ""
                        msg = (
                            f"🔔 Через {minutes_left} мин начнётся {human_idx}-я пара."
                            f"{subj_part}{room_part}{teacher_part}"
                        )

                        await self.bot.send_message(self.user_id, msg)
                        self._last_upcoming_lesson_key = lesson_key
                        logging.info(
                            "Отправлено напоминание о паре: user_id=%s, pair=%s, minutes_left=%s",
                            self.user_id,
                            human_idx,
                            minutes_left,
                        )
                except ValueError:
                    # Истёкшая сессия — не глотаем как обычный сбой напоминания,
                    # тот же аргумент, что и у gate'а автоклика ниже (см. его except).
                    raise
                except Exception as notify_error:
                    lk_client.log_lk_failure("Не удалось отправить напоминание о паре для user_id=%s",
                                             self.user_id, error=notify_error)

        if self.is_lesson_time(now):
            # Если уведомление еще не отправлено, отправляем его
            if not self.notified:
                self.notified = True  # Устанавливаем флаг, что уведомление отправлено

            # Gate по расписанию: попадание в сетку времени != «у юзера есть
            # пара». До фикса click_start_lesson мог постить все 'Начать
            # занятие' с недельной страницы и в 9:00 досрочно «отметить»
            # вечерние пары (регрессия 2026-05-20). Спрашиваем расписание
            # на сегодня для этого номера пары — None ⇒ молчим и пропускаем.
            current_idx = self._current_lesson_interval_index(now)
            current_details = None
            if current_idx is not None:
                try:
                    current_details = await self.api.get_current_lesson_details(
                        now_dt=now_dt, target_pair_index=current_idx
                    )
                except ValueError:
                    # Истёкшая сессия (ERR_MSG/login=no из get_raw_timetable) — не глотаем
                    # молча как «пары сегодня нет» (регрессия 5f2bfba: gate дергает этот
                    # вызов раньше click_start_lesson, и раньше именно здесь терялся сигнал
                    # для переавторизации в start_lesson).
                    raise
                except Exception as gate_error:
                    lk_client.log_lk_failure("Не удалось проверить расписание перед автокликом для user_id=%s",
                                             self.user_id, error=gate_error)
                    await self._note_gate_failure(now_dt, current_idx)
                    return
                self._gate_failures = 0
                await self._note_gate_back(now_dt, current_idx)
            if current_details is None:
                logging.info(
                    "Пара %s в %s не в расписании на сегодня — клик пропускаем (user_id=%s)",
                    (current_idx + 1) if current_idx is not None else "?",
                    now_dt.strftime("%H:%M"),
                    self.user_id,
                )
                return

            # Пытаемся выполнить клик
            logging.debug("Попытка кликнуть занятие для пользователя %s", self.user_id)
            clicked = await self.api.click_start_lesson(self.user_id)
            if clicked > 0:
                logging.info("Клик выполнен. Отправлено запросов: %s", clicked)
                # Оповещение в TG: ровно одно сообщение на одну пару
                now_dt = datetime.now(MOSCOW_TZ)
                interval_idx = self._current_lesson_interval_index(now_dt.time())
                # Ключ пары: дата + номер интервала (если по какой-то причине idx=None,
                # то fallback на дату+час, чтобы не спамить)
                if interval_idx is None:
                    lesson_key = now_dt.strftime("%Y-%m-%d_%H")
                else:
                    lesson_key = f"{now_dt.strftime('%Y-%m-%d')}_lesson_{interval_idx}"

                if self._last_success_lesson_key != lesson_key:
                    try:
                        await self.bot.send_message(
                            self.user_id,
                            "✅ Автоотметка: отметка выполнена.",
                        )
                        self._last_success_lesson_key = lesson_key
                    except Exception as mark_notify_error:
                        logging.warning(
                            "Не удалось отправить сообщение об автоотметке для user_id=%s: %s",
                            self.user_id,
                            mark_notify_error,
                            exc_info=True,
                        )
            else:
                logging.warning("Клик не выполнен: кандидатов для клика не найдено.")
        else:
            # Если время пар закончилось, сбрасываем флаг уведомления
            self.notified = False
            logging.info("Сейчас не время пар. Клик не выполнен.")

    async def _note_gate_failure(self, now_dt: datetime, idx: int) -> None:
        """Gate не достучался до ЛК: копит сбои подряд в паре и на
        LK_DOWN_ALERT_TICKS-м один раз на пару предупреждает пользователя.

        Бот ходит в ЛК только через прокси, а тот выпадает на 30–90 минут —
        без предупреждения отметка в начале пары терялась молча. Есть ли пара
        сегодня — по последней удачной странице расписания; пары нет — молчим.
        Сбой отправки только логируется: тик из-за него не падает.
        """
        key = f"{now_dt.strftime('%Y-%m-%d')}_lesson_{idx}"
        if key != self._gate_fail_key:
            self._gate_fail_key, self._gate_failures = key, 0
        self._gate_failures += 1
        if self._gate_failures < LK_DOWN_ALERT_TICKS or self._lk_down_alerted_key == key:
            return

        details = self.api.last_known_lesson_details(now_dt, idx)
        if details is False:
            return
        if details:
            text = (f"⚠️ ЛК не отвечает, а сейчас {idx + 1}-я пара: {details.get('subject') or '—'}. "
                    "Бот пробует отметить каждую минуту — если можешь, отметься вручную.")
        else:
            text = (f"⚠️ ЛК не отвечает во время {idx + 1}-й пары. "
                    "Бот пробует отметить каждую минуту — если пара есть, отметься вручную.")
        try:
            # Без звука: человек на паре может отметиться сам, а шлюз владельца по этому
            # сообщению заводит агенту разбор сбоя (personal-agents, gateway/watch.py).
            await self.bot.send_message(self.user_id, text, disable_notification=True)
            self._lk_down_alerted_key = key
            logging.info("ЛК не отвечает %s проверок подряд — предупредил user_id=%s (пара %s)",
                         self._gate_failures, self.user_id, idx + 1)
        except Exception:
            logging.warning("Не удалось предупредить user_id=%s, что ЛК не отвечает",
                            self.user_id, exc_info=True)

    async def _note_gate_back(self, now_dt: datetime, idx: int) -> None:
        """Gate снова достучался до ЛК: если в этой паре предупреждали «ЛК не
        отвечает» — одно «✅ ЛК снова отвечает.» без звука (тот же сигнал и для
        агента владельца, что разбирает сбой)."""
        key = f"{now_dt.strftime('%Y-%m-%d')}_lesson_{idx}"
        if self._lk_down_alerted_key != key or self._lk_back_key == key:
            return
        try:
            await self.bot.send_message(self.user_id, "✅ ЛК снова отвечает.", disable_notification=True)
            self._lk_back_key = key
        except Exception:
            logging.warning("Не удалось сообщить user_id=%s, что ЛК снова отвечает",
                            self.user_id, exc_info=True)

    def start(self) -> bool:
        """Запускает фоновый цикл автоотметки.

        Идемпотентно (C.1): повторный вызов при уже работающем контроллере
        не плодит вторую фоновую задачу и не теряет handle первой.
        is_running выставляется синхронно — до создания задачи, поэтому
        гонки между проверкой «уже запущена?» и стартом нет.

        Возвращает True, если задача создана этим вызовом, иначе False.
        """
        if self.is_running:
            return False
        self.is_running = True
        self.task = asyncio.create_task(self.start_lesson())
        return True

    async def start_lesson(self):
        """Фоновый цикл автоотметки — тонкая обёртка над _run_tick (C.1).

        is_running выставляется в start(); сюда входим уже с True. Цикл
        отвечает только за тик раз в минуту и обработку ошибок (истёкшая
        сессия -> переавторизация, прочие сбои -> debug-артефакты).
        """
        while self.is_running:
            api = self.api  # клиент этой проверки: /login или fresh_call могут сменить его на ходу
            try:
                if api is None:
                    # Вход на старте бота не удался — клиента нет. Это та же
                    # мёртвая сессия: ветка ниже входит через relogin с паузами.
                    raise lk_client.SessionExpired("Session expired - клиента ЛК ещё нет")
                await self._run_tick(datetime.now(MOSCOW_TZ))
                await asyncio.sleep(60)  # Минутный тик для точного напоминания перед парой
            except ValueError as e:
                # Обрабатываем ошибку истекшей сессии
                if "Session expired" in str(e) or "login=no" in str(e):
                    # Мёртвая сессия (gate, напоминание или клик) — входим заново сами,
                    # у любого пользователя: уведомления о письмах тут ни при чём.
                    # relogin логирует итог и держит паузу (6 ч или 5 минут). Не вышло — цикл НЕ
                    # останавливаем: раньше одна неудача (ЛК или прокси не ответил в
                    # момент входа) гасила автоотметку до ручного /login, и она молча
                    # стояла днями. Клиент сменили, пока шла проверка (/login,
                    # fresh_call), — заглушка от старого, новый живой: не входим.
                    if self.api is api:
                        try:
                            await self.reauthenticate()
                        except Exception as reauth_error:
                            if not isinstance(reauth_error, ValueError):
                                logging.error("Повторный вход в ЛК для user_id=%s упал", self.user_id, exc_info=True)
                            await self._warn_relogin_failed()
                else:
                    if "LK group not defined" in str(e):
                        logging.error("В ЛК не назначена группа для пользователя %s — автоклик невозможен.", self.user_id)
                        try:
                            await self.bot.send_message(
                                self.user_id,
                                "⚠️ В вашем ЛК не назначена учебная группа (страница расписания пишет: «Ваша группа не определена»).\n"
                                "Автоотметка не сможет работать, пока деканат не проведёт приказ о распределении в группу.\n\n"
                                "После назначения группы — выполните /login ещё раз и запустите /start_lesson.",
                            )
                        except Exception:
                            pass
                        self.is_running = False
                        break
                    logging.error(f"Ошибка при выполнении клика: {e}", exc_info=True)
                    await self.capture_debug_artifacts(e)
                await asyncio.sleep(60)  # Пауза перед повторной попыткой (1 минута)
                continue  # Продолжаем цикл для повторной попытки
            except Exception as e:
                lk_client.log_lk_failure("Ошибка при выполнении клика для user_id=%s", self.user_id, error=e)
                await self.capture_debug_artifacts(e)
                await asyncio.sleep(60)  # Пауза перед повторной попыткой (1 минута)
                continue  # Продолжаем цикл для повторной попытки

        return "Автокликалка запущена."

    async def stop_lesson(self, user_id: int):
        if not self.is_running:
            return "Автокликалка уже остановлена."

        self.is_running = False
        task = self.task
        self.task = None
        if task is not None:
            task.cancel()
            # Дожидаемся фактического завершения задачи. Тик мог висеть в
            # click_start_lesson (HTTP до ~40 с) — без await stop рапортовал
            # бы «остановлено», пока задача ещё жива (C.1).
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logging.warning(
                    "Задача автоотметки пользователя %s завершилась с ошибкой при остановке",
                    user_id, exc_info=True,
                )
            logging.info('Пользователь %s остановил автокликалку.', user_id)
        return "Автокликалка остановлена."

    async def get_status(self):
        return "Автокликалка запущена." if self.is_running else "Автокликалка остановлена."

    async def reauthenticate(self):
        """
        Переавторизует пользователя при истечении сессии — через relogin: новый
        клиент и пауза после неудачи, общая с fresh_call. Не вышло (нет
        данных, login() отказал, пауза ещё идёт) — ValueError.

        Новый клиент кладётся в реестр только после удачного входа: раньше
        неавторизованный клиент оставался в lk_client.apis, и get_message_api
        входил им заново на каждом опросе писем — без всякой паузы.
        """
        api = await relogin(self.user_id)
        if api is None:
            raise ValueError(f"Переавторизация не удалась для пользователя {self.user_id}")
        # relogin подменил клиент у контроллера из реестра; этот мог там уже не числиться.
        self.api = api

    async def _warn_relogin_failed(self) -> None:
        """
        Сессия мертва, а войти заново не вышло: одно предупреждение на мёртвый
        клиент. Пока self.api тот же, тики его не повторяют; удачный вход
        (здесь, в fresh_call или через /login) меняет self.api — и следующая
        такая беда снова придёт с предупреждением.
        """
        if self._relogin_warned_api is self.api:
            return
        self._relogin_warned_api = self.api
        try:
            await self.bot.send_message(self.user_id, RELOGIN_FAILED_TEXT)
        except Exception as e:
            logging.warning("Не удалось предупредить user_id=%s, что войти в ЛК не вышло: %s", self.user_id, e)

    async def dump_timetable_snapshot(self, reason: str) -> Optional[Path]:
        """
        Сохраняет HTML расписания для дальнейшего анализа.
        """
        try:
            raw_html = await self.api.get_raw_timetable()

            # Проверяем, не является ли ответ редиректом на login=no (истекшая сессия)
            if raw_html and ("login=no" in raw_html or "index.php?login=no" in raw_html):
                logging.warning("Обнаружен редирект на login=no - сессия истекла. Не сохраняем снимок. (%s)", reason)
                raise ValueError("Session expired - redirect to login=no")

            file_path = save_debug_dump(str(self.user_id), raw_html)
            if file_path:
                logging.error("Снимок расписания сохранен в %s (%s)", file_path, reason)
            return file_path
        except ValueError:
            # Не логируем ValueError как ошибку - это ожидаемая ситуация с истекшей сессией
            raise
        except Exception as dump_error:
            logging.error("Не удалось сохранить снимок расписания: %s", dump_error, exc_info=True)
            return None

    async def capture_debug_artifacts(self, error: Exception):
        """
        Снимает дополнительную отладочную информацию для проблемных сценариев.
        """
        # Не сохраняем снимки при истекшей сессии
        if isinstance(error, ValueError) and ("Session expired" in str(error) or "login=no" in str(error)):
            logging.warning("Пропускаем сохранение снимка из-за истекшей сессии")
            return

        if isinstance(error, AttributeError) and "NoneType" in str(error):
            try:
                await self.dump_timetable_snapshot("parser_get_week_failed")
            except ValueError:
                # Игнорируем ошибки истекшей сессии при сохранении снимка
                pass
