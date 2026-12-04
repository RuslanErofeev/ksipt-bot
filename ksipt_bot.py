
import asyncio
import logging
import os
from datetime import datetime, timedelta, date
from typing import Optional, List, Dict, Any
from zoneinfo import ZoneInfo

import aiohttp
import aiosqlite

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ReplyKeyboardMarkup,
    KeyboardButton, BotCommand
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger


BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_ТОКЕН_СЮДА")
API_BASE = "https://ksiptrasp.ru/api"
TIMEZONE = ZoneInfo("Europe/Moscow")
DB_PATH = "ksipt_bot.db"
REMIND_BEFORE_MINUTES = 15

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# =========================
# СОСТОЯНИЯ
# =========================

class GroupStates(StatesGroup):
    waiting_group = State()


class TeacherStates(StatesGroup):
    waiting_teacher = State()
    searching = State()


router = Router()


# =========================
# БАЗА ДАННЫХ
# =========================

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                group_id TEXT,
                group_name TEXT,
                teacher_id TEXT,
                teacher_name TEXT,
                reminders_enabled INTEGER DEFAULT 1,
                created_at TEXT
            )
        """)

        await db.commit()


async def get_user(user_id: int) -> Optional[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def set_user_group(
    user_id: int,
    group_id: str,
    group_name: str
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (
                user_id, group_id, group_name,
                teacher_id, teacher_name,
                reminders_enabled, created_at
            )
            VALUES (?, ?, ?, NULL, NULL, 1, ?)

            ON CONFLICT(user_id) DO UPDATE SET
                group_id = excluded.group_id,
                group_name = excluded.group_name,
                teacher_id = NULL,
                teacher_name = NULL
        """, (
            user_id,
            group_id,
            group_name,
            datetime.now(TIMEZONE).isoformat()
        ))

        await db.commit()


