"""
Telegram-бот расписания КСИПТ (https://ksiptrasp.ru)
Готовый к запуску. Нужен только токен.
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

# ==================== НАСТРОЙКИ ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_ТОКЕН_СЮДА")
API_BASE = "https://ksiptrasp.ru/api"
TIMEZONE = ZoneInfo("Europe/Moscow")
DB_PATH = "ksipt_bot.db"

REMIND_BEFORE_MINUTES = 15

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class GroupStates(StatesGroup):
    waiting_group = State()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                group_id TEXT,
                group_name TEXT,
                reminders_enabled INTEGER DEFAULT 1,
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


async def set_user_group(user_id: int, group_id: str, group_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, group_id, group_name, reminders_enabled, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                group_id = excluded.group_id,
                group_name = excluded.group_name
        """, (user_id, group_id, group_name, datetime.now(TIMEZONE).isoformat()))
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
        async with db.execute(
            "SELECT * FROM users WHERE reminders_enabled = 1 AND group_id IS NOT NULL"
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def fetch_json(session: aiohttp.ClientSession, url: str) -> Any:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
        resp.raise_for_status()
        return await resp.json()


async def get_groups() -> List[Dict]:
    async with aiohttp.ClientSession() as session:
        return await fetch_json(session, f"{API_BASE}/groups")


async def get_timetable(group_id: str, week_start: date) -> List[Dict]:
    week_str = week_start.strftime("%Y-%m-%d")
    url = f"{API_BASE}/groups/{group_id}/timetable?weekStart={week_str}"
    async with aiohttp.ClientSession() as session:
        return await fetch_json(session, url)


async def get_announcements() -> List[Dict]:
    async with aiohttp.ClientSession() as session:
        return await fetch_json(session, f"{API_BASE}/announcements")


def get_monday(d: date = None) -> date:
    if d is None:
        d = datetime.now(TIMEZONE).date()
    return d - timedelta(days=d.weekday())


def day_name(dow: int) -> str:
    names = {1: "Понедельник", 2: "Вторник", 3: "Среда", 4: "Четверг", 5: "Пятница", 6: "Суббота", 7: "Воскресенье"}
    return names.get(dow, str(dow))


def format_lesson(lesson: Dict) -> str:
    time_str = f"{lesson.get('startTime', '?')}–{lesson.get('endTime', '?')}"
    subj = lesson.get("subject") or "—"
    room = lesson.get("classroom") or lesson.get("classroom2") or "—"
    teacher = lesson.get("teacherName") or "—"
    num = lesson.get("lessonNumber", "?")
    return f"<b>{num}.</b> {time_str}\n📚 {subj}\n🚪 {room} | 👤 {teacher}"


def format_day_schedule(lessons: List[Dict], title: str) -> str:
    if not lessons:
        return f"<b>{title}</b>\n\nПар нет 🎉"
    lines = [f"<b>{title}</b>\n"]
    for les in sorted(lessons, key=lambda x: x.get("lessonNumber", 0)):
        lines.append(format_lesson(les))
        lines.append("")
    return "\n".join(lines).strip()


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Сегодня"), KeyboardButton(text="📆 Завтра")],
            [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text="📢 Объявления")],
            [KeyboardButton(text="👥 Сменить группу"), KeyboardButton(text="🔔 Напоминания")],
        ],
        resize_keyboard=True
    )


def groups_keyboard(groups: List[Dict], page: int = 0, per_page: int = 8) -> InlineKeyboardMarkup:
    start = page * per_page
    end = start + per_page
    chunk = groups[start:end]
    buttons = []
    for g in chunk:
        buttons.append([InlineKeyboardButton(
            text=g["name"],
            callback_data=f"grp:{g['id']}:{g['name']}"
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"page:{page-1}"))
    if end < len(groups):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"page:{page+1}"))
    if nav:
        buttons.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    if user and user.get("group_id"):
        await message.answer(
            f"Привет! Твоя группа: <b>{user['group_name']}</b>\n\n"
            "Выбери, что показать:",
            reply_markup=main_keyboard(),
            parse_mode="HTML"
        )
    else:
        await message.answer(
            "Привет! Я бот расписания <b>КСИПТ</b>.\n\n"
            "Сначала выбери свою группу:",
            parse_mode="HTML"
        )
        groups = await get_groups()
        groups = sorted(groups, key=lambda x: x["name"])
        await state.update_data(all_groups=groups)
        await message.answer("Выбери группу:", reply_markup=groups_keyboard(groups, 0))
        await state.set_state(GroupStates.waiting_group)


