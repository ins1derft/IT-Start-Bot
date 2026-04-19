from __future__ import annotations

import asyncio
import logging

import sentry_sdk
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from itstart_domain import FreshnessWindow, NotifyMode, PublicationType

from .config import Settings, get_settings
from .db import build_engine, build_session_maker
from .service import (
    block_user,
    get_preferences,
    get_subscriptions,
    parse_notify_time,
    search_publications,
    set_subscription_freshness,
    set_subscription_notify,
    split_tokens,
    subscribe_tokens,
    unsubscribe_tokens,
)

logger = logging.getLogger(__name__)


def _format_subscribe_success(result: dict) -> str:
    types = ", ".join([t.value for t in result.get("types", [])]) or "не выбраны"
    unknown = ", ".join(result.get("unknown", [])) or "нет"
    return (
        "✅ Подписка сохранена\n"
        f"• Типы: {types}\n"
        f"• Тегов добавлено: {len(result.get('tags', []))}\n"
        f"• Неизвестные теги: {unknown}"
    )


def _format_unsubscribe_success(result: dict) -> str:
    removed_types = ", ".join(result.get("removed_types", [])) or "нет"
    removed_tags = ", ".join(result.get("removed_tags", [])) or "нет"
    unknown = ", ".join(result.get("unknown", [])) or "нет"
    return (
        "✅ Отписка выполнена\n"
        f"• Типы удалены: {removed_types}\n"
        f"• Теги удалены: {removed_tags}\n"
        f"• Неизвестные теги: {unknown}"
    )


MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📝 Подписаться"), KeyboardButton(text="🚫 Отписаться")],
        [KeyboardButton(text="📋 Предпочтения")],
        [
            KeyboardButton(text="💼 Вакансии"),
            KeyboardButton(text="🧑‍🎓 Стажировки"),
            KeyboardButton(text="🎤 Конференции"),
            KeyboardButton(text="🏆 Хакатоны"),
        ],
        [KeyboardButton(text="ℹ️ Справка")],
    ],
    resize_keyboard=True,
)

SUBSCRIBE_TIP = (
    "📌 Обязательные поля: типы публикаций (jobs / internships / conferences / contests).\n"
    "👉 Для jobs/internships добавьте:\n"
    "   • Сфера (occupation): разработчик, тестировщик, аналитик…\n"
    "   • Платформа или язык (platform/language): ios, android, python, csharp…\n"
    "➕ Опционально: формат (remote/office/hybrid), график (part-time/full-time), город."
)


FRESHNESS_LABELS: dict[FreshnessWindow, str] = {
    FreshnessWindow.day: "День",
    FreshnessWindow.three_days: "3 дня",
    FreshnessWindow.week: "Неделя",
    FreshnessWindow.two_weeks: "2 недели",
    FreshnessWindow.month: "Месяц",
    FreshnessWindow.three_months: "3 месяца",
    FreshnessWindow.all: "Все",
}

NOTIFY_MODE_LABELS: dict[NotifyMode, str] = {
    NotifyMode.immediate: "Сразу",
    NotifyMode.scheduled: "В выбранное время",
    NotifyMode.off: "Выключить",
}


