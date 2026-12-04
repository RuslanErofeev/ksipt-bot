"""
Бот расписания КСИПТ — версия с отладкой и синхронизацией с сайтом
"""

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, date
from typing import Optional, List, Dict, Any, Tuple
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
from apscheduler.triggers.interval import IntervalTrigger

BOT_TOKEN = os.getenv("BOT_TOKEN")
TIMEZONE = ZoneInfo("Europe/Moscow")
DB_PATH = "ksipt_bot.db"
SYNC_INTERVAL_MINUTES = 30

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_BASE = os.getenv("API_BASE", "https://ksiptrasp.ru/api").rstrip("/")


class GroupStates(StatesGroup):
    waiting = State()


def calc_hash(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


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
        await db.execute("""
            CREATE TABLE IF NOT EXISTS groups_cache (
                group_id TEXT PRIMARY KEY,
                group_name TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS schedule_cache (
                group_id TEXT NOT NULL,
                week_start TEXT NOT NULL,
                lessons_json TEXT NOT NULL,
                data_hash TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (group_id, week_start)
            )
        """)
        await db.commit()


async def get_user(user_id: int) -> Optional[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_active_groups_with_users() -> List[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT group_id, group_name, GROUP_CONCAT(user_id) AS user_ids
            FROM users
            WHERE group_id IS NOT NULL AND group_id != ''
            GROUP BY group_id, group_name
        """) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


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


async def save_groups_cache(groups: List[Dict]):
    now_iso = datetime.now(TIMEZONE).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        for g in groups:
            gid = str(g.get("id") or g.get("groupId") or "")
            gname = str(g.get("name") or g.get("title") or gid)
            if not gid:
                continue
            await db.execute("""
                INSERT INTO groups_cache (group_id, group_name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    group_name = excluded.group_name,
                    updated_at = excluded.updated_at
            """, (gid, gname, now_iso))
        await db.commit()


async def get_cached_groups() -> List[Dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT group_id AS id, group_name AS name, updated_at FROM groups_cache ORDER BY group_name") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_cached_schedule(group_id: str, monday: date) -> Optional[Dict]:
    week = monday.strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT lessons_json, data_hash, updated_at
            FROM schedule_cache
            WHERE group_id = ? AND week_start = ?
        """, (str(group_id), week)) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            return {
                "lessons": json.loads(row["lessons_json"]),
                "data_hash": row["data_hash"],
                "updated_at": row["updated_at"],
            }


async def save_cached_schedule(group_id: str, monday: date, lessons: List[Dict]) -> Tuple[bool, str]:
    week = monday.strftime("%Y-%m-%d")
    new_hash = calc_hash(lessons)
    now_iso = datetime.now(TIMEZONE).isoformat()
    existing = await get_cached_schedule(group_id, monday)
    changed = existing is not None and existing["data_hash"] != new_hash

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO schedule_cache (group_id, week_start, lessons_json, data_hash, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(group_id, week_start) DO UPDATE SET
                lessons_json = excluded.lessons_json,
                data_hash = excluded.data_hash,
                updated_at = excluded.updated_at
        """, (str(group_id), week, json.dumps(lessons, ensure_ascii=False), new_hash, now_iso))
        await db.commit()

    return changed, new_hash


async def api_get(path: str, retries: int = 3) -> Any:
    url = f"{API_BASE}{path}"
    last_err: Optional[Exception] = None

    for attempt in range(1, retries + 1):
        logger.info(f"Запрос (попытка {attempt}/{retries}): {url}")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                    text = await resp.text()
                    logger.info(f"Статус: {resp.status}, длина ответа: {len(text)}")
                    if resp.status != 200:
                        raise Exception(f"HTTP {resp.status}: {text[:200]}")
                    try:
                        return await resp.json()
                    except Exception:
                        raise Exception(f"Не JSON: {text[:300]}")
        except Exception as e:
            last_err = e
            logger.warning(f"Ошибка запроса к {url} (попытка {attempt}): {e}")
            if attempt < retries:
                await asyncio.sleep(1.5 * attempt)

    raise Exception(f"{last_err}")


async def fetch_groups_from_api() -> List[Dict]:
    data = await api_get("/groups")
    if not isinstance(data, list):
        raise Exception(f"Ожидался список, получено: {type(data)}")
    normalized = []
    for g in data:
        gid = str(g.get("id") or g.get("groupId") or "")
        gname = str(g.get("name") or g.get("title") or gid)
        if gid:
            normalized.append({"id": gid, "name": gname})
    normalized.sort(key=lambda x: x["name"])
    await save_groups_cache(normalized)
    return normalized


async def get_groups(force_sync: bool = False) -> List[Dict]:
    if not force_sync:
        cached = await get_cached_groups()
        if cached:
            return cached
    return await fetch_groups_from_api()


async def fetch_timetable_from_api(group_id: str, monday: date) -> List[Dict]:
    week = monday.strftime("%Y-%m-%d")
    data = await api_get(f"/groups/{group_id}/timetable?weekStart={week}")
    if not isinstance(data, list):
        raise Exception(f"Расписание не список: {type(data)}")
    return data


async def sync_group_week(group_id: str, monday: date) -> Tuple[List[Dict], bool, str]:
    lessons = await fetch_timetable_from_api(group_id, monday)
    changed, _ = await save_cached_schedule(group_id, monday, lessons)
    updated_at = datetime.now(TIMEZONE).strftime("%d.%m %H:%M")
    return lessons, changed, updated_at


async def get_timetable(group_id: str, monday: date, sync_first: bool = True) -> Tuple[List[Dict], str, bool]:
    if sync_first:
        try:
            lessons, _, updated_at = await sync_group_week(group_id, monday)
            return lessons, f"обновлено {updated_at}", False
        except Exception as e:
            logger.warning(f"Не удалось синхронизировать расписание ({group_id}, {monday}): {e}")
            cached = await get_cached_schedule(group_id, monday)
            if cached:
                dt_str = datetime.fromisoformat(cached["updated_at"]).astimezone(TIMEZONE).strftime("%d.%m %H:%M")
                return cached["lessons"], f"кэш от {dt_str}", True
            raise

    cached = await get_cached_schedule(group_id, monday)
    if cached:
        dt_str = datetime.fromisoformat(cached["updated_at"]).astimezone(TIMEZONE).strftime("%d.%m %H:%M")
        return cached["lessons"], f"кэш от {dt_str}", False
    lessons, _, updated_at = await sync_group_week(group_id, monday)
    return lessons, f"обновлено {updated_at}", False


async def notify_schedule_changed(bot: Bot, user_ids_csv: str, group_name: str, monday: date):
    user_ids = [int(uid) for uid in (user_ids_csv or "").split(",") if uid.strip().isdigit()]
    if not user_ids:
        return
    week_str = monday.strftime("%d.%m.%Y")
    text = (
        f"🔔 Обновилось расписание группы <b>{group_name}</b> (неделя от {week_str}).\n"
        f"Нажми «📅 Сегодня» или «📆 Завтра», чтобы посмотреть изменения."
    )
    async with aiosqlite.connect(DB_PATH) as db:
        for uid in user_ids:
            async with db.execute("SELECT reminders FROM users WHERE user_id = ?", (uid,)) as cur:
                row = await cur.fetchone()
            if row and row[0]:
                try:
                    await bot.send_message(uid, text, parse_mode="HTML")
                except Exception as e:
                    logger.warning(f"Не удалось отправить уведомление пользователю {uid}: {e}")


async def run_background_sync(bot: Bot):
    logger.info("Запуск фоновой синхронизации с сайтом...")
    try:
        await fetch_groups_from_api()
    except Exception as e:
        logger.warning(f"Фоновое обновление групп не удалось: {e}")

    active_groups = await get_active_groups_with_users()
    cur_mon = monday_of()
    next_mon = cur_mon + timedelta(days=7)

    for item in active_groups:
        gid = item["group_id"]
        gname = item["group_name"] or gid
        for mon in (cur_mon, next_mon):
            try:
                _, changed, _ = await sync_group_week(gid, mon)
                if changed:
                    logger.info(f"Обнаружены изменения в расписании группы {gname} ({mon})")
                    await notify_schedule_changed(bot, item.get("user_ids", ""), gname, mon)
            except Exception as e:
                logger.warning(f"Ошибка синхронизации группы {gid} ({mon}): {e}")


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


def format_day(lessons: List[Dict], title: str, sync_note: str = "") -> str:
    header = f"<b>{title}</b>" + (f"\n<i>{sync_note}</i>" if sync_note else "")
    if not lessons:
        return f"{header}\n\nПар нет"
    lines = [header, ""]
    for les in sorted(lessons, key=lambda x: x.get("lessonNumber", 0)):
        lines.append(format_lesson(les))
        lines.append("")
    return "\n".join(lines).strip()


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Сегодня"), KeyboardButton(text="📆 Завтра")],
            [KeyboardButton(text="🗓 Неделя"), KeyboardButton(text="🔄 Обновить")],
            [KeyboardButton(text="👥 Сменить группу")],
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
        rows.append([InlineKeyboardButton(text=name, callback_data=f"g:{gid}")])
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
    groups = data.get("groups") or await get_cached_groups()
    await callback.message.edit_reply_markup(reply_markup=groups_kb(groups, page))
    await callback.answer()


@router.callback_query(F.data.startswith("g:"))
async def select_group(callback: CallbackQuery, state: FSMContext):
    try:
        gid = callback.data.split(":", 1)[1]
        data = await state.get_data()
        groups = data.get("groups") or await get_cached_groups()
        g_map = {str(g.get("id")): g.get("name") for g in groups}
        gname = g_map.get(gid) or gid

        await save_group(callback.from_user.id, gid, gname)
        await state.clear()
        await callback.message.edit_text(f"✅ Группа: <b>{gname}</b>", parse_mode="HTML")
        await callback.message.answer("Готово! Синхронизирую расписание...", reply_markup=main_kb())

        try:
            await sync_group_week(gid, monday_of())
        except Exception as e:
            logger.warning(f"Первичная синхронизация после выбора группы не удалась: {e}")
    except Exception as e:
        await callback.message.answer(f"Ошибка сохранения: {e}")
    await callback.answer()


@router.message(F.text == "🔄 Обновить")
@router.message(Command("sync"))
async def manual_sync(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу")
        return

    status_msg = await message.answer("🔄 Синхронизирую данные с сайтом...")
    try:
        await fetch_groups_from_api()
        cur_mon = monday_of()
        _, changed_cur, updated_at = await sync_group_week(user["group_id"], cur_mon)
        try:
            _, changed_next, _ = await sync_group_week(user["group_id"], cur_mon + timedelta(days=7))
        except Exception:
            changed_next = False

        diff_text = "обнаружены изменения" if (changed_cur or changed_next) else "изменений нет"
        await status_msg.edit_text(
            f"✅ Синхронизация завершена ({updated_at})\nГруппа: <b>{user['group_name']}</b> — {diff_text}.",
            parse_mode="HTML"
        )
    except Exception as e:
        logger.exception("Ошибка ручной синхронизации")
        await status_msg.edit_text(f"❌ Ошибка синхронизации:\n<code>{e}</code>", parse_mode="HTML")


@router.message(F.text == "📅 Сегодня")
@router.message(Command("today"))
async def today(message: Message):
    user = await get_user(message.from_user.id)
    if not user or not user.get("group_id"):
        await message.answer("Сначала выбери группу")
        return
    try:
        cur_date = datetime.now(TIMEZONE).date()
        lessons, sync_note, _ = await get_timetable(user["group_id"], monday_of(cur_date), sync_first=True)
        day = [l for l in lessons if str(l.get("occurrenceDate", "")).startswith(cur_date.isoformat())]
        if not day:
            day = [l for l in lessons if l.get("dayOfWeek") == cur_date.isoweekday()]
        text = format_day(day, f"📅 Сегодня — {user['group_name']}", sync_note)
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
        lessons, sync_note, _ = await get_timetable(user["group_id"], monday_of(tom), sync_first=True)
        day = [l for l in lessons if str(l.get("occurrenceDate", "")).startswith(tom.isoformat())]
        if not day:
            day = [l for l in lessons if l.get("dayOfWeek") == tom.isoweekday()]
        text = format_day(day, f"📆 Завтра — {user['group_name']}", sync_note)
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
        lessons, sync_note, _ = await get_timetable(user["group_id"], mon, sync_first=True)
        by_day = {}
        for l in lessons:
            by_day.setdefault(l.get("dayOfWeek"), []).append(l)
        parts = [f"<b>🗓 Неделя — {user['group_name']}</b>\n<i>{sync_note}</i>\n"]
        for d in range(1, 8):
            day_les = by_day.get(d, [])
            if not day_les:
                continue
            dt = mon + timedelta(days=d - 1)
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

    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        run_background_sync,
        trigger=IntervalTrigger(minutes=SYNC_INTERVAL_MINUTES),
        args=[bot],
        id="ksipt_sync",
        replace_existing=True,
    )
    scheduler.start()

    await bot.set_my_commands([
        BotCommand(command="start", description="Старт"),
        BotCommand(command="today", description="Сегодня"),
        BotCommand(command="tomorrow", description="Завтра"),
        BotCommand(command="week", description="Неделя"),
        BotCommand(command="sync", description="Синхронизировать с сайтом"),
        BotCommand(command="group", description="Сменить группу"),
    ])
    logger.info("Бот запущен с фоновой синхронизацией")
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())