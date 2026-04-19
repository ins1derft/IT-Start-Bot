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
    get_subscriptions_with_tags,
    parse_notify_time,
    search_publications,
    set_subscription_days,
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

# Дни недели: индекс = Monday=0 ... Sunday=6. В notify_days_mask бит N = день N.
WEEKDAY_LABELS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAY_MASK_ALL = 0b1111111  # 127
WEEKDAY_MASK_WORKDAYS = 0b0011111  # Mon..Fri = 31
WEEKDAY_MASK_WEEKENDS = 0b1100000  # Sat+Sun = 96


def _format_days_mask(mask: int) -> str:
    if mask == 0:
        return "не выбрано"
    if mask == WEEKDAY_MASK_ALL:
        return "каждый день"
    if mask == WEEKDAY_MASK_WORKDAYS:
        return "будни"
    if mask == WEEKDAY_MASK_WEEKENDS:
        return "выходные"
    chosen = [WEEKDAY_LABELS[i] for i in range(7) if mask & (1 << i)]
    return ", ".join(chosen)


def _days_keyboard(prefix: str, mask: int) -> InlineKeyboardMarkup:
    def btn(idx: int) -> InlineKeyboardButton:
        label = WEEKDAY_LABELS[idx]
        if mask & (1 << idx):
            label = f"✓ {label}"
        return InlineKeyboardButton(text=label, callback_data=f"{prefix}:toggle:{idx}")

    rows = [
        [btn(0), btn(1), btn(2), btn(3)],
        [btn(4), btn(5), btn(6)],
        [
            InlineKeyboardButton(text="Все", callback_data=f"{prefix}:preset:all"),
            InlineKeyboardButton(text="Будни", callback_data=f"{prefix}:preset:workdays"),
            InlineKeyboardButton(text="Выходные", callback_data=f"{prefix}:preset:weekends"),
        ],
        [InlineKeyboardButton(text="✅ Готово", callback_data=f"{prefix}:done")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _notify_mode_keyboard(
    prefix: str, exclude: set[NotifyMode] | None = None
) -> InlineKeyboardMarkup:
    exclude = exclude or set()
    rows = [
        [
            InlineKeyboardButton(
                text=NOTIFY_MODE_LABELS[mode],
                callback_data=f"{prefix}:{mode.value}",
            )
        ]
        for mode in NotifyMode
        if mode not in exclude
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
        choose_notify_days = State()

    class UnsubscribeStates(StatesGroup):
        choose_types = State()
        tags = State()

    async def _send_how_to(message: types.Message) -> None:
        text = (
            "👋 <b>Привет!</b> Я присылаю вакансии, стажировки, конференции и "
            "хакатоны с hh.ru по компаниям.\n\n"
            "<b>Как это работает</b>\n"
            "1️⃣ <b>Подпишись</b> — /subscribe\n"
            "   Мастер задаст 8 вопросов:\n"
            "   • какие типы постов интересуют (jobs/internships/…),\n"
            "   • сфера (разработчик / тестировщик / …),\n"
            "   • платформа / язык (python / ios / java / …),\n"
            "   • доп. теги (remote, office, hybrid, full-time, …),\n"
            "   • окно свежести (день / неделя / месяц …),\n"
            "   • когда слать уведомления (сразу / по расписанию),\n"
            "   • в какое время и в какие дни недели (если расписание).\n\n"
            "2️⃣ <b>Получай автоматически</b> — если выбрал <i>сразу</i>, "
            "пост приходит, как только вакансия появилась. Если <i>по "
            "расписанию</i> — сводкой в выбранное время.\n\n"
            "3️⃣ <b>Ищи вручную</b> кнопками внизу или командами:\n"
            "   • /jobs — вакансии\n"
            "   • /internships — стажировки\n"
            "   • /conferences — конференции\n"
            "   • /contests — хакатоны/конкурсы\n"
            "   Без аргументов — использует теги и свежесть твоей подписки. "
            "С аргументами (<code>/jobs python remote</code>) — фильтрует "
            "только по ним.\n\n"
            "<b>Как менять предпочтения</b>\n"
            "   • /preferences — посмотреть текущие теги\n"
            "   • /settings — сменить окно свежести, режим и время "
            "уведомлений, дни\n"
            "   • /subscribe &lt;теги&gt; — <b>добавить</b> теги к подписке "
            "(например <code>/subscribe jobs python remote</code>)\n"
            "   • /unsubscribe &lt;теги&gt; — <b>убрать</b> теги "
            "(например <code>/unsubscribe full-time</code>)\n"
            "   • /unsubscribe — отписаться полностью\n\n"
            "<b>Важное</b>\n"
            "   • Выдача фильтруется через <b>AND</b>: вакансия должна "
            "содержать <i>все</i> теги подписки. Если выдача пустая — "
            "убери один‑два редких тега или расширь окно свежести.\n"
            "   • Окно свежести по умолчанию — <b>неделя</b>. Поменять "
            "через /settings.\n"
        )
        await message.answer(text, reply_markup=MAIN_MENU)

    @router.message(Command("start"))
    async def cmd_start(message: types.Message) -> None:
        await _send_how_to(message)

    @router.message(Command("help"))
    async def cmd_help(message: types.Message) -> None:
        await _send_how_to(message)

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
            "🔸 Шаг 1/8. Выберите типы публикаций (jobs, internships, conferences, contests).\n"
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
                "🔸 Шаг 2/8. Сфера (occupation): разработчик, тестировщик, аналитик, devops, дизайнер…\n"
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
            "🔸 Шаг 3/8. Платформа или язык (platform/language): ios, android, python, csharp…\n"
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
            "🔸 Шаг 4/8. Доп. параметры: формат (remote/office/hybrid), график (part-time/full-time), "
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
            "🔸 Шаг 5/8. За какой период показывать публикации? "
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
            "🔸 Шаг 6/8. Когда присылать уведомления по этим подпискам?",
            reply_markup=_notify_mode_keyboard(
                "notify_mode_fsm", exclude={NotifyMode.off}
            ),
        )

    async def _finalize_subscribe_fsm(
        state: FSMContext,
        tg_id: int,
        chat_reply,
        freshness: FreshnessWindow,
        notify_mode: NotifyMode,
        notify_time,
        notify_days_mask: int | None = None,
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
                    notify_days_mask=notify_days_mask,
                )
            except ValueError as exc:
                await chat_reply(f"⚠️ {exc}\n\n{SUBSCRIBE_TIP}", reply_markup=MAIN_MENU)
                await state.clear()
                return
        await state.clear()
        notify_line = NOTIFY_MODE_LABELS[notify_mode]
        if notify_mode == NotifyMode.scheduled and notify_time is not None:
            notify_line += f" в {notify_time.strftime('%H:%M')} МСК"
            mask = notify_days_mask if notify_days_mask is not None else WEEKDAY_MASK_ALL
            notify_line += f", {_format_days_mask(mask)}"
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
                "🔸 Шаг 7/8. Во сколько по МСК присылать дайджест? "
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
        await state.update_data(
            notify_time=notify_time.strftime("%H:%M"),
            notify_days_mask=WEEKDAY_MASK_ALL,
        )
        await state.set_state(SubscribeStates.choose_notify_days)
        await message.answer(
            "🔸 Шаг 8/8. В какие дни присылать дайджест? "
            "Нажмите дни для вкл/выкл или выберите пресет, затем «Готово».",
            reply_markup=_days_keyboard("days_fsm", WEEKDAY_MASK_ALL),
        )

    @router.callback_query(SubscribeStates.choose_notify_days, F.data.startswith("days_fsm:"))
    async def subscribe_choose_notify_days(
        callback: types.CallbackQuery, state: FSMContext
    ) -> None:
        await callback.answer()
        if not callback.data or not callback.message or not callback.from_user:
            return
        data = await state.get_data()
        mask = int(data.get("notify_days_mask", WEEKDAY_MASK_ALL))
        parts = callback.data.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "toggle" and len(parts) == 3:
            try:
                idx = int(parts[2])
            except ValueError:
                return
            if 0 <= idx < 7:
                mask ^= 1 << idx
        elif action == "preset" and len(parts) == 3:
            preset = parts[2]
            mask = {
                "all": WEEKDAY_MASK_ALL,
                "workdays": WEEKDAY_MASK_WORKDAYS,
                "weekends": WEEKDAY_MASK_WEEKENDS,
            }.get(preset, mask)
        elif action == "done":
            if mask == 0:
                await callback.message.answer(
                    "⚠️ Нужно выбрать хотя бы один день."
                )
                return
            freshness = FreshnessWindow(
                data.get("freshness", FreshnessWindow.week.value)
            )
            time_str = data.get("notify_time")
            notify_time = parse_notify_time(time_str) if time_str else None
            await _finalize_subscribe_fsm(
                state,
                callback.from_user.id,
                callback.message.answer,
                freshness,
                NotifyMode.scheduled,
                notify_time,
                mask,
            )
            return

        await state.update_data(notify_days_mask=mask)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=_days_keyboard("days_fsm", mask)
            )
        except Exception:
            await callback.message.answer(
                f"Выбрано: {_format_days_mask(mask)}",
                reply_markup=_days_keyboard("days_fsm", mask),
            )

    type_label_map = {
        PublicationType.job: "💼 Вакансии",
        PublicationType.internship: "🧑‍🎓 Стажировки",
        PublicationType.conference: "🎤 Конференции",
        PublicationType.contest: "🏆 Хакатоны",
    }

    async def _format_subscriptions_summary(session, tg_id: int) -> str:
        items = await get_subscriptions_with_tags(session, tg_id)
        if not items:
            return "🫙 Активных подписок нет."
        lines = ["📋 Твои подписки:"]
        for sub, tag_names in items:
            title = type_label_map.get(
                sub.publication_type, str(sub.publication_type)
            )
            tags_str = ", ".join(tag_names) if tag_names else "без тегов"
            lines.append(f"• {title} — {tags_str}")
        return "\n".join(lines)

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
                summary = await _format_subscriptions_summary(
                    session, message.from_user.id
                )
            await message.answer(
                _format_unsubscribe_success(result) + "\n\n" + summary,
                reply_markup=MAIN_MENU,
            )
            return

        # Пошаговый режим — перед стартом показываем текущие подписки.
        async with Session() as session:
            summary = await _format_subscriptions_summary(session, message.from_user.id)
        await message.answer(summary, reply_markup=MAIN_MENU)

        if "Активных подписок нет" in summary:
            return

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
            summary = await _format_subscriptions_summary(session, message.from_user.id)
        await state.clear()
        await message.answer(
            _format_unsubscribe_success(result) + "\n\n" + summary,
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
            mask = getattr(sub, "notify_days_mask", WEEKDAY_MASK_ALL) or WEEKDAY_MASK_ALL
            if notify_mode == NotifyMode.scheduled and sub.notify_time is not None:
                notify_label += (
                    f" в {sub.notify_time.strftime('%H:%M')} МСК"
                    f", {_format_days_mask(mask)}"
                )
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
            if notify_mode == NotifyMode.scheduled:
                await message.answer(
                    "Дни недели:",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="Все",
                                    callback_data=(
                                        f"days_set:{sub.publication_type.value}:all"
                                    ),
                                ),
                                InlineKeyboardButton(
                                    text="Будни",
                                    callback_data=(
                                        f"days_set:{sub.publication_type.value}:workdays"
                                    ),
                                ),
                                InlineKeyboardButton(
                                    text="Выходные",
                                    callback_data=(
                                        f"days_set:{sub.publication_type.value}:weekends"
                                    ),
                                ),
                            ]
                        ]
                    ),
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

    @router.callback_query(F.data.startswith("days_set:"))
    async def cb_set_days(callback: types.CallbackQuery) -> None:
        await callback.answer()
        if not callback.data or not callback.from_user or not callback.message:
            return
        parts = callback.data.split(":")
        if len(parts) != 3:
            return
        _, pub_type_value, preset = parts
        try:
            pub_type = PublicationType(pub_type_value)
        except ValueError:
            return
        mask = {
            "all": WEEKDAY_MASK_ALL,
            "workdays": WEEKDAY_MASK_WORKDAYS,
            "weekends": WEEKDAY_MASK_WEEKENDS,
        }.get(preset)
        if mask is None:
            return
        settings_obj = get_settings()
        engine = build_engine(settings_obj)
        Session = build_session_maker(engine)
        async with Session() as session:
            ok = await set_subscription_days(
                session, callback.from_user.id, pub_type, mask
            )
        if ok:
            await callback.message.answer(
                f"✅ Дни обновлены: {_format_days_mask(mask)}"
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
            subs_summary = await _format_subscriptions_summary(
                session, message.from_user.id
            )
            prefs = await get_preferences(session, message.from_user.id)
            subs_full = await get_subscriptions(session, message.from_user.id)

        blocks: list[str] = [subs_summary]

        # Настройки доставки по каждой подписке (freshness + notify)
        if subs_full:
            type_labels = type_label_map
            details: list[str] = []
            for sub in subs_full:
                fresh_lbl = FRESHNESS_LABELS.get(
                    getattr(sub, "freshness", FreshnessWindow.week), "Неделя"
                )
                mode = getattr(sub, "notify_mode", NotifyMode.immediate)
                notify_lbl = NOTIFY_MODE_LABELS[mode]
                if mode == NotifyMode.scheduled and sub.notify_time is not None:
                    mask = getattr(sub, "notify_days_mask", WEEKDAY_MASK_ALL) or WEEKDAY_MASK_ALL
                    notify_lbl += (
                        f" в {sub.notify_time.strftime('%H:%M')} МСК, "
                        f"{_format_days_mask(mask)}"
                    )
                title = type_labels.get(sub.publication_type, str(sub.publication_type))
                details.append(
                    f"{title}\n  окно: <b>{fresh_lbl}</b>\n  уведомления: <b>{notify_lbl}</b>"
                )
            blocks.append("⚙️ Настройки:\n" + "\n".join(details))

        # Общий список тегов (user_preferences, агрегированный по категориям)
        if prefs:
            cat_labels = {
                "format": "Формат",
                "occupation": "Сфера",
                "platform": "Платформа",
                "language": "Язык",
                "location": "Город",
                "technology": "Технологии",
                "duration": "График",
            }
            lines = [
                f"• {cat_labels.get(cat, cat)}: {', '.join(names)}"
                for cat, names in prefs.items()
            ]
            blocks.append("🏷 Теги-предпочтения:\n" + "\n".join(lines))

        blocks.append(
            "Изменить: /settings (режим/время/окно/дни), /subscribe &lt;тег&gt; "
            "(добавить), /unsubscribe &lt;тег&gt; (убрать)."
        )
        await message.answer("\n\n".join(blocks), reply_markup=MAIN_MENU)

    async def handle_search(
        message: types.Message, pub_type: PublicationType, tokens: list[str]
    ) -> None:
        settings = get_settings()
        engine = build_engine(settings)
        Session = build_session_maker(engine)
        tg_id = message.from_user.id if message.from_user else None
        async with Session() as session:
            pubs = await search_publications(session, pub_type, tokens, tg_id=tg_id)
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
                "🔸 Шаг 1/8. Выберите типы публикаций (jobs, internships, conferences, contests).\n"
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
