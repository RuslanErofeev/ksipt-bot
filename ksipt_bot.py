"""
Бот расписания КСИПТ — версия с отладкой и синхронизацией с сайтом
"""

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, date
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp.resolver import ThreadedResolver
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
FALLBACK_GROUPS_PATH = Path("groups_fallback.json")
SYNC_INTERVAL_MINUTES = 30

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_BASE = os.getenv("API_BASE", "https://ksiptrasp.ru/api").rstrip("/")
PROXY_URL = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None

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

async def toggle_reminders(user_id: int) -> int:
    user = await get_user(user_id)
    current = int(user["reminders"]) if user and user.get("reminders") is not None else 1
    new_val = 0 if current else 1
    now_iso = datetime.now(TIMEZONE).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users (user_id, group_id, group_name, reminders, created_at)
            VALUES (?, NULL, NULL, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET reminders = excluded.reminders
        """, (user_id, new_val, now_iso))
        await db.commit()
    return new_val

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
            INSERT O users (user_id, group_id, group_name, reminders, created_at)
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

def load_fallback_groups_file() -> List[Dict]:
    if not FALLBACK_GROUPS_PATH.exists():
        return []
    try:
        raw = json.loads(FALLBACK_GROUPS_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        normalized = []
        for g in raw:
            gid = str(g.get("id") or g.get("groupId") or "")
            gname = str(g.get("name") or g.get("title") or gid)
            if gid:
                normalized.append({"id": gid, "name": gname})
        normalized.sort(key=lambda x: x["name"])
        return normalized
    except Exception as e:
        logger.warning(f"Ошибка чтения {FALLBACK_GROUPS_PATH}: {e}")
        return []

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
            connector = aiohttp.TCPConnector(resolver=ThreadedResolver())
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(
                    url,
                    proxy=PROXY_URL,
                    timeout=aiohttp.ClientTimeout(total=25),
                    headers={"User-Agent": "Mozilla/5.0 (KsiptScheduleBot/1.0)"},
                ) as resp:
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

async def get_groups(force_sync: bool = False) -> Tuple[List[Dict], str]:
    """
    Возвращает (groups, source_label).
    Сначала пробует кэш (если не force_sync), затем API, затем groups_fallback.json.
    """
    if not force_sync:
        cached = await get_cached_groups()
        if cached:
            return cached, "кэш"

    try:
        groups = await fetch_groups_from_api()
        return groups, "сайт"
    except Exception as e:
        logger.warning(f"Не удалось получить группы с API: {e}")
        cached = await get_cached_groups()
        if cached:
            return cached, "кэш"
        fallback = load_fallback_groups_file()
        if fallback:
            await save_groups_cache(fallback)
            return fallback, "резервный файл"
        raise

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
    user_ids = [user_ids = [int(uid) for uid in (user_ids_csv or "").split(",") if uid.strip().isdigit()]