@router.message(F.text == "👥 Сменить группу")
@router.message(Command("group"))
async def cmd_change_group(message: Message, state: FSMContext):
    groups = await get_groups()
    groups = sorted(groups, key=lambda x: x["name"])
    await state.update_data(all_groups=groups)
    await message.answer("Выбери группу:", reply_markup=groups_keyboard(groups, 0))
    await state.set_state(GroupStates.waiting_group)


@router.callback_query(F.data.startswith("page:"))
async def cb_page(callback: CallbackQuery, state: FSMContext):
    page = int(callback.data.split(":")[1])
    data = await state.get_data()
    groups = data.get("all_groups") or await get_groups()
    groups = sorted(groups, key=lambda x: x["name"])
    await callback.message.edit_reply_markup(reply_markup=groups_keyboard(groups, page))
    await callback.answer()


@router.callback_query(F.data.startswith("grp:"))
async def cb_select_group(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":", 2)
    group_id = parts[1]
    group_name = parts[2]
    await set_user_group(callback.from_user.id, group_id, group_name)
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


@router.message(F.text == "📅 Сегодня")
@router.message(Command("today"))
async def cmd_today(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу: /group")
        return

    today = datetime.now(TIMEZONE).date()
    monday = get_monday(today)
    lessons = await get_timetable(user["group_id"], monday)
    day_lessons = [l for l in lessons if l.get("occurrenceDate", "").startswith(today.isoformat())]
    if not day_lessons:
        dow = today.isoweekday()
        day_lessons = [l for l in lessons if l.get("dayOfWeek") == dow]

    text = format_day_schedule(day_lessons, f"📅 Сегодня ({today.strftime('%d.%m.%Y')})")
    await message.answer(text, parse_mode="HTML", reply_markup=main_keyboard())


@router.message(F.text == "📆 Завтра")
@router.message(Command("tomorrow"))
async def cmd_tomorrow(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу: /group")
        return

    tomorrow = datetime.now(TIMEZONE).date() + timedelta(days=1)
    monday = get_monday(tomorrow)
    lessons = await get_timetable(user["group_id"], monday)
    day_lessons = [l for l in lessons if l.get("occurrenceDate", "").startswith(tomorrow.isoformat())]
    if not day_lessons:
        dow = tomorrow.isoweekday()
        day_lessons = [l for l in lessons if l.get("dayOfWeek") == dow]

    text = format_day_schedule(day_lessons, f"📆 Завтра ({tomorrow.strftime('%d.%m.%Y')})")
    await message.answer(text, parse_mode="HTML", reply_markup=main_keyboard())


@router.message(F.text == "🗓 Неделя")
@router.message(Command("week"))
async def cmd_week(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу: /group")
        return

    monday = get_monday()
    lessons = await get_timetable(user["group_id"], monday)

    by_day: Dict[int, List] = {}
    for l in lessons:
        dow = l.get("dayOfWeek")
        by_day.setdefault(dow, []).append(l)

    parts = [f"<b>🗓 Расписание на неделю ({monday.strftime('%d.%m')} – {(monday + timedelta(days=6)).strftime('%d.%m')})</b>\n"]
    for dow in range(1, 8):
        day_les = by_day.get(dow, [])
        if not day_les:
            continue
        day_date = monday + timedelta(days=dow - 1)
        parts.append(f"\n<b>{day_name(dow)} ({day_date.strftime('%d.%m')})</b>")
        for les in sorted(day_les, key=lambda x: x.get("lessonNumber", 0)):
            time_str = f"{les.get('startTime', '?')}–{les.get('endTime', '?')}"
            subj = les.get("subject") or "—"
            room = les.get("classroom") or "—"
            parts.append(f"  {les.get('lessonNumber')}. {time_str} | {subj} | {room}")

    text = "\n".join(parts)
    if len(text) > 4000:
        await message.answer(text[:4000], parse_mode="HTML")
        await message.answer(text[4000:], parse_mode="HTML", reply_markup=main_keyboard())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=main_keyboard())


@router.message(F.text == "📢 Объявления")
@router.message(Command("announcements"))
async def cmd_announcements(message: Message):
    anns = await get_announcements()
    active = [a for a in anns if a.get("isActive")]
    if not active:
        await message.answer("Активных объявлений нет.")
        return
    lines = ["<b>📢 Объявления:</b>\n"]
    for a in active:
        lines.append(f"• {a.get('message', '')}")
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=main_keyboard())


@router.message(F.text == "🔔 Напоминания")
@router.message(Command("reminders"))
async def cmd_reminders(message: Message):
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала выбери группу: /group")
        return
    enabled = bool(user.get("reminders_enabled", 1))
    status = "включены ✅" if enabled else "выключены ❌"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Включить", callback_data="rem:on"),
            InlineKeyboardButton(text="Выключить", callback_data="rem:off"),
        ]
    ])
    await message.answer(
        f"Напоминания сейчас <b>{status}</b>.\n"
        f"Бот будет присылать сообщение за {REMIND_BEFORE_MINUTES} мин. до начала пары.",
        parse_mode="HTML",
        reply_markup=kb
    )


