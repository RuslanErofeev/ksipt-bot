 """
Бот расписания КСИПТ — версия с отладкой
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
    ReplyKeyboardMarkup, KeyboardButton, BotCommand
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_BASE = "https://ksiptrasp.ru/api"
TIMEZONE = ZoneInfo("Europe/Moscow")
DB_PATH = "ksipt_bot.db"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class GroupStates(StatesGroup):
    waiting = State()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                group_id TEXT,
                group_name TEXT,
                reminders INTEGER DEFAULT 1,
                created_at TEXT
            )
        """)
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


async def api_get(path: str) -> Any:
    url = f"{API_BASE}{path}"
    logger.info(f"Запрос: {url}")
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            text = await resp.text()
            logger.info(f"Статус: {resp.status}, длина ответа: {len(text)}")
            if resp.status != 200:
                raise Exception(f"HTTP {resp.status}: {text[:200]}")
            try:
                return await resp.json()
            except Exception as e:
                raise Exception(f"Не JSON: {text[:300]}")


async def get_groups() -> List[Dict]:
    data = await api_get("/groups")
    if not isinstance(data, list):
        raise Exception(f"Ожидался список, получено: {type(data)}")
    return data


async def get_timetable(group_id: str, monday: date) -> List[Dict]:
    week = monday.strftime("%Y-%m-%d")
    data = await api_get(f"/groups/{group_id}/timetable?weekStart={week}")
    if not isinstance(data, list):
        raise Exception(f"Расписание не список: {type(data)}")
    return data


def monday_of(d: date = None) -> date:
    if d is None:
        d = datetime.now(TIMEZONE).date()
    return d - timedelta(days=d.weekday())


def format_lesson(l: Dict) -> str:
    t = f"{l.get('startTime','?')}–{l.get('endTime','?')}"
    subj = l.get("subject") or "—"
    room = l.get("classroom") or l.get("classroom2") or "—"
    teacher = l.get("teacherName") or "—"
    return f"<b>{l.get('lessonNumber','?')}.</b> {t}\n📚 {subj}\n🚪 {room} | 👤 {teacher}"


def format_day(lessons: List[Dict], title: str) -> str:
    if not lessons:
        return f"<b>{title}</b>\n\nПар нет"
    lines = [f"<b>{title}</b>\n"]
    for les in sorted(lessons, key=lambda x: x.get("lessonNumber", 0)):
        lines.append(format_lesson(les))
        lines.append("")
    return "\n".join(lines).strip()


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Сегодня"), KeyboardButton(text="📆 Завтра")],
            [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text="👥 Сменить группу")],
        ],
        resize_keyboard=True
    )