async def set_user_teacher(
    user_id: int,
    teacher_id: str,
    teacher_name: str
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (
                user_id, group_id, group_name,
                teacher_id, teacher_name,
                reminders_enabled, created_at
            )
            VALUES (?, NULL, NULL, ?, ?, 1, ?)

            ON CONFLICT(user_id) DO UPDATE SET
                teacher_id = excluded.teacher_id,
                teacher_name = excluded.teacher_name,
                group_id = NULL,
                group_name = NULL
        """, (
            user_id,
            teacher_id,
            teacher_name,
            datetime.now(TIMEZONE).isoformat()
        ))

        await db.commit()


async def set_reminders(user_id: int, enabled: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET reminders_enabled = ? WHERE user_id = ?",
            (1 if enabled else 0, user_id)
        )
        await db.commit()


async def get_all_users_with_reminders() -> List[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute("""
            SELECT * FROM users
            WHERE reminders_enabled = 1
            AND group_id IS NOT NULL
        """) as cur:
            rows = await cur.fetchall()
            return [dict(row) for row in rows]


# =========================
# API
# =========================

async def fetch_json(
    session: aiohttp.ClientSession,
    url: str
) -> Any:
    async with session.get(
        url,
        timeout=aiohttp.ClientTimeout(total=15)
    ) as resp:
        resp.raise_for_status()
        return await resp.json()


async def get_groups() -> List[Dict]:
    async with aiohttp.ClientSession() as session:
        return await fetch_json(
            session,
            f"{API_BASE}/groups"
        )


async def get_teachers() -> List[Dict]:
    async with aiohttp.ClientSession() as session:
        return await fetch_json(
            session,
            f"{API_BASE}/teachers"
        )


async def get_timetable(
    group_id: str,
    week_start: date
) -> List[Dict]:
    week_str = week_start.strftime("%Y-%m-%d")

    url = (
        f"{API_BASE}/groups/{group_id}/timetable"
        f"?weekStart={week_str}"
    )

    async with aiohttp.ClientSession() as session:
        return await fetch_json(session, url)


async def get_teacher_timetable(
    teacher_id: str,
    week_start: date
) -> List[Dict]:
    week_str = week_start.strftime("%Y-%m-%d")

    url = (
        f"{API_BASE}/teachers/{teacher_id}/timetable"
        f"?weekStart={week_str}"
    )

    async with aiohttp.ClientSession() as session:
        return await fetch_json(session, url)


async def get_announcements() -> List[Dict]:
    async with aiohttp.ClientSession() as session:
        return await fetch_json(
            session,
            f"{API_BASE}/announcements"
        )


# =========================
# ДАТЫ И ФОРМАТИРОВАНИЕ
# =========================

def get_monday(d: date = None) -> date:
    if d is None:
        d = datetime.now(TIMEZONE).date()

    return d - timedelta(days=d.weekday())


def day_name(dow: int) -> str:
    names = {
        1: "Понедельник",
        2: "Вторник",
        3: "Среда",
        4: "Четверг",
        5: "Пятница",
        6: "Суббота",
        7: "Воскресенье"
    }

    return names.get(dow, str(dow))


def format_lesson(
    lesson: Dict,
    is_teacher: bool = False
) -> str:

    time_str = (
        f"{lesson.get('startTime', '?')}–"
        f"{lesson.get('endTime', '?')}"
    )

    subj = lesson.get("subject") or "—"
    room = (
        lesson.get("classroom")
        or lesson.get("classroom2")
        or "—"
    )

    num = lesson.get("lessonNumber", "?")

    if is_teacher:
        extra = lesson.get("groupName") or "—"

        return (
            f"<b>{num}.</b> {time_str}\n"
            f"📚 {subj}\n"
            f"🚪 {room} | 👥 {extra}"
        )

    teacher = lesson.get("teacherName") or "—"

    return (
        f"<b>{num}.</b> {time_str}\n"
        f"📚 {subj}\n"
        f"🚪 {room} | 👤 {teacher}"
    )


def format_day_schedule(
    lessons: List[Dict],
    title: str,
    is_teacher: bool = False
) -> str:

    if not lessons:
        return f"<b>{title}</b>\n\nПар нет 🎉"

    lines = [f"<b>{title}</b>\n"]

    for lesson in sorted(
        lessons,
        key=lambda x: x.get("lessonNumber", 0)
    ):
        lines.append(
            format_lesson(lesson, is_teacher)
        )
        lines.append("")

    return "\n".join(lines).strip()


# =========================
# КЛАВИАТУРЫ
# =========================

def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="📅 Сегодня"),
                KeyboardButton(text="📆 Завтра")
            ],
            [
                KeyboardButton(text="🗓 Неделя"),
                KeyboardButton(text="📢 Объявления")
            ],
            [
                KeyboardButton(text="👥 Группа"),
                KeyboardButton(text="👨‍🏫 Преподаватель")
            ],
            [
                KeyboardButton(text="🔔 Напоминания")
            ]
        ],
        resize_keyboard=True
    )


def groups_keyboard(
    groups: List[Dict],
    page: int = 0,
    per_page: int = 8
) -> InlineKeyboardMarkup:

    start = page * per_page
    end = start + per_page

    buttons = []

    for group in groups[start:end]:
        buttons.append([
            InlineKeyboardButton(
                text=group["name"],
                callback_data=f"grp:{group['id']}"
            )
        ])

    nav = []

    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅️",
                callback_data=f"gpage:{page - 1}"
            )
        )

    if end < len(groups):
        nav.append(
            InlineKeyboardButton(
                text="➡️",
                callback_data=f"gpage:{page + 1}"
            )
        )

    if nav:
        buttons.append(nav)

    return InlineKeyboardMarkup(
        inline_keyboard=buttons
    )


def teachers_keyboard(
    teachers: List[Dict],
    page: int = 0,
    per_page: int = 8
) -> InlineKeyboardMarkup:

    start = page * per_page
    end = start + per_page

    buttons = []

    for teacher in teachers[start:end]:
        buttons.append([
            InlineKeyboardButton(
                text=teacher["name"],
                callback_data=f"tch:{teacher['id']}"
            )
        ])

    nav = []

    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅️",
                callback_data=f"tpage:{page - 1}"
            )
        )

    if end < len(teachers):
        nav.append(
            InlineKeyboardButton(
                text="➡️",
                callback_data=f"tpage:{page + 1}"
            )
        )

    if nav:
        buttons.append(nav)

    buttons.append([
        InlineKeyboardButton(
            text="🔍 Поиск по фамилии",
            callback_data="tsearch"
        )
    ])

    return InlineKeyboardMarkup(
        inline_keyboard=buttons
    )


# =========================
# СТАРТ
# =========================

@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext
):
    user = await get_user(message.from_user.id)

    text = "Привет! Я бот расписания <b>КСИПТ</b>.\n\n"

    if user and user.get("group_name"):
        text += f"Группа: <b>{user['group_name']}</b>\n"

    if user and user.get("teacher_name"):
        text += f"Преподаватель: <b>{user['teacher_name']}</b>\n"

    text += "\nВыбери действие:"

    await message.answer(
        text,
        reply_markup=main_keyboard(),
        parse_mode="HTML"
    )


# =========================
# ВЫБОР ГРУППЫ
# =========================

@router.message(F.text == "👥 Группа")
@router.message(Command("group"))
async def cmd_change_group(
    message: Message,
    state: FSMContext
):
    try:
        groups = await get_groups()
        groups = sorted(groups, key=lambda x: x["name"])

        await state.update_data(all_groups=groups)

        await message.answer(
            "Выбери группу:",
            reply_markup=groups_keyboard(groups)
        )

        await state.set_state(GroupStates.waiting_group)

    except Exception:
        logger.exception("Ошибка получения групп")
        await message.answer(
            "Не удалось загрузить список групп. Попробуй позже."
        )


# =========================
# ВЫБОР ПРЕПОДАВАТЕЛЯ
# =========================

@router.message(F.text == "👨‍🏫 Преподаватель")
@router.message(Command("teacher"))
async def cmd_change_teacher(
    message: Message,
    state: FSMContext
):
    try:
        teachers = await get_teachers()

        teachers = sorted(
            teachers,
            key=lambda x: x["name"]
        )

        await state.update_data(
            all_teachers=teachers
        )

        if not teachers:
            await message.answer(
                "Список преподавателей пуст."
            )
            return

        await message.answer(
            "Выбери преподавателя или нажми «Поиск по фамилии»:",
            reply_markup=teachers_keyboard(teachers)
        )

        await state.set_state(
            TeacherStates.waiting_teacher
        )

    except Exception:
        logger.exception("Ошибка загрузки преподавателей")

        await message.answer(
            "Не удалось загрузить преподавателей. "
            "Попробуй позже."
        )


# =========================
# СТРАНИЦЫ ГРУПП
# =========================

@router.callback_query(F.data.startswith("gpage:"))
async def cb_group_page(
    callback: CallbackQuery,
    state: FSMContext
):
    page = int(callback.data.split(":")[1])

    data = await state.get_data()
    groups = data.get("all_groups")

    if not groups:
        await callback.answer(
            "Список групп устарел. Нажми /group",
            show_alert=True
        )
        return

    await callback.message.edit_reply_markup(
        reply_markup=groups_keyboard(groups, page)
    )

    await callback.answer()


# =========================
# СТРАНИЦЫ ПРЕПОДАВАТЕЛЕЙ
# =========================

@router.callback_query(F.data.startswith("tpage:"))
async def cb_teacher_page(
    callback: CallbackQuery,
    state: FSMContext
):
    page = int(callback.data.split(":")[1])

    data = await state.get_data()
    teachers = data.get("all_teachers")

    if not teachers:
        await callback.answer(
            "Список устарел. Нажми /teacher",
            show_alert=True
        )
        return

    await callback.message.edit_reply_markup(
        reply_markup=teachers_keyboard(teachers, page)
    )

    await callback.answer()


# =========================
# ПОИСК ПРЕПОДАВАТЕЛЯ
# =========================

@router.callback_query(F.data == "tsearch")
async def cb_teacher_search(
    callback: CallbackQuery,
    state: FSMContext
):
    await callback.message.answer(
        "Введи фамилию или часть имени преподавателя:"
    )

    await state.set_state(
        TeacherStates.searching
    )

    await callback.answer()


@router.message(TeacherStates.searching)
async def process_teacher_search(
    message: Message,
    state: FSMContext
):
    if not message.text:
        await message.answer("Введи текст фамилии.")
        return

    query = message.text.strip().lower()

    if not query:
        await message.answer("Введи фамилию преподавателя.")
        return

    try:
        teachers = await get_teachers()

        found = [
            teacher for teacher in teachers
            if query in teacher["name"].lower()
        ]

        found = sorted(
            found,
            key=lambda x: x["name"]
        )

        if not found:
            await message.answer(
                "Никого не нашёл. Попробуй другую фамилию или /teacher"
            )
            return

        await state.update_data(
            all_teachers=found
        )

        await message.answer(
            f"Найдено: {len(found)}\nВыбери преподавателя:",
            reply_markup=teachers_keyboard(found)
        )

        await state.set_state(
            TeacherStates.waiting_teacher
        )

    except Exception:
        logger.exception("Ошибка поиска преподавателя")
        await message.answer(
            "Ошибка поиска. Попробуй ещё раз."
        )


# =========================
# ВЫБОР ГРУППЫ
# =========================

@router.callback_query(F.data.startswith("grp:"))
async def cb_select_group(
    callback: CallbackQuery,
    state: FSMContext
):
    group_id = callback.data.split(":", 1)[1]

    data = await state.get_data()
    groups = data.get("all_groups", [])

    group = next(
        (
            g for g in groups
            if str(g["id"]) == group_id
        ),
        None
    )

    if group is None:
        await callback.answer(
            "Группа не найдена. Нажми /group",
            show_alert=True
        )
        return

    group_name = group["name"]

    await set_user_group(
        callback.from_user.id,
        group_id,
        group_name
    )

    await state.clear()

    await callback.message.edit_text(
        f"✅ Группа установлена: <b>{group_name}</b>",
        parse_mode="HTML"
    )

    await callback.message.answer(
        "Теперь можешь смотреть расписание:",
        reply_markup=main_keyboard()
    )

    await callback.answer()


# =========================
# ВЫБОР ПРЕПОДАВАТЕЛЯ
# =========================

@router.callback_query(F.data.startswith("tch:"))
async def cb_select_teacher(
    callback: CallbackQuery,
    state: FSMContext
):
    teacher_id = callback.data.split(":", 1)[1]

    data = await state.get_data()
    teachers = data.get("all_teachers", [])

    teacher = next(
        (
            t for t in teachers
            if str(t["id"]) == teacher_id
        ),
        None
    )

    if teacher is None:
        try:
            teachers = await get_teachers()

            teacher = next(
                (
                    t for t in teachers
                    if str(t["id"]) == teacher_id
                ),
                None
            )

        except Exception:
            logger.exception(
                "Ошибка повторной загрузки преподавателей"
            )

    if teacher is None:
        await callback.answer(
            "Преподаватель не найден. Попробуй снова.",
            show_alert=True
        )
        return

    teacher_name = teacher["name"]

    await set_user_teacher(
        callback.from_user.id,
        teacher_id,
        teacher_name
    )

    await state.clear()

    await callback.message.edit_text(
        f"✅ Преподаватель установлен: <b>{teacher_name}</b>",
        parse_mode="HTML"
    )

    await callback.message.answer(
        "Теперь можешь смотреть его расписание:",
        reply_markup=main_keyboard()
    )

    await callback.answer()


# =========================
# РАСПИСАНИЕ СЕГОДНЯ
# =========================

@router.message(F.text == "📅 Сегодня")
@router.message(Command("today"))
async def cmd_today(message: Message):
    user = await get_user(message.from_user.id)

    if not user:
        await message.answer(
            "Сначала выбери группу или преподавателя."
        )
        return

    today = datetime.now(TIMEZONE).date()
    monday = get_monday(today)

    try:
        if user.get("group_id"):
            lessons = await get_timetable(
                user["group_id"], monday
            )

            is_teacher = False
            name = user.get("group_name", "")

        elif user.get("teacher_id"):
            lessons = await get_teacher_timetable(
                user["teacher_id"], monday
            )

            is_teacher = True
            name = user.get("teacher_name", "")

        else:
            await message.answer(
                "Сначала выбери группу или преподавателя."
            )
            return

        day_lessons = [
            lesson for lesson in lessons
            if lesson.get("occurrenceDate", "").startswith(
                today.isoformat()
            )
        ]

        if not day_lessons:
            day_lessons = [
                lesson for lesson in lessons
                if lesson.get("dayOfWeek") == today.isoweekday()
            ]

        text = format_day_schedule(
            day_lessons,
            f"📅 Сегодня ({today.strftime('%d.%m.%Y')}) — {name}",
            is_teacher
        )

        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=main_keyboard()
        )

    except Exception:
        logger.exception("Ошибка расписания на сегодня")
        await message.answer("Не удалось получить расписание.")


# =========================
# РАСПИСАНИЕ ЗАВТРА
# =========================

@router.message(F.text == "📆 Завтра")
@router.message(Command("tomorrow"))
async def cmd_tomorrow(message: Message):
    user = await get_user(message.from_user.id)

    if not user:
        await message.answer(
            "Сначала выбери группу или преподавателя."
        )
        return

    tomorrow = (
        datetime.now(TIMEZONE).date()
        + timedelta(days=1)
    )

    monday = get_monday(tomorrow)

    try:
        if user.get("group_id"):
            lessons = await get_timetable(
                user["group_id"], monday
            )

            is_teacher = False
            name = user.get("group_name", "")

        elif user.get("teacher_id"):
            lessons = await get_teacher_timetable(
                user["teacher_id"], monday
            )

            is_teacher = True
            name = user.get("teacher_name", "")

        else:
            await message.answer(
                "Сначала выбери группу или преподавателя."
            )
            return

        day_lessons = [
            lesson for lesson in lessons
            if lesson.get("occurrenceDate", "").startswith(
                tomorrow.isoformat()
            )
        ]

        if not day_lessons:
            day_lessons = [
                lesson for lesson in lessons
                if lesson.get("dayOfWeek") == tomorrow.isoweekday()
            ]

        text = format_day_schedule(
            day_lessons,
            f"📆 Завтра ({tomorrow.strftime('%d.%m.%Y')}) — {name}",
            is_teacher
        )

        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=main_keyboard()
        )

    except Exception:
        logger.exception("Ошибка расписания на завтра")
        await message.answer("Не удалось получить расписание.")


# =========================
# РАСПИСАНИЕ НА НЕДЕЛЮ
# =========================

@router.message(F.text == "🗓 Неделя")
@router.message(Command("week"))
async def cmd_week(message: Message):
    user = await get_user(message.from_user.id)

    if not user:
        await message.answer(
            "Сначала выбери группу или преподавателя."
        )
        return

    monday = get_monday()

    try:
        is_teacher = False

        if user.get("group_id"):
            lessons = await get_timetable(
                user["group_id"], monday
            )
            title_name = user.get("group_name", "")

        elif user.get("teacher_id"):
            lessons = await get_teacher_timetable(
                user["teacher_id"], monday
            )
            is_teacher = True
            title_name = user.get("teacher_name", "")

        else:
            await message.answer(
                "Сначала выбери группу или преподавателя."
            )
            return

        by_day: Dict[int, List] = {}

        for lesson in lessons:
            dow = lesson.get("dayOfWeek")

            if dow is not None:
                by_day.setdefault(dow, []).append(lesson)

        parts = [
            f"<b>🗓 Неделя "
            f"({monday.strftime('%d.%m')} – "
            f"{(monday + timedelta(days=6)).strftime('%d.%m')})"
            f" — {title_name}</b>\n"
        ]

        for dow in range(1, 8):
            day_lessons = by_day.get(dow, [])

            if not day_lessons:
                continue

            day_date = monday + timedelta(days=dow - 1)

            parts.append(
                f"\n<b>{day_name(dow)} "
                f"({day_date.strftime('%d.%m')})</b>"
            )

            for lesson in sorted(
                day_lessons,
                key=lambda x: x.get("lessonNumber", 0)
            ):
                parts.append(
                    format_lesson(lesson, is_teacher)
                )

        text = "\n".join(parts)

        for i in range(0, len(text), 4000):
            await message.answer(
                text[i:i + 4000],
                parse_mode="HTML",
                reply_markup=(
                    main_keyboard()
                    if i + 4000 >= len(text)
                    else None
                )
            )

    except Exception:
        logger.exception("Ошибка расписания на неделю")
        await message.answer("Не удалось получить расписание.")


# =========================
# ОБЪЯВЛЕНИЯ
# =========================

@router.message(F.text == "📢 Объявления")
@router.message(Command("announcements"))
async def cmd_announcements(message: Message):
    try:
        announcements = await get_announcements()

        active = [
            a for a in announcements
            if a.get("isActive")
        ]

        if not active:
            await message.answer("Активных объявлений нет.")
            return

        lines = ["<b>📢 Объявления:</b>\n"]

        for announcement in active:
            lines.append(
                f"• {announcement.get('message', '')}"
            )

        await message.answer(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=main_keyboard()
        )

    except Exception:
        logger.exception("Ошибка получения объявлений")
        await message.answer("Не удалось получить объявления.")


# =========================
# НАПОМИНАНИЯ
# =========================

@router.message(F.text == "🔔 Напоминания")
@router.message(Command("reminders"))
async def cmd_reminders(message: Message):
    user = await get_user(message.from_user.id)

    if not user:
        await message.answer(
            "Сначала выбери группу или преподавателя."
        )
        return

    enabled = bool(user.get("reminders_enabled", 1))

    status = (
        "включены ✅"
        if enabled
        else "выключены ❌"
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Включить",
                    callback_data="rem:on"
                ),
                InlineKeyboardButton(
                    text="Выключить",
                    callback_data="rem:off"
                )
            ]
        ]
    )

    await message.answer(
        f"Напоминания сейчас <b>{status}</b>.\n"
        f"Бот будет присылать сообщение за "
        f"{REMIND_BEFORE_MINUTES} мин. до начала пары "
        f"(только для групп).",
        parse_mode="HTML",
        reply_markup=keyboard
    )


@router.callback_query(F.data.startswith("rem:"))
async def cb_reminders(callback: CallbackQuery):
    enabled = callback.data == "rem:on"

    await set_reminders(
        callback.from_user.id,
        enabled
    )

    status = (
        "включены ✅"
        if enabled
        else "выключены ❌"
    )

    await callback.message.edit_text(
        f"Напоминания {status}"
    )

    await callback.answer()


# =========================
# ПОМОЩЬ
# =========================

@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "<b>Команды:</b>\n"
        "/start — начать\n"
        "/group — выбрать группу\n"
        "/teacher — выбрать преподавателя\n"
        "/today — сегодня\n"
        "/tomorrow — завтра\n"
        "/week — неделя\n"
        "/announcements — объявления\n"
        "/reminders — напоминания\n",
        parse_mode="HTML",
        reply_markup=main_keyboard()
    )


# =========================
# ОТПРАВКА НАПОМИНАНИЙ
# =========================

async def check_and_send_reminders(bot: Bot):
    now = datetime.now(TIMEZONE)

    target_time = (
        now + timedelta(minutes=REMIND_BEFORE_MINUTES)
    ).strftime("%H:%M")

    today = now.date()
    monday = get_monday(today)

    users = await get_all_users_with_reminders()

    if not users:
        return

    cache: Dict[str, List[Dict]] = {}

    for user in users:
        gid = user["group_id"]

        if gid not in cache:
            try:
                cache[gid] = await get_timetable(
                    gid, monday
                )
            except Exception:
                logger.exception(
                    "Ошибка получения расписания группы %s",
                    gid
                )
                continue

        lessons = cache[gid]

        for lesson in lessons:
            if not lesson.get(
                "occurrenceDate", ""
            ).startswith(today.isoformat()):
                continue

            if lesson.get("startTime") == target_time:
                text = (
                    f"⏰ <b>Через "
                    f"{REMIND_BEFORE_MINUTES} минут "
                    f"начинается пара!</b>\n\n"
                    f"{format_lesson(lesson)}"
                )

                try:
                    await bot.send_message(
                        user["user_id"],
                        text,
                        parse_mode="HTML"
                    )
                except Exception:
                    logger.exception(
                        "Не удалось отправить напоминание пользователю %s",
                        user["user_id"]
                    )


# =========================
# ЗАПУСК
# =========================

async def main():
    if (
        not BOT_TOKEN
        or BOT_TOKEN == "ВСТАВЬ_ТОКЕН_СЮДА"
    ):
        print("Укажи токен бота!")
        return

    await init_db()

    bot = Bot(token=BOT_TOKEN)

    dp = Dispatcher(
        storage=MemoryStorage()
    )

    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(
            command="start",
            description="Запустить бота"
        ),
        BotCommand(
            command="today",
            description="Расписание на сегодня"
        ),
        BotCommand(
            command="tomorrow",
            description="На завтра"
        ),
        BotCommand(
            command="week",
            description="На неделю"
        ),
        BotCommand(
            command="group",
            description="Выбрать группу"
        ),
        BotCommand(
            command="teacher",
            description="Выбрать преподавателя"
        ),
        BotCommand(
            command="announcements",
            description="Объявления"
        ),
        BotCommand(
            command="reminders",
            description="Напоминания"
        ),
        BotCommand(
            command="help",
            description="Помощь"
        )
    ])

    scheduler = AsyncIOScheduler(
        timezone=TIMEZONE
    )

    scheduler.add_job(
        check_and_send_reminders,
        CronTrigger(minute="*"),
        args=[bot]
    )

    scheduler.start()

    logger.info("Бот запущен!")

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