@router.callback_query(F.data.startswith("rem:"))
async def cb_reminders(callback: CallbackQuery):
    enabled = callback.data == "rem:on"
    await set_reminders(callback.from_user.id, enabled)
    status = "включены ✅" if enabled else "выключены ❌"
    await callback.message.edit_text(f"Напоминания {status}")
    await callback.answer()


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "<b>Команды бота:</b>\n"
        "/start — начать\n"
        "/group — сменить группу\n"
        "/today — расписание на сегодня\n"
        "/tomorrow — на завтра\n"
        "/week — на неделю\n"
        "/announcements — объявления\n"
        "/reminders — управление напоминаниями\n\n"
        "Или используй кнопки внизу.",
        parse_mode="HTML",
        reply_markup=main_keyboard()
    )


async def check_and_send_reminders(bot: Bot):
    now = datetime.now(TIMEZONE)
    target_time = (now + timedelta(minutes=REMIND_BEFORE_MINUTES)).strftime("%H:%M")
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
                cache[gid] = await get_timetable(gid, monday)
            except Exception as e:
                logger.error(f"Ошибка получения расписания {gid}: {e}")
                continue

        lessons = cache[gid]
        for les in lessons:
            if not les.get("occurrenceDate", "").startswith(today.isoformat()):
                continue
            if les.get("startTime") == target_time:
                text = (
                    f"⏰ <b>Через {REMIND_BEFORE_MINUTES} минут начинается пара!</b>\n\n"
                    f"{format_lesson(les)}"
                )
                try:
                    await bot.send_message(user["user_id"], text, parse_mode="HTML")
                except Exception as e:
                    logger.warning(f"Не удалось отправить напоминание {user['user_id']}: {e}")


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "ВСТАВЬ_ТОКЕН_СЮДА":
        print("❌ Укажи токен бота!")
        return

    await init_db()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="today", description="Расписание на сегодня"),
        BotCommand(command="tomorrow", description="На завтра"),
        BotCommand(command="week", description="На неделю"),
        BotCommand(command="group", description="Сменить группу"),
        BotCommand(command="announcements", description="Объявления"),
        BotCommand(command="reminders", description="Напоминания"),
        BotCommand(command="help", description="Помощь"),
    ])

    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(check_and_send_reminders, CronTrigger(minute="*"), args=[bot])
    scheduler.start()

    logger.info("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())