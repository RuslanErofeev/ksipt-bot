"""
Бот расписания КСИПТ — стабильная версия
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
REMIND_BEFORE = 15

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


async def set_reminders(user_id: int, enabled: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET reminders = ? WHERE user_id = ?", (1 if enabled else 0, user_id))
        await db.commit()


async def get_users_with_reminders() -> List[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE reminders = 1 AND group_id IS NOT NULL") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def api_get(path: str) -> Any:
    url = f"{API_BASE}{path}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                raise Exception(f"Сайт вернул ошибку {resp.status}")
            return await resp.json()


async def get_groups() -> List[Dict]:
    return await api_get("/groups")


async def get_timetable(group_id: str, monday: date) -> List[Dict]:
    week = monday.strftime("%Y-%m-%d")
    return await api_get(f"/groups/{group_id}/timetable?weekStart={week}")


async def get_announcements() -> List[Dict]:
    return await api_get("/announcements")


def monday_of(d: date = None) -> date:
    if d is None:
        d = datetime.now(TIMEZONE).date()
    return d - timedelta(days=d.weekday())


def day_name(n: int) -> str:
    return {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Вс"}.get(n, str(n))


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
            [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text="📢 Объявления")],
            [KeyboardButton(text="👥 Сменить группу"), KeyboardButton(text="🔔 Напоминания")],
        ],
        resize_keyboard=True
    )


def groups_kb(groups: List[Dict], page: int = 0) -> InlineKeyboardMarkup:
    per = 8
    start, end = page * per, (page + 1) * per
    chunk = groups[start:end]
    rows = [[InlineKeyboardButton(text=g["name"], callback_data=f"g:{g['id']}:{g['name'][:35]}")] for g in chunk]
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
            f"Привет! Группа: <b>{user['group_name']}</b>\nВыбери действие:",
            reply_markup=main_kb(), parse_mode="HTML"
        )
    else:
        await message.answer("Привет! Я бот расписания КСИПТ.\nСначала выбери группу:")
        try:
            groups = sorted(await get_groups(), key=lambda x: x["name"])
            await state.update_data(groups=groups)
            await message.answer("Выбери группу:", reply_markup=groups_kb(groups))
            await state.set_state(GroupStates.waiting)
        except Exception as e:
            await message.answer(f"Не удалось загрузить группы с сайта:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "👥 Сменить группу")
@router.message(Command("group"))
async def change_group(message: Message, state: FSMContext):
    try:
        groups = sorted(await get_groups(), key=lambda x: x["name"])
        await state.update_data(groups=groups)
        await message.answer("Выбери группу:", reply_markup=groups_kb(groups))
        await state.set_state(GroupStates.waiting)
    except Exception as e:
        await message.answer(f"Ошибка загрузки групп:\n<code>{e}</code>", parse_mode="HTML")


@router.callback_query(F.data.startswith("p:"))
async def page_cb(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[1])
    data = await state.get_data()
    groups = data.get("groups") or sorted(await get_groups(), key=lambda x: x["name"])
    await callback.message.edit_reply_markup(reply_markup=groups_kb(groups, page))
    await callback.answer()


@router.callback_query(F.data.startswith("g:"))
async def select_group(callback: CallbackQuery, state: FSMContext):
    _, gid, gname = callback.data.split(":", 2)
    await save_group(callback.from_user.id, gid, gname)
    await state.clear()
    await callback.message.edit_text(f"✅ Группа: <b>{gname}</b>", parse_mode="HTML")
    await callback.message.answer("Готово!", reply_markup=main_kb())
    await callback.answer()


@router.message(F.text == "📅 Сегодня")
@router.message(Command("today"))
async def today(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу: /group")
        return
    try:
        today = datetime.now(TIMEZONE).date()
        lessons = await get_timetable(user["group_id"], monday_of(today))
        day = [l for l in lessons if l.get("occurrenceDate", "").startswith(today.isoformat())]
        if not day:
            day = [l for l in lessons if l.get("dayOfWeek") == today.isoweekday()]
        text = format_day(day, f"📅 Сегодня ({today.strftime('%d.%m')}) — {user['group_name']}")
        await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"Ошибка получения расписания:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "📆 Завтра")
@router.message(Command("tomorrow"))
async def tomorrow(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу: /group")
        return
    try:
        tom = datetime.now(TIMEZONE).date() + timedelta(days=1)
        lessons = await get_timetable(user["group_id"], monday_of(tom))
        day = [l for l in lessons if l.get("occurrenceDate", "").startswith(tom.isoformat())]
        if not day:
            day = [l for l in lessons if l.get("dayOfWeek") == tom.isoweekday()]
        text = format_day(day, f"📆 Завтра ({tom.strftime('%d.%m')}) — {user['group_name']}")
        await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "🗓 Неделя")
@router.message(Command("week"))
async def week(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу: /group")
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
            parts.append(f"\n<b>{day_name(d)} {dt.strftime('%d.%m')}</b>")
            for les in sorted(day_les, key=lambda x: x.get("lessonNumber", 0)):
                t = f"{les.get('startTime','?')}–{les.get('endTime','?')}"
                parts.append(f"  {les.get('lessonNumber')}. {t} | {les.get('subject') or '—'} | {les.get('classroom') or '—'}")

        text = "\n".join(parts)
        if len(text) > 4000:
            await message.answer(text[:4000], parse_mode="HTML")
            await message.answer(text[4000:], parse_mode="HTML", reply_markup=main_kb())
        else:
            await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "📢 Объявления")
@router.message(Command("announcements"))
async def anns(message: Message):
    try:
        data = await get_announcements()
        active = [a for a in data if a.get("isActive")]
        if not active:
            await message.answer("Активных объявлений нет.")
            return
        text = "<b>📢 Объявления:</b>\n\n" + "\n".join(f"• {a.get('message','')}" for a in active)
        await message.answer(text, parse_mode="HTML", reply_markup=main_kb())
    except Exception as e:
        await message.answer(f"Ошибка:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "🔔 Напоминания")
@router.message(Command("reminders"))
async def reminders(message: Message):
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
        f"Бот пишет за {REMIND_BEFORE} минут до пары.",
        parse_mode="HTML", reply_markup=kb
    )


@router.callback_query(F.data.startswith("r:"))
async def rem_cb(callback: CallbackQuery):
    on = callback.data == "r:1"
    await set_reminders(callback.from_user.id, on)
    await callback.message.edit_text(f"Напоминания {'включены ✅' if on else 'выключены ❌'}")
    await callback.answer()


async def send_reminders(bot: Bot):
    now = datetime.now(TIMEZONE)
    target = (now + timedelta(minutes=REMIND_BEFORE)).strftime("%H:%M")
    today = now.date()
    mon = monday_of(today)
    users = await get_users_with_reminders()
    cache = {}
    for u in users:
        gid = u["group_id"]
        if gid not in cache:
            try:
                cache[gid] = await get_timetable(gid, mon)
            except:
                continue
        for les in cache[gid]:
            if les.get("occurrenceDate", "").startswith(today.isoformat()) and les.get("startTime") == target:
                try:
                    await bot.send_message(u["user_id"], f"⏰ Через {REMIND_BEFORE} мин. пара!\n\n{format_lesson(les)}", parse_mode="HTML")
                except:
                    pass


async def main():
    if not BOT_TOKEN:
        print("Нет BOT_TOKEN")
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
        BotCommand(command="announcements", description="Объявления"),
        BotCommand(command="reminders", description="Напоминания"),
    ])
    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(send_reminders, CronTrigger(minute="*"), args=[bot])
    scheduler.start()
    logger.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())