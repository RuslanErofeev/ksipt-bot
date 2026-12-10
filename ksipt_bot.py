"""
Бот расписания КСИПТ
Группы + Преподаватели + Напоминания
"""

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
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_BASE = "https://ksiptrasp.ru/api"
TIMEZONE = ZoneInfo("Europe/Moscow")
DB_PATH = "/data/ksipt_bot.db"
REMIND_MINUTES = 15

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class GroupStates(StatesGroup):
    waiting = State()


class TeacherStates(StatesGroup):
    waiting = State()
    searching = State()


# ==================== БАЗА ====================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                group_id TEXT,
                group_name TEXT,
                teacher_id TEXT,
                teacher_name TEXT,
                reminders INTEGER DEFAULT 1,
                created_at TEXT
            )
        """)
        for col, typ in [("teacher_id", "TEXT"), ("teacher_name", "TEXT"), ("reminders", "INTEGER DEFAULT 1")]:
            try:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
            except:
                pass
        await db.commit()


async def get_user(user_id: int) -> Optional[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def save_group(user_id: int, group_id: str, group_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, group_id, group_name, reminders, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                group_id = excluded.group_id,
                group_name = excluded.group_name
        """, (user_id, group_id, group_name, datetime.now(TIMEZONE).isoformat()))
        await db.commit()


