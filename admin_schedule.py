import json
import logging
import os
from pathlib import Path
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
FALLBACK_SCHEDULE_PATH = BASE_DIR / "schedule_fallback.json"

DAYS_ORDER = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота"]
DEFAULT_ADMIN_USERNAMES = {"ruslanerof"}

admin_router = Router()


class EditScheduleStates(StatesGroup):
    waiting_lesson_value = State()
    waiting_new_lesson = State()


def get_admin_ids() -> set[int]:
    raw = os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID") or ""
    result: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return result


def get_admin_usernames() -> set[str]:
    result = set(DEFAULT_ADMIN_USERNAMES)
    raw = os.getenv("ADMIN_USERNAMES") or os.getenv("ADMIN_USERNAME") or ""
    for part in raw.replace(";", ",").split(","):
        cleaned = part.strip().lstrip("@").lower()
        if cleaned:
            result.add(cleaned)
    return result


def is_admin(user: User | None) -> bool:
    if not user:
        return False
    if user.id in get_admin_ids():
        return True
    if user.username and user.username.strip().lstrip("@").lower() in get_admin_usernames():
        return True
    return False


def load_fallback_store(path: Path = FALLBACK_SCHEDULE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"groups": {}}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if isinstance(data.get("groups"), dict):
                return data
            if data.get("days"):
                grp = str(data.get("group") or "ИВ1-25").strip().upper()
                return {"groups": {grp: data}}
    except Exception as exc:
        logger.error("Ошибка чтения %s: %s", path.name, exc)
    return {"groups": {}}


def save_fallback_store(data: dict[str, Any], path: Path = FALLBACK_SCHEDULE_PATH) -> bool:
    try:
        with path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        return True
    except Exception as exc:
        logger.error("Ошибка записи %s: %s", path.name, exc)
        return False


def ensure_group_entry(store: dict[str, Any], group: str) -> dict[str, Any]:
    groups_map = store.setdefault("groups", {})
    target = group.strip().upper()

    matched_key = None
    for key in groups_map:
        if str(key).strip().upper() == target:
            matched_key = key
            break

    if matched_key is None:
        groups_map[target] = {
            "group": target,
            "weekStart": "2026-12-07",
            "weekEnd": "2026-12-13",
            "days": [],
        }
        matched_key = target

    entry = groups_map[matched_key]
    entry["group"] = target
    entry.setdefault("weekStart", "2026-12-07")
    entry.setdefault("weekEnd", "2026-12-13")
    entry.setdefault("days", [])
    return entry


def ensure_day_entry(group_entry: dict[str, Any], day_name: str) -> dict[str, Any]:
    days = group_entry.setdefault("days", [])
    for d in days:
        if str(d.get("day", "")).strip().lower() == day_name.strip().lower():
            d.setdefault("lessons", [])
            return d

    new_day = {
        "day": day_name,
        "date": "",
        "lessons": [],
    }
    days.append(new_day)
    return new_day


def _days_keyboard(group: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(DAYS_ORDER), 2):
        chunk = DAYS_ORDER[i : i + 2]
        rows.append(
            [
                InlineKeyboardButton(
                    text=day,
                    callback_data=f"adm_day:{group}:{day}",
                )
                for day in chunk
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _lessons_keyboard(group: str, day_name: str, lessons: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, lesson in enumerate(lessons):
        num = lesson.get("number", idx + 1)
        subj = str(lesson.get("subject") or "Без названия")[:24]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"✏️ #{num} {subj}",
                    callback_data=f"adm_les:{group}:{day_name}:{idx}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="➕ Добавить пару",
                callback_data=f"adm_add:{group}:{day_name}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ К выбору дня",
                callback_data=f"adm_grp:{group}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _lesson_actions_keyboard(group: str, day_name: str, idx: int) -> InlineKeyboardMarkup:
    base = f"{group}:{day_name}:{idx}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📚 Предмет", callback_data=f"adm_fld:subject:{base}"),
                InlineKeyboardButton(text="🕒 Время", callback_data=f"adm_fld:time:{base}"),
            ],
            [
                InlineKeyboardButton(text="🚪 Кабинет", callback_data=f"adm_fld:room:{base}"),
                InlineKeyboardButton(text="👤 Препод.", callback_data=f"adm_fld:teacher:{base}"),
            ],
            [
                InlineKeyboardButton(text="🗑 Удалить пару", callback_data=f"adm_del:{base}"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Назад ко дню", callback_data=f"adm_day:{group}:{day_name}"),
            ],
        ]
    )