def groups_kb(groups: List[Dict], page: int = 0) -> InlineKeyboardMarkup:
    per = 8
    start, end = page * per, (page + 1) * per
    chunk = groups[start:end]
    rows = []
    for g in chunk:
        name = g.get("name") or g.get("title") or str(g.get("id", "?"))
        gid = g.get("id") or g.get("groupId") or ""
        rows.append([InlineKeyboardButton(text=name, callback_data=f"g:{gid}:{name[:30]}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"p:{page-1}"))
    if end < len(groups):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"p:{page+1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


router = Router()


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    if user and user.get("group_name"):
        await message.answer(
            f"Привет! Группа: <b>{user['group_name']}</b>",
            reply_markup=main_kb(), parse_mode="HTML"
        )
    else:
        await message.answer("Привет! Загружаю группы с сайта...")
        try:
            groups = await get_groups()
            groups = sorted(groups, key=lambda x: x.get("name", ""))
            await state.update_data(groups=groups)
            await message.answer(f"Найдено групп: {len(groups)}\nВыбери:", reply_markup=groups_kb(groups))
            await state.set_state(GroupStates.waiting)
        except Exception as e:
            logger.exception("Ошибка в /start")
            await message.answer(f"❌ Ошибка загрузки групп:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "👥 Сменить группу")
@router.message(Command("group"))
async def change_group(message: Message, state: FSMContext):
    await message.answer("Загружаю группы...")
    try:
        groups = await get_groups()
        groups = sorted(groups, key=lambda x: x.get("name", ""))
        await state.update_data(groups=groups)
        await message.answer(f"Найдено: {len(groups)}", reply_markup=groups_kb(groups))
        await state.set_state(GroupStates.waiting)
    except Exception as e:
        logger.exception("Ошибка загрузки групп")
        await message.answer(f"❌ Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.callback_query(F.data.startswith("p:"))
async def page_cb(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[1])
    data = await state.get_data()
    groups = data.get("groups") or []
    await callback.message.edit_reply_markup(reply_markup=groups_kb(groups, page))
    await callback.answer()


@router.callback_query(F.data.startswith("g:"))
async def select_group(callback: CallbackQuery, state: FSMContext):
    try:
        parts = callback.data.split(":", 2)
        gid = parts[1]
        gname = parts[2] if len(parts) > 2 else "?"
        await save_group(callback.from_user.id, gid, gname)
        await state.clear()
        await callback.message.edit_text(f"✅ Группа: <b>{gname}</b>", parse_mode="HTML")
        await callback.message.answer("Готово!", reply_markup=main_kb())
    except Exception as e:
        await callback.message.answer(f"Ошибка сохранения: {e}")
    await callback.answer()


@router.message(F.text == "📅 Сегодня")
@router.message(Command("today"))
async def today(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу")
        return
    try:
        today = datetime.now(TIMEZONE).date()
        lessons = await get_timetable(user["group_id"], monday_of(today))
        day = [l for l in lessons if str(l.get("occurrenceDate", "")).startswith(today.isoformat())]
        if not day:
            day = [l for l in lessons if l.get("dayOfWeek") == today.isoweekday()]
        text = format_day(day, f"📅 Сегодня — {user['group_name']}")
        await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"❌ Ошибка расписания:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "📆 Завтра")
@router.message(Command("tomorrow"))
async def tomorrow(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу")
        return
    try:
        tom = datetime.now(TIMEZONE).date() + timedelta(days=1)
        lessons = await get_timetable(user["group_id"], monday_of(tom))
        day = [l for l in lessons if str(l.get("occurrenceDate", "")).startswith(tom.isoformat())]
        if not day:
            day = [l for l in lessons if l.get("dayOfWeek") == tom.isoweekday()]
        text = format_day(day, f"📆 Завтра — {user['group_name']}")
        await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"❌ Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "🗓 Неделя")
@router.message(Command("week"))
async def week(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу")
        return
    try:
        mon = monday_of()
        lessons = await get_timetable(user["group_id"], mon)
        by_day = {}
        for l in lessons:
            by_day.setdefault(l.get("dayOfWeek"), []).append(l)
        parts = [f"<b>🗓 Неделя — {user['group_name']}</b>\n"]
        for d in range(1, 8):
            day_les = by_day.get(d, [])
            if not day_les:
                continue
            dt = mon + timedelta(days=d-1)
            parts.append(f"\n<b>{dt.strftime('%d.%m')}</b>")
            for les in sorted(day_les, key=lambda x: x.get("lessonNumber", 0)):
                t = f"{les.get('startTime','?')}–{les.get('endTime','?')}"
                parts.append(f"  {les.get('lessonNumber')}. {t} | {les.get('subject') or '—'}")
        text = "\n".join(parts)
        await message.answer(text[:4000], parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"❌ Ошибка:\n<code>{e}</code>", parse_mode="HTML")


async def main():
    if not BOT_TOKEN:
        print("Нет токена")
        return
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Старт"),
        BotCommand(command="today", description="Сегодня"),
        BotCommand(command="tomorrow", description="Завтра"),
        BotCommand(command="week", description="Неделя"),
        BotCommand(command="group", description="Сменить группу"),
    ])
    logger.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())