def _notify_mode_keyboard(prefix: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=NOTIFY_MODE_LABELS[mode],
                callback_data=f"{prefix}:{mode.value}",
            )
        ]
        for mode in NotifyMode
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _freshness_keyboard(prefix: str) -> InlineKeyboardMarkup:
    """Строит inline-клавиатуру со всеми вариантами freshness.

    prefix — префикс callback_data (например, 'freshness_fsm' или 'freshness_set:job').
    """
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for value in FreshnessWindow:
        row.append(
            InlineKeyboardButton(
                text=FRESHNESS_LABELS[value],
                callback_data=f"{prefix}:{value.value}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    router = Router()

    class SubscribeStates(StatesGroup):
        choose_types = State()
        occupation = State()
        platform = State()
        extra = State()
        choose_freshness = State()
        choose_notify_mode = State()
        choose_notify_time = State()

    class UnsubscribeStates(StatesGroup):
        choose_types = State()
        tags = State()

    @router.message(Command("start"))
    async def cmd_start(message: types.Message) -> None:
        await message.answer(
            "👋 Привет! Я помогу найти вакансии, стажировки, конференции и хакатоны.\n\n"
            "📝 Подписка: /subscribe (или кнопка «Подписаться»)\n"
            "🚫 Отписка: /unsubscribe\n"
            "📋 Предпочтения: /preferences\n"
            "🔎 Поиск: /jobs /internships /conferences /contests\n\n"
            "Нажмите нужную кнопку ниже или введите команду.",
            reply_markup=MAIN_MENU,
        )

    @router.message(Command("help"))
    async def cmd_help(message: types.Message) -> None:
        await message.answer(
            "ℹ️ Справка\n"
            "• /subscribe [теги] — подписка (без аргументов запустит мастер)\n"
            "• /unsubscribe [теги] — отписка (без аргументов запустит мастер)\n"
            "• /preferences — показать сохранённые теги\n"
            "• /settings — изменить окно свежести по подпискам\n"
            "• /jobs /internships /conferences /contests [теги] — быстрый поиск\n\n"
            f"{SUBSCRIBE_TIP}",
            reply_markup=MAIN_MENU,
        )

    @router.message(Command("subscribe"))
    async def cmd_subscribe(
        message: types.Message, command: CommandObject, state: FSMContext
    ) -> None:
        if message.from_user is None:
            return
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        args = command.args or ""
        if args.strip():
            # старый быстрый режим через пробелы
            tokens = split_tokens(args)
            async with Session() as session:
                try:
                    result = await subscribe_tokens(session, message.from_user.id, tokens)
                except ValueError as exc:
                    await message.answer(f"⚠️ {exc}\n\n{SUBSCRIBE_TIP}", reply_markup=MAIN_MENU)
                    return
            await message.answer(
                _format_subscribe_success(result),
                reply_markup=MAIN_MENU,
            )
            return

        # Пошаговый режим FSM
        await state.set_state(SubscribeStates.choose_types)
        await state.update_data(types=set(), occupation=None, platform=None, extra=[])
        await message.answer(
            "🔸 Шаг 1/7. Выберите типы публикаций (jobs, internships, conferences, contests).\n"
            "Отправляйте по одному слову. Когда закончите — напишите «далее». Для отмены — «отмена».",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[
                    [KeyboardButton(text="jobs"), KeyboardButton(text="internships")],
                    [KeyboardButton(text="conferences"), KeyboardButton(text="contests")],
                    [KeyboardButton(text="далее")],
                    [KeyboardButton(text="отмена")],
                ],
                resize_keyboard=True,
            ),
        )

    @router.message(SubscribeStates.choose_types)
    async def subscribe_choose_types(message: types.Message, state: FSMContext) -> None:
        text = (message.text or "").strip().lower()
        if text == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        data = await state.get_data()
        chosen: set[str] = set(data.get("types", []))
        allowed = {"jobs", "internships", "conferences", "contests"}
        if text == "далее":
            if not chosen:
                await message.answer("⚠️ Нужно выбрать хотя бы один тип.")
                return
            await state.set_state(SubscribeStates.occupation)
            await message.answer(
                "🔸 Шаг 2/7. Сфера (occupation): разработчик, тестировщик, аналитик, devops, дизайнер…\n"
                "Введите одно или несколько слов или напишите «пропустить».",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text="пропустить")], [KeyboardButton(text="отмена")]],
                    resize_keyboard=True,
                ),
            )
            return
        if text in allowed:
            if text in chosen:
                chosen.remove(text)
            else:
                chosen.add(text)
            await state.update_data(types=chosen)
            await message.answer(
                f"✅ Выбрано: {', '.join(sorted(chosen)) or 'пусто'}. Напишите ещё тип или «далее».",
            )
        else:
            await message.answer(
                "⚠️ Используйте jobs, internships, conferences, contests или «далее»."
            )

    @router.message(SubscribeStates.occupation)
    async def subscribe_occupation(message: types.Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        if text.lower() != "пропустить":
            await state.update_data(occupation=text)
        await state.set_state(SubscribeStates.platform)
        await message.answer(
            "🔸 Шаг 3/7. Платформа или язык (platform/language): ios, android, python, csharp…\n"
            "Введите через пробел или напишите «пропустить».",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="пропустить")], [KeyboardButton(text="отмена")]],
                resize_keyboard=True,
            ),
        )

    @router.message(SubscribeStates.platform)
    async def subscribe_platform(message: types.Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        if text.lower() != "пропустить":
            await state.update_data(platform=text)
        await state.set_state(SubscribeStates.extra)
        await message.answer(
            "🔸 Шаг 4/7. Доп. параметры: формат (remote/office/hybrid), график (part-time/full-time), "
            "город, технология. Введите через пробел или «пропустить».",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text="пропустить")], [KeyboardButton(text="отмена")]],
                resize_keyboard=True,
            ),
        )

    @router.message(SubscribeStates.extra)
    async def subscribe_extra(message: types.Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        if text.lower() != "пропустить":
            extra_tokens = split_tokens(text)
        else:
            extra_tokens = []
        data = await state.get_data()
        tokens: list[str] = []
        tokens.extend(list(data.get("types", [])))
        if occ := data.get("occupation"):
            tokens.extend(split_tokens(str(occ)))
        if plat := data.get("platform"):
            tokens.extend(split_tokens(str(plat)))
        tokens.extend(extra_tokens)

        await state.update_data(tokens=tokens)
        await state.set_state(SubscribeStates.choose_freshness)
        await message.answer(
            "🔸 Шаг 5/7. За какой период показывать публикации? "
            "Выберите окно — более старые в рассылку попадать не будут.",
            reply_markup=_freshness_keyboard("freshness_fsm"),
        )

    @router.callback_query(SubscribeStates.choose_freshness, F.data.startswith("freshness_fsm:"))
    async def subscribe_choose_freshness(
        callback: types.CallbackQuery, state: FSMContext
    ) -> None:
        await callback.answer()
        if not callback.data or not callback.message or not callback.from_user:
            return
        value = callback.data.split(":", 1)[1]
        try:
            freshness = FreshnessWindow(value)
        except ValueError:
            await callback.message.answer("⚠️ Неизвестное значение окна свежести.")
            return

        await state.update_data(freshness=freshness.value)
        await state.set_state(SubscribeStates.choose_notify_mode)
        await callback.message.answer(
            "🔸 Шаг 6/7. Когда присылать уведомления по этим подпискам?",
            reply_markup=_notify_mode_keyboard("notify_mode_fsm"),
        )

    async def _finalize_subscribe_fsm(
        state: FSMContext,
        tg_id: int,
        chat_reply,
        freshness: FreshnessWindow,
        notify_mode: NotifyMode,
        notify_time,
    ) -> None:
        data = await state.get_data()
        tokens = list(data.get("tokens", []))
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        async with Session() as session:
            try:
                result = await subscribe_tokens(
                    session,
                    tg_id,
                    tokens,
                    freshness=freshness,
                    notify_mode=notify_mode,
                    notify_time=notify_time,
                )
            except ValueError as exc:
                await chat_reply(f"⚠️ {exc}\n\n{SUBSCRIBE_TIP}", reply_markup=MAIN_MENU)
                await state.clear()
                return
        await state.clear()
        notify_line = NOTIFY_MODE_LABELS[notify_mode]
        if notify_mode == NotifyMode.scheduled and notify_time is not None:
            notify_line += f" в {notify_time.strftime('%H:%M')} МСК"
        await chat_reply(
            _format_subscribe_success(result)
            + f"\n• Окно свежести: {FRESHNESS_LABELS[freshness]}"
            + f"\n• Уведомления: {notify_line}",
            reply_markup=MAIN_MENU,
        )

    @router.callback_query(SubscribeStates.choose_notify_mode, F.data.startswith("notify_mode_fsm:"))
    async def subscribe_choose_notify_mode(
        callback: types.CallbackQuery, state: FSMContext
    ) -> None:
        await callback.answer()
        if not callback.data or not callback.message or not callback.from_user:
            return
        value = callback.data.split(":", 1)[1]
        try:
            mode = NotifyMode(value)
        except ValueError:
            await callback.message.answer("⚠️ Неизвестный режим уведомлений.")
            return

        data = await state.get_data()
        freshness = FreshnessWindow(data.get("freshness", FreshnessWindow.week.value))

        if mode == NotifyMode.scheduled:
            await state.update_data(notify_mode=mode.value)
            await state.set_state(SubscribeStates.choose_notify_time)
            await callback.message.answer(
                "🔸 Шаг 7/7. Во сколько по МСК присылать дайджест? "
                "Введите время в формате ЧЧ:ММ, например `09:00` или `18:30`."
            )
            return

        await _finalize_subscribe_fsm(
            state,
            callback.from_user.id,
            callback.message.answer,
            freshness,
            mode,
            None,
        )

    @router.message(SubscribeStates.choose_notify_time)
    async def subscribe_choose_notify_time(
        message: types.Message, state: FSMContext
    ) -> None:
        text = (message.text or "").strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        notify_time = parse_notify_time(text)
        if notify_time is None:
            await message.answer(
                "⚠️ Не удалось прочитать время. Попробуйте формат `09:00` или «отмена»."
            )
            return
        data = await state.get_data()
        freshness = FreshnessWindow(data.get("freshness", FreshnessWindow.week.value))
        if message.from_user is None:
            return
        await _finalize_subscribe_fsm(
            state,
            message.from_user.id,
            message.answer,
            freshness,
            NotifyMode.scheduled,
            notify_time,
        )

    @router.message(Command("unsubscribe"))
    async def cmd_unsubscribe(
        message: types.Message, command: CommandObject, state: FSMContext
    ) -> None:
        if message.from_user is None:
            return
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        tokens = split_tokens(command.args or "")
        if tokens:
            async with Session() as session:
                result = await unsubscribe_tokens(session, message.from_user.id, tokens)
            await message.answer(
                _format_unsubscribe_success(result),
                reply_markup=MAIN_MENU,
            )
            return

        # Пошаговый режим
        await state.set_state(UnsubscribeStates.choose_types)
        await state.update_data(types=set(), tags=[])
        await message.answer(
            "Шаг 1/2. Что отключаем: jobs / internships / conferences / contests. "
            "Отправляйте по одному, завершите словом «далее» или напишите «пропустить».",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[
                    [KeyboardButton(text="jobs"), KeyboardButton(text="internships")],
                    [KeyboardButton(text="conferences"), KeyboardButton(text="contests")],
                    [KeyboardButton(text="далее")],
                    [KeyboardButton(text="пропустить"), KeyboardButton(text="отмена")],
                ],
                resize_keyboard=True,
            ),
        )

    @router.message(UnsubscribeStates.choose_types)
    async def unsubscribe_choose_types(message: types.Message, state: FSMContext) -> None:
        text = (message.text or "").strip().lower()
        if text == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        data = await state.get_data()
        chosen: set[str] = set(data.get("types", []))
        allowed = {"jobs", "internships", "conferences", "contests"}
        if text in {"далее", "пропустить"}:
            await state.set_state(UnsubscribeStates.tags)
            await message.answer(
                "Шаг 2/2. Введите теги, от которых нужно отписаться (через пробел), "
                "или напишите «пропустить».",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text="пропустить")], [KeyboardButton(text="отмена")]],
                    resize_keyboard=True,
                ),
            )
            await state.update_data(types=chosen)
            return
        if text in allowed:
            if text in chosen:
                chosen.remove(text)
            else:
                chosen.add(text)
            await state.update_data(types=chosen)
            await message.answer(
                f"Выбрано: {', '.join(sorted(chosen)) or 'пусто'}. Добавьте ещё или «далее».",
            )
        else:
            await message.answer(
                "Не понял. Используйте jobs, internships, conferences, contests или «далее»."
            )

    @router.message(UnsubscribeStates.tags)
    async def unsubscribe_tags(message: types.Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        tags_tokens = [] if text.lower() == "пропустить" else split_tokens(text)
        data = await state.get_data()
        tokens = list(data.get("types", [])) + tags_tokens
        if message.from_user is None:
            return
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        async with Session() as session:
            result = await unsubscribe_tokens(session, message.from_user.id, tokens)
        await state.clear()
        await message.answer(
            _format_unsubscribe_success(result),
            reply_markup=MAIN_MENU,
        )

    @router.message(Command("settings"))
    async def cmd_settings(message: types.Message) -> None:
        if message.from_user is None:
            return
        settings_obj = get_settings()
        engine = build_engine(settings_obj)
        Session = build_session_maker(engine)
        async with Session() as session:
            subs = await get_subscriptions(session, message.from_user.id)
        if not subs:
            await message.answer(
                "🫙 Подписок не найдено. Используйте /subscribe.", reply_markup=MAIN_MENU
            )
            return
        type_labels = {
            PublicationType.job: "💼 Вакансии",
            PublicationType.internship: "🧑‍🎓 Стажировки",
            PublicationType.conference: "🎤 Конференции",
            PublicationType.contest: "🏆 Хакатоны",
        }
        for sub in subs:
            freshness_label = FRESHNESS_LABELS.get(
                getattr(sub, "freshness", FreshnessWindow.week), "Неделя"
            )
            notify_mode = getattr(sub, "notify_mode", NotifyMode.immediate)
            notify_label = NOTIFY_MODE_LABELS[notify_mode]
            if notify_mode == NotifyMode.scheduled and sub.notify_time is not None:
                notify_label += f" в {sub.notify_time.strftime('%H:%M')} МСК"
            title = type_labels.get(sub.publication_type, str(sub.publication_type))
            await message.answer(
                f"{title}\n"
                f"Окно свежести: <b>{freshness_label}</b>\n"
                f"Уведомления: <b>{notify_label}</b>",
                reply_markup=_freshness_keyboard(f"freshness_set:{sub.publication_type.value}"),
            )
            await message.answer(
                "Сменить режим уведомлений:",
                reply_markup=_notify_mode_keyboard(f"notify_set:{sub.publication_type.value}"),
            )

    @router.callback_query(F.data.startswith("freshness_set:"))
    async def cb_set_freshness(callback: types.CallbackQuery) -> None:
        await callback.answer()
        if not callback.data or not callback.from_user or not callback.message:
            return
        parts = callback.data.split(":")
        if len(parts) != 3:
            return
        _, pub_type_value, freshness_value = parts
        try:
            pub_type = PublicationType(pub_type_value)
            freshness = FreshnessWindow(freshness_value)
        except ValueError:
            return
        settings_obj = get_settings()
        engine = build_engine(settings_obj)
        Session = build_session_maker(engine)
        async with Session() as session:
            ok = await set_subscription_freshness(
                session, callback.from_user.id, pub_type, freshness
            )
        if ok:
            await callback.message.answer(
                f"✅ Окно свежести обновлено: {FRESHNESS_LABELS[freshness]}"
            )
        else:
            await callback.message.answer("⚠️ Подписка не найдена.")

    class NotifyTimeState(StatesGroup):
        waiting = State()

    @router.callback_query(F.data.startswith("notify_set:"))
    async def cb_set_notify_mode(
        callback: types.CallbackQuery, state: FSMContext
    ) -> None:
        await callback.answer()
        if not callback.data or not callback.from_user or not callback.message:
            return
        parts = callback.data.split(":")
        if len(parts) != 3:
            return
        _, pub_type_value, mode_value = parts
        try:
            pub_type = PublicationType(pub_type_value)
            mode = NotifyMode(mode_value)
        except ValueError:
            return

        settings_obj = get_settings()
        engine = build_engine(settings_obj)
        Session = build_session_maker(engine)

        if mode == NotifyMode.scheduled:
            await state.set_state(NotifyTimeState.waiting)
            await state.update_data(pub_type=pub_type.value)
            await callback.message.answer(
                "Введите время по МСК для рассылки дайджеста, например `09:00`."
            )
            return

        async with Session() as session:
            ok = await set_subscription_notify(
                session, callback.from_user.id, pub_type, mode, None
            )
        if ok:
            await callback.message.answer(
                f"✅ Уведомления обновлены: {NOTIFY_MODE_LABELS[mode]}"
            )
        else:
            await callback.message.answer("⚠️ Подписка не найдена.")

    @router.message(NotifyTimeState.waiting)
    async def set_notify_time_handler(
        message: types.Message, state: FSMContext
    ) -> None:
        text = (message.text or "").strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.answer("Отменено.", reply_markup=MAIN_MENU)
            return
        notify_time = parse_notify_time(text)
        if notify_time is None:
            await message.answer(
                "⚠️ Формат времени не распознан. Попробуйте `HH:MM` или «отмена»."
            )
            return
        data = await state.get_data()
        pub_type_value = data.get("pub_type")
        if not pub_type_value or message.from_user is None:
            await state.clear()
            return
        try:
            pub_type = PublicationType(pub_type_value)
        except ValueError:
            await state.clear()
            return

        settings_obj = get_settings()
        engine = build_engine(settings_obj)
        Session = build_session_maker(engine)
        async with Session() as session:
            ok = await set_subscription_notify(
                session,
                message.from_user.id,
                pub_type,
                NotifyMode.scheduled,
                notify_time,
            )
        await state.clear()
        if ok:
            await message.answer(
                f"✅ Уведомления в {notify_time.strftime('%H:%M')} МСК сохранены.",
                reply_markup=MAIN_MENU,
            )
        else:
            await message.answer("⚠️ Подписка не найдена.", reply_markup=MAIN_MENU)

    @router.message(Command("preferences"))
    async def cmd_preferences(message: types.Message) -> None:
        if message.from_user is None:
            return
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        async with Session() as session:
            prefs = await get_preferences(session, message.from_user.id)
        if not prefs:
            await message.answer(
                "🫙 Предпочтения не заданы. Используйте /subscribe.", reply_markup=MAIN_MENU
            )
            return
        lines = []
        for cat, names in prefs.items():
            pretty_cat = {
                "format": "Формат",
                "occupation": "Сфера",
                "platform": "Платформа",
                "language": "Язык",
                "location": "Город",
                "technology": "Технологии",
                "duration": "График",
            }.get(cat, cat)
            lines.append(f"• {pretty_cat}: {', '.join(names)}")
        await message.answer("📋 Ваши предпочтения:\n" + "\n".join(lines), reply_markup=MAIN_MENU)

    async def handle_search(
        message: types.Message, pub_type: PublicationType, tokens: list[str]
    ) -> None:
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        async with Session() as session:
            pubs = await search_publications(session, pub_type, tokens)
        if not pubs:
            await message.answer(
                "😕 Ничего не нашли. Попробуйте убрать часть тегов или изменить тип публикаций.",
                reply_markup=MAIN_MENU,
            )
            return
        resp = []
        for p in pubs:
            if isinstance(p, dict):
                resp.append(
                    f"🔗 <b>{p['title']}</b>\n"
                    f"🏢 {p.get('company') or '—'}\n"
                    f"🔗 {p.get('url') or '—'}"
                )
            else:
                icon = {
                    PublicationType.job: "💼",
                    PublicationType.internship: "🧑‍🎓",
                    PublicationType.conference: "🎤",
                    PublicationType.contest: "🏆",
                }.get(p.type, "🔗")
                deadline = (
                    f"\n🗓 Дедлайн: {p.deadline_at:%d.%m.%Y}"
                    if getattr(p, "deadline_at", None)
                    else ""
                )
                city = getattr(p, "city", None)
                location_line = f"📍 {city}\n" if city else ""
                resp.append(
                    f"{icon} <b>{p.title}</b>\n"
                    f"🏢 {getattr(p, 'company', '—')}\n"
                    f"{location_line}"
                    f"🔗 {p.url}{deadline}"
                )
        await message.answer("\n\n".join(resp[:10]), reply_markup=MAIN_MENU)

    @router.message(Command("jobs"))
    async def cmd_jobs(message: types.Message, command: CommandObject) -> None:
        await handle_search(message, PublicationType.job, split_tokens(command.args or ""))

    @router.message(Command("internships"))
    async def cmd_internships(message: types.Message, command: CommandObject) -> None:
        await handle_search(message, PublicationType.internship, split_tokens(command.args or ""))

    @router.message(Command("conferences"))
    async def cmd_conferences(message: types.Message, command: CommandObject) -> None:
        await handle_search(message, PublicationType.conference, split_tokens(command.args or ""))

    @router.message(Command("contests"))
    async def cmd_contests(message: types.Message, command: CommandObject) -> None:
        await handle_search(message, PublicationType.contest, split_tokens(command.args or ""))

    @router.callback_query(F.data == "cmd:subscribe")
    async def cb_subscribe(callback: types.CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        if callback.message:
            await state.set_state(SubscribeStates.choose_types)
            await state.update_data(types=set(), occupation=None, platform=None, extra=[])
            await callback.message.answer(
                "🔸 Шаг 1/7. Выберите типы публикаций (jobs, internships, conferences, contests).\n"
                "Отправляйте по одному слову. Когда закончите — напишите «далее». Для отмены — «отмена».",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[
                        [KeyboardButton(text="jobs"), KeyboardButton(text="internships")],
                        [KeyboardButton(text="conferences"), KeyboardButton(text="contests")],
                        [KeyboardButton(text="далее")],
                        [KeyboardButton(text="отмена")],
                    ],
                    resize_keyboard=True,
                ),
            )

    @router.callback_query(F.data == "cmd:unsubscribe")
    async def cb_unsubscribe(callback: types.CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            await callback.message.answer(
                "Отписка: отправьте /unsubscribe «теги» или пусто для полной.",
                reply_markup=MAIN_MENU,
            )

    @router.callback_query(F.data == "cmd:preferences")
    async def cb_preferences(callback: types.CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            await cmd_preferences(callback.message)

    @router.callback_query(F.data.startswith("cmd:search:"))
    async def cb_search(callback: types.CallbackQuery) -> None:
        await callback.answer()
        if not callback.message or not callback.data:
            return
        target = callback.data.split(":", 2)[-1]
        mapping = {
            "job": PublicationType.job,
            "internship": PublicationType.internship,
            "conference": PublicationType.conference,
            "contest": PublicationType.contest,
        }
        pub_type = mapping.get(target)
        if pub_type and isinstance(callback.message, types.Message):
            await handle_search(callback.message, pub_type, [])

    # Русскоязычные кнопки-короткие пути
    @router.message(F.text.lower().in_({"📝 подписаться", "подписаться"}))
    async def btn_subscribe(message: types.Message, state: FSMContext) -> None:
        await cmd_subscribe(
            message, CommandObject(command="subscribe", prefix="/", args=None), state
        )

    @router.message(F.text.lower().in_({"🚫 отписаться", "отписаться"}))
    async def btn_unsubscribe(message: types.Message, state: FSMContext) -> None:
        await cmd_unsubscribe(
            message, CommandObject(command="unsubscribe", prefix="/", args=None), state
        )

    @router.message(F.text.lower().in_({"📋 предпочтения", "предпочтения"}))
    async def btn_preferences(message: types.Message) -> None:
        await cmd_preferences(message)

    @router.message(F.text.lower().in_({"💼 вакансии", "вакансии"}))
    async def btn_jobs(message: types.Message) -> None:
        await handle_search(message, PublicationType.job, [])

    @router.message(F.text.lower().in_({"🧑‍🎓 стажировки", "стажировки"}))
    async def btn_internships(message: types.Message) -> None:
        await handle_search(message, PublicationType.internship, [])

    @router.message(F.text.lower().in_({"🎤 конференции", "конференции"}))
    async def btn_conferences(message: types.Message) -> None:
        await handle_search(message, PublicationType.conference, [])

    @router.message(F.text.lower().in_({"🏆 хакатоны", "хакатоны", "контесты", "конкурсы"}))
    async def btn_contests(message: types.Message) -> None:
        await handle_search(message, PublicationType.contest, [])

    @router.message(F.text.lower().in_({"ℹ️ справка", "справка"}))
    async def btn_help(message: types.Message) -> None:
        await cmd_help(message)

    @router.my_chat_member()
    async def handle_block(update: types.ChatMemberUpdated) -> None:
        # React to user blocking the bot or leaving
        if update.new_chat_member.status not in {
            ChatMemberStatus.KICKED,
            ChatMemberStatus.LEFT,
        }:
            return
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        async with Session() as session:
            await block_user(session, update.from_user.id)

    dp.include_router(router)
    return dp


async def run_bot(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    if settings.sentry_dsn:
        sentry_sdk.init(dsn=settings.sentry_dsn, traces_sample_rate=1.0)

    engine = build_engine(settings)
    session_maker = build_session_maker(engine)

    async with engine.begin() as conn:
        await conn.run_sync(lambda *_: None)
    logger.info("DB connectivity OK")

    proxy_url = settings.telegram_proxy_url
    if proxy_url:
        logger.info("Telegram proxy enabled: %s", proxy_url)
    else:
        logger.info("Telegram proxy disabled — direct connection")
    session = AiohttpSession(proxy=proxy_url) if proxy_url else None
    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(parse_mode="HTML"),
        session=session,
    )
    dp = _build_dispatcher()
    dp["session_maker"] = session_maker

    logger.info("Starting Telegram bot")
    await dp.start_polling(bot)


def run() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":
    run()