def _render_day_text(group: str, day_name: str, lessons: list[dict[str, Any]]) -> str:
    lines = [f"🛠 <b>Редактор резерва — {group}</b>", f"День: <b>{day_name}</b>", ""]
    if not lessons:
        lines.append("<i>Пар пока нет.</i>")
    else:
        for idx, l in enumerate(lessons):
            num = l.get("number", idx + 1)
            tm = l.get("time") or "—"
            subj = l.get("subject") or "—"
            room = l.get("room") or "—"
            teacher = l.get("teacher") or "—"
            lines.append(f"<b>{num}.</b> <code>{tm}</code> — {subj}\n    <i>каб. {room}, {teacher}</i>")
    lines.append("\nВыбери пару для правки или добавь новую:")
    return "\n".join(lines)


@admin_router.message(Command("edit_schedule"))
async def cmd_edit_schedule(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_admin(message.from_user):
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    parts = (message.text or "").split(maxsplit=1)
    group = parts[1].strip().upper() if len(parts) > 1 and parts[1].strip() else "ИВ1-25"

    await message.answer(
        f"🛠 <b>Редактор резервного расписания</b>\nГруппа: <b>{group}</b>\nВыбери день недели:",
        parse_mode="HTML",
        reply_markup=_days_keyboard(group),
    )


@admin_router.callback_query(F.data.startswith("adm_grp:"))
async def cb_adm_group(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return

    group = (callback.data or "").split(":", maxsplit=1)[1].upper()
    await callback.message.edit_text(
        f"🛠 <b>Редактор резервного расписания</b>\nГруппа: <b>{group}</b>\nВыбери день недели:",
        parse_mode="HTML",
        reply_markup=_days_keyboard(group),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_day:"))
async def cb_adm_day(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, group, day_name = (callback.data or "").split(":", maxsplit=2)
    store = load_fallback_store()
    grp_entry = ensure_group_entry(store, group)
    day_entry = ensure_day_entry(grp_entry, day_name)
    lessons = day_entry.get("lessons") or []

    await callback.message.edit_text(
        _render_day_text(group, day_name, lessons),
        parse_mode="HTML",
        reply_markup=_lessons_keyboard(group, day_name, lessons),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_les:"))
async def cb_adm_lesson(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, group, day_name, idx_str = (callback.data or "").split(":", maxsplit=3)
    idx = int(idx_str)
    store = load_fallback_store()
    grp_entry = ensure_group_entry(store, group)
    day_entry = ensure_day_entry(grp_entry, day_name)
    lessons = day_entry.get("lessons") or []

    if idx < 0 or idx >= len(lessons):
        await callback.answer("Пара не найдена", show_alert=True)
        return

    l = lessons[idx]
    text = (
        f"✏️ <b>{group}</b> — {day_name}, пара №{l.get('number', idx + 1)}\n\n"
        f"• <b>Предмет:</b> {l.get('subject') or '—'}\n"
        f"• <b>Время:</b> <code>{l.get('time') or '—'}</code>\n"
        f"• <b>Кабинет:</b> {l.get('room') or '—'}\n"
        f"• <b>Преподаватель:</b> {l.get('teacher') or '—'}\n\n"
        "Что изменить?"
    )
    await callback.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=_lesson_actions_keyboard(group, day_name, idx),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm_fld:"))
async def cb_adm_field(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, field, group, day_name, idx_str = (callback.data or "").split(":", maxsplit=4)
    labels = {
        "subject": "название предмета",
        "time": "время (например, 10:50 — 11:35)",
        "room": "кабинет (например, 4.9 или - для очистки)",
        "teacher": "ФИО преподавателя (или - для очистки)",
    }
    await state.set_state(EditScheduleStates.waiting_lesson_value)
    await state.update_data(
        group=group,
        day_name=day_name,
        idx=int(idx_str),
        field=field,
    )
    await callback.message.answer(
        f"Отправь новое значение для поля <b>{labels.get(field, field)}</b>:",
        parse_mode="HTML",
    )
    await callback.answer()


@admin_router.message(EditScheduleStates.waiting_lesson_value)
async def msg_save_field_value(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user):
        await state.clear()
        return

    data = await state.get_data()
    group = data["group"]
    day_name = data["day_name"]
    idx = int(data["idx"])
    field = data["field"]

    raw_val = (message.text or "").strip()
    new_val: str | None = None if raw_val in {"", "-", "null", "нет"} else raw_val

    store = load_fallback_store()
    grp_entry = ensure_group_entry(store, group)
    day_entry = ensure_day_entry(grp_entry, day_name)
    lessons = day_entry.get("lessons") or []

    if 0 <= idx < len(lessons):
        lessons[idx][field] = new_val
        ok = save_fallback_store(store)
        await state.clear()
        if ok:
            await message.answer(
                f"✅ Сохранено в резерв для <b>{group}</b> ({day_name}).",
                parse_mode="HTML",
            )
        else:
            await message.answer("❌ Не удалось записать файл schedule_fallback.json.")
    else:
        await state.clear()
        await message.answer("⚠️ Пара больше не найдена.")


@admin_router.callback_query(F.data.startswith("adm_del:"))
async def cb_adm_delete_lesson(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, group, day_name, idx_str = (callback.data or "").split(":", maxsplit=3)
    idx = int(idx_str)

    store = load_fallback_store()
    grp_entry = ensure_group_entry(store, group)
    day_entry = ensure_day_entry(grp_entry, day_name)
    lessons = day_entry.get("lessons") or []

    if 0 <= idx < len(lessons):
        lessons.pop(idx)
        save_fallback_store(store)

    await callback.message.edit_text(
        _render_day_text(group, day_name, lessons),
        parse_mode="HTML",
        reply_markup=_lessons_keyboard(group, day_name, lessons),
    )
    await callback.answer("Пара удалена")


@admin_router.callback_query(F.data.startswith("adm_add:"))
async def cb_adm_add_lesson(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user):
        await callback.answer("Нет доступа", show_alert=True)
        return

    _, group, day_name = (callback.data or "").split(":", maxsplit=2)
    await state.set_state(EditScheduleStates.waiting_new_lesson)
    await state.update_data(group=group, day_name=day_name)
    await callback.message.answer(
        "Отправь новую пару одной строкой через символ <code>|</code>:\n"
        "<code>Номер | Время | Предмет | Кабинет | Преподаватель</code>\n\n"
        "Пример:\n"
        "<code>3 | 10:50 — 11:35 | Математика | 4.9 | Шалдина Анна Валерьевна</code>",
        parse_mode="HTML",
    )
    await callback.answer()


@admin_router.message(EditScheduleStates.waiting_new_lesson)
async def msg_create_lesson(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user):
        await state.clear()
        return

    data = await state.get_data()
    group = data["group"]
    day_name = data["day_name"]

    parts = [p.strip() for p in (message.text or "").split("|")]
    if len(parts) < 3 or not parts[2]:
        await message.answer(
            "⚠️ Нужны минимум <b>Номер | Время | Предмет</b>. Попробуй ещё раз:",
            parse_mode="HTML",
        )
        return

    num_raw = parts[0]
    lesson_num = int(num_raw) if num_raw.isdigit() else 1
    time_str = parts[1] or None
    subject = parts[2]
    room = parts[3] if len(parts) > 3 and parts[3] not in {"", "-"} else None
    teacher = parts[4] if len(parts) > 4 and parts[4] not in {"", "-"} else None

    store = load_fallback_store()
    grp_entry = ensure_group_entry(store, group)
    day_entry = ensure_day_entry(grp_entry, day_name)
    lessons = day_entry.setdefault("lessons", [])

    lessons.append(
        {
            "number": lesson_num,
            "time": time_str,
            "subject": subject,
            "teacher": teacher,
            "room": room,
            "building": None,
            "type": "Обычное",
        }
    )
    lessons.sort(key=lambda item: int(item.get("number") or 0))
    ok = save_fallback_store(store)
    await state.clear()

    if ok:
        await message.answer(
            f"✅ Пара добавлена в резерв для <b>{group}</b> ({day_name}).",
            parse_mode="HTML",
        )
    else:
        await message.answer("❌ Не удалось сохранить schedule_fallback.json.")