async def save_teacher(user_id: int, teacher_id: str, teacher_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, teacher_id, teacher_name, reminders, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                teacher_id = excluded.teacher_id,
                teacher_name = excluded.teacher_name
        """, (user_id, teacher_id, teacher_name, datetime.now(TIMEZONE).isoformat()))
        await db.commit()


async def set_reminders(user_id: int, enabled: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET reminders = ? WHERE user_id = ?", (1 if enabled else 0, user_id))
        await db.commit()


async def get_users_for_reminders() -> List[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE reminders = 1 AND group_id IS NOT NULL") as cur:
            return [dict(r) for r in await cur.fetchall()]


# ==================== API ====================
async def api_get(path: str) -> Any:
    url = f"{API_BASE}{path}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise Exception(f"HTTP {resp.status}: {text[:150]}")
            return await resp.json()


async def get_groups() -> List[Dict]:
    data = await api_get("/groups")
    # Убираем дубликаты по имени
    seen = set()
    unique = []
    for g in data:
        name = g.get("name", "").strip()
        if name and name not in seen:
            seen.add(name)
            unique.append(g)
    return sorted(unique, key=lambda x: x.get("name", ""))


async def get_teachers() -> List[Dict]:
    data = await api_get("/teachers")
    return sorted(data, key=lambda x: x.get("name", ""))


async def get_timetable(group_id: str, monday: date) -> List[Dict]:
    week = monday.strftime("%Y-%m-%d")
    return await api_get(f"/groups/{group_id}/timetable?weekStart={week}")


async def get_teacher_timetable(teacher_id: str, monday: date) -> List[Dict]:
    week = monday.strftime("%Y-%m-%d")
    return await api_get(f"/teachers/{teacher_id}/timetable?weekStart={week}")


# ==================== УТИЛИТЫ ====================
def monday_of(d: date = None) -> date:
    if d is None:
        d = datetime.now(TIMEZONE).date()
    return d - timedelta(days=d.weekday())


def format_lesson(l: Dict, is_teacher: bool = False) -> str:
    t = f"{l.get('startTime','?')}–{l.get('endTime','?')}"
    subj = l.get("subject") or "—"
    room = l.get("classroom") or l.get("classroom2") or "—"
    if is_teacher:
        extra = l.get("groupName") or "—"
        return f"<b>{l.get('lessonNumber','?')}.</b> {t}\n📚 {subj}\n🚪 {room} | 👥 {extra}"
    else:
        teacher = l.get("teacherName") or "—"
        return f"<b>{l.get('lessonNumber','?')}.</b> {t}\n📚 {subj}\n🚪 {room} | 👤 {teacher}"


def format_day(lessons: List[Dict], title: str, is_teacher: bool = False) -> str:
    if not lessons:
        return f"<b>{title}</b>\n\nПар нет"
    lines = [f"<b>{title}</b>\n"]
    for les in sorted(lessons, key=lambda x: x.get("lessonNumber", 0)):
        lines.append(format_lesson(les, is_teacher=is_teacher))
        lines.append("")
    return "\n".join(lines).strip()


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Сегодня"), KeyboardButton(text="📆 Завтра")],
            [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text="👥 Группа")],
            [KeyboardButton(text="👨‍🏫 Преподаватель"), KeyboardButton(text="🔔 Напоминания")],
        ],
        resize_keyboard=True
    )


def groups_kb(groups: List[Dict], page: int = 0) -> InlineKeyboardMarkup:
    per = 8
    start, end = page * per, (page + 1) * per
    chunk = groups[start:end]
    rows = [[InlineKeyboardButton(text=g.get("name", "?"), callback_data=f"g:{g.get('id')}:{g.get('name','')[:30]}")] for g in chunk]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"gp:{page-1}"))
    if end < len(groups):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"gp:{page+1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def teachers_kb(teachers: List[Dict], page: int = 0) -> InlineKeyboardMarkup:
    per = 8
    start, end = page * per, (page + 1) * per
    chunk = teachers[start:end]
    rows = [[InlineKeyboardButton(text=t.get("name", "?"), callback_data=f"t:{t.get('id')}:{t.get('name','')[:30]}")] for t in chunk]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"tp:{page-1}"))
    if end < len(teachers):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"tp:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔍 Поиск по фамилии", callback_data="tsearch")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ==================== ХЕНДЛЕРЫ ====================
router = Router()


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    text = "Привет! Бот расписания <b>КСИПТ</b>\n\n"
    if user and user.get("group_name"):
        text += f"Группа: <b>{user['group_name']}</b>\n"
    if user and user.get("teacher_name"):
        text += f"Преподаватель: <b>{user['teacher_name']}</b>\n"
    await message.answer(text, reply_markup=main_kb(), parse_mode="HTML")


@router.message(F.text == "👥 Группа")
@router.message(Command("group"))
async def change_group(message: Message, state: FSMContext):
    await message.answer("Загружаю группы...")
    try:
        groups = await get_groups()
        await state.update_data(groups=groups)
        await message.answer(f"Найдено: {len(groups)}", reply_markup=groups_kb(groups))
        await state.set_state(GroupStates.waiting)
    except Exception as e:
        await message.answer(f"❌ Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "👨‍🏫 Преподаватель")
@router.message(Command("teacher"))
async def change_teacher(message: Message, state: FSMContext):
    await message.answer("Загружаю преподавателей...")
    try:
        teachers = await get_teachers()
        await state.update_data(teachers=teachers)
        await message.answer(f"Найдено: {len(teachers)}", reply_markup=teachers_kb(teachers))
        await state.set_state(TeacherStates.waiting)
    except Exception as e:
        await message.answer(f"❌ Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.callback_query(F.data.startswith("gp:"))
async def group_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[1])
    data = await state.get_data()
    await callback.message.edit_reply_markup(reply_markup=groups_kb(data.get("groups") or [], page))
    await callback.answer()


@router.callback_query(F.data.startswith("tp:"))
async def teacher_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[1])
    data = await state.get_data()
    await callback.message.edit_reply_markup(reply_markup=teachers_kb(data.get("teachers") or [], page))
    await callback.answer()


@router.callback_query(F.data == "tsearch")
async def teacher_search(callback: CallbackQuery, state: FSMContext):
    await callback.message.answer("Введи фамилию (или часть имени) преподавателя:")
    await state.set_state(TeacherStates.searching)
    await callback.answer()


@router.message(TeacherStates.searching)
async def process_search(message: Message, state: FSMContext):
    query = message.text.strip().lower()
    try:
        teachers = await get_teachers()
        found = [t for t in teachers if query in t.get("name", "").lower()]
        found = sorted(found, key=lambda x: x.get("name", ""))
        if not found:
            await message.answer("Никого не нашёл. Попробуй /teacher")
            return
        await state.update_data(teachers=found)
        await message.answer(f"Найдено: {len(found)}", reply_markup=teachers_kb(found))
        await state.set_state(TeacherStates.waiting)
    except Exception as e:
        await message.answer(f"Ошибка: {e}")


@router.callback_query(F.data.startswith("g:"))
async def select_group(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":", 2)
    await save_group(callback.from_user.id, parts[1], parts[2])
    await state.clear()
    await callback.message.edit_text(f"✅ Группа: <b>{parts[2]}</b>", parse_mode="HTML")
    await callback.message.answer("Готово!", reply_markup=main_kb())
    await callback.answer()


@router.callback_query(F.data.startswith("t:"))
async def select_teacher(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":", 2)
    await save_teacher(callback.from_user.id, parts[1], parts[2])
    await state.clear()
    await callback.message.edit_text(f"✅ Преподаватель: <b>{parts[2]}</b>", parse_mode="HTML")
    await callback.message.answer("Готово! Теперь можно смотреть его расписание.", reply_markup=main_kb())
    await callback.answer()


@router.message(F.text == "📅 Сегодня")
@router.message(Command("today"))
async def today(message: Message):
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала выбери группу или преподавателя")
        return
    today = datetime.now(TIMEZONE).date()
    monday = monday_of(today)
    try:
        if user.get("group_id"):
            lessons = await get_timetable(user["group_id"], monday)
            day = [l for l in lessons if str(l.get("occurrenceDate","")).startswith(today.isoformat())]
            if not day:
                day = [l for l in lessons if l.get("dayOfWeek") == today.isoweekday()]
            text = format_day(day, f"📅 Сегодня — {user.get('group_name')}")
            await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
            return
        if user.get("teacher_id"):
            lessons = await get_teacher_timetable(user["teacher_id"], monday)
            day = [l for l in lessons if str(l.get("occurrenceDate","")).startswith(today.isoformat())]
            if not day:
                day = [l for l in lessons if l.get("dayOfWeek") == today.isoweekday()]
            text = format_day(day, f"📅 Сегодня — {user.get('teacher_name')}", is_teacher=True)
            await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
            return
        await message.answer("Сначала выбери группу или преподавателя")
    except Exception as e:
        await message.answer(f"❌ {e}")


@router.message(F.text == "📆 Завтра")
@router.message(Command("tomorrow"))
async def tomorrow(message: Message):
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала выбери группу или преподавателя")
        return
    tom = datetime.now(TIMEZONE).date() + timedelta(days=1)
    monday = monday_of(tom)
    try:
        if user.get("group_id"):
            lessons = await get_timetable(user["group_id"], monday)
            day = [l for l in lessons if str(l.get("occurrenceDate","")).startswith(tom.isoformat())]
            if not day:
                day = [l for l in lessons if l.get("dayOfWeek") == tom.isoweekday()]
            text = format_day(day, f"📆 Завтра — {user.get('group_name')}")
            await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
            return
        if user.get("teacher_id"):
            lessons = await get_teacher_timetable(user["teacher_id"], monday)
            day = [l for l in lessons if str(l.get("occurrenceDate","")).startswith(tom.isoformat())]
            if not day:
                day = [l for l in lessons if l.get("dayOfWeek") == tom.isoweekday()]
            text = format_day(day, f"📆 Завтра — {user.get('teacher_name')}", is_teacher=True)
            await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
            return
        await message.answer("Сначала выбери группу или преподавателя")
    except Exception as e:
        await message.answer(f"❌ {e}")


@router.message(F.text == "🗓 Неделя")
@router.message(Command("week"))
async def week(message: Message):
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала выбери группу или преподавателя")
        return
    monday = monday_of()
    try:
        is_teacher = False
        name = ""
        if user.get("group_id"):
            lessons = await get_timetable(user["group_id"], monday)
            name = user.get("group_name", "")
        elif user.get("teacher_id"):
            lessons = await get_teacher_timetable(user["teacher_id"], monday)
            is_teacher = True
            name = user.get("teacher_name", "")
        else:
            await message.answer("Сначала выбери группу или преподавателя")
            return

        by_day = {}
        for l in lessons:
            by_day.setdefault(l.get("dayOfWeek"), []).append(l)

        parts = [f"<b>🗓 Неделя — {name}</b>\n"]
        for d in range(1, 8):
            day_les = by_day.get(d, [])
            if not day_les:
                continue
            dt = monday + timedelta(days=d-1)
            parts.append(f"\n<b>{dt.strftime('%d.%m')}</b>")
            for les in sorted(day_les, key=lambda x: x.get("lessonNumber", 0)):
                t = f"{les.get('startTime','?')}–{les.get('endTime','?')}"
                parts.append(f"  {les.get('lessonNumber')}. {t} | {les.get('subject') or '—'}")
        await message.answer("\n".join(parts)[:4000], parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"❌ {e}")


@router.message(F.text == "🔔 Напоминания")
@router.message(Command("reminders"))
async def reminders_cmd(message: Message):
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала выбери группу")
        return
    on = bool(user.get("reminders", 1))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Включить", callback_data="r:1"),
        InlineKeyboardButton(text="Выключить", callback_data="r:0"),
    ]])
    await message.answer(
        f"Напоминания сейчас: <b>{'включены ✅' if on else 'выключены ❌'}</b>\n"
        f"Бот присылает сообщение за {REMIND_MINUTES} минут до начала пары (только для групп).",
        parse_mode="HTML", reply_markup=kb
    )


@router.callback_query(F.data.startswith("r:"))
async def rem_cb(callback: CallbackQuery):
    on = callback.data == "r:1"
    await set_reminders(callback.from_user.id, on)
    await callback.message.edit_text(f"Напоминания {'включены ✅' if on else 'выключены ❌'}")
    await callback.answer()


# ==================== НАПОМИНАНИЯ ====================
async def check_reminders(bot: Bot):
    now = datetime.now(TIMEZONE)
    target = (now + timedelta(minutes=REMIND_MINUTES)).strftime("%H:%M")
    today = now.date()
    monday = monday_of(today)
    users = await get_users_for_reminders()
    cache = {}
    for u in users:
        gid = u["group_id"]
        if gid not in cache:
            try:
                cache[gid] = await get_timetable(gid, monday)
            except:
                continue
        for les in cache[gid]:
            if str(les.get("occurrenceDate", "")).startswith(today.isoformat()) and les.get("startTime") == target:
                try:
                    text = f"⏰ Через {REMIND_MINUTES} минут начинается пара!\n\n{format_lesson(les)}"
                    await bot.send_message(u["user_id"], text, parse_mode="HTML")
                except Exception as e:
                    logger.warning(f"Не отправил напоминание: {e}")


async def main():
    if not BOT_TOKEN:
        print("Нет BOT_TOKEN")
        return
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(check_reminders, CronTrigger(minute="*"), args=[bot])
    scheduler.start()

    logger.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())