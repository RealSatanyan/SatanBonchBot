"""Обработчики aiogram: «📁 Файлы группы» ЛК — просмотр записей и скачивание файлов.

Браузер как у входящих (inbox.py): одна запись на экран, ◀️/▶️ с ленивой
подгрузкой следующей страницы ЛК, «📥 Скачать файлы» (документами с подписью
«📁 Тема») и «🔄 Обновить». Открывается командой /files и кнопкой меню
«📁 Файлы группы» (handlers/common.py).

Состояние просмотра (group_files_states) читается/пишется модуль-
квалифицированно через messages_service.*.
"""

import logging

from aiogram import Router, F, types
from aiogram.filters import Command
from aiogram.types import CallbackQuery

from satanbonchbot import messages_service
from satanbonchbot.messages_service import  (
    load_group_files_page,
    send_group_file_documents,
    show_group_file,
)

router = Router()


async def _show_first_page(user_id: int, chat_id: int):
    """Грузит 1-ю страницу «Файлов группы» и показывает первую запись.
    Возвращает текст ошибки для пользователя либо None, если запись показана."""
    # fresh_call внутри: мёртвая сессия — один повторный вход и повтор.
    loaded = await load_group_files_page(user_id, 1)
    if loaded is None:
        return "❌ Не удалось авторизоваться. Пожалуйста, выполните /login для авторизации."
    items, total_pages = loaded
    if not items:
        return "📭 В «Файлах группы» пока ничего нет."
    messages_service.group_files_states[user_id] = {
        'items': items, 'loaded_pages': 1, 'total_pages': total_pages, 'per_page': len(items),
    }
    await show_group_file(user_id, chat_id, 0)
    return None


@router.message(Command("files"))
async def cmd_files(message: types.Message):
    """«Файлы группы» из ЛК: методички и задания от преподавателей."""
    user_id = message.from_user.id
    logging.info("Пользователь %s открыл «Файлы группы»", user_id)
    try:
        status_msg = await message.answer("⏳ Загружаю файлы группы...")
        error = await _show_first_page(user_id, message.chat.id)
        if error:
            await status_msg.edit_text(error)
            return
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logging.error("Ошибка при загрузке «Файлов группы» для %s: %s", user_id, e, exc_info=True)
        await message.answer("❌ Не удалось загрузить «Файлы группы». Попробуй позже.")


@router.callback_query(F.data.startswith("gf_"))
async def handle_group_files_callback(callback_query: CallbackQuery):
    """Листание записей, скачивание файлов записи и обновление списка."""
    user_id = callback_query.from_user.id
    chat_id = callback_query.message.chat.id
    data = callback_query.data

    try:
        if data == "gf_refresh":
            await callback_query.answer("🔄 Обновляю...")
            error = await _show_first_page(user_id, chat_id)
            if error:
                await callback_query.message.answer(error)
            else:
                await callback_query.message.delete()
            return

        state = messages_service.group_files_states.get(user_id)
        if not state:
            await callback_query.answer("Список устарел — открой «Файлы группы» заново", show_alert=True)
            return

        if data.startswith("gf_dl_"):
            item_id = int(data.removeprefix("gf_dl_"))
            item = next((i for i in state['items'] if i['id'] == item_id), None)
            if item is None:
                await callback_query.answer("Список устарел — открой «Файлы группы» заново", show_alert=True)
                return
            await callback_query.answer("⏳ Скачиваю файлы...")
            await send_group_file_documents(user_id, item)
            return

        # gf_prev_<i> / gf_next_<i>
        forward = data.startswith("gf_next_")
        index = int(data.split("_")[-1]) + (1 if forward else -1)
        if forward and index >= len(state['items']) and state['loaded_pages'] < state['total_pages']:
            # Дошли до конца загруженного — лениво подгружаем следующую страницу ЛК.
            next_page = state['loaded_pages'] + 1
            loaded = await load_group_files_page(user_id, next_page)
            # Только если что-то пришло: иначе страница молча считалась бы
            # загруженной и терялась (как у входящих).
            if loaded and loaded[0]:
                # Новая запись могла сдвинуть страницы — без повторов по id.
                known = {i['id'] for i in state['items']}
                state['items'].extend(i for i in loaded[0] if i['id'] not in known)
                state['loaded_pages'] = next_page
                state['total_pages'] = max(state['total_pages'], loaded[1])
        if not 0 <= index < len(state['items']):
            await callback_query.answer(
                "Это последняя запись" if forward else "Это первая запись", show_alert=True)
            return
        await callback_query.answer()
        await callback_query.message.delete()
        await show_group_file(user_id, chat_id, index)

    except Exception as e:
        logging.error("Ошибка в «Файлах группы» для пользователя %s: %s", user_id, e, exc_info=True)
        await callback_query.answer("⚠️ Что-то пошло не так. Попробуй позже.", show_alert=True)
