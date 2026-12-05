import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
FALLBACK_SCHEDULE_PATH = BASE_DIR / "schedule_fallback.json"


def load_fallback_data(path: Path = FALLBACK_SCHEDULE_PATH) -> dict[str, Any] | None:
    if not path.exists():
        logger.warning("Резервный файл %s не найден", path.name)
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Ошибка чтения %s: %s", path.name, exc)
        return None


def get_group_fallback(group: str, path: Path = FALLBACK_SCHEDULE_PATH) -> dict[str, Any] | None:
    raw = load_fallback_data(path)
    if not raw:
        return None

    target = group.strip().upper()
    groups_map = raw.get("groups")

    if isinstance(groups_map, dict):
        if target in groups_map and isinstance(groups_map[target], dict):
            return groups_map[target]
        for key, value in groups_map.items():
            if str(key).strip().upper() == target and isinstance(value, dict):
                return value
        return None

    # На случай если в JSON лежит одна группа без обёртки "groups"
    if raw.get("days"):
        return raw

    return None


def format_fallback_day(
    group: str,
    day_name: str,
    path: Path = FALLBACK_SCHEDULE_PATH,
) -> str | None:
    group_data = get_group_fallback(group, path)
    if not group_data:
        return None

    group_name = group_data.get("group") or group
    days = group_data.get("days") or []

    day_block = next(
        (d for d in days if str(d.get("day", "")).strip().lower() == day_name.strip().lower()),
        None,
    )

    if not day_block or not day_block.get("lessons"):
        text = f"📅 <b>{group_name}</b> — {day_name}\n\nПар по расписанию нет."
    else:
        date_str = day_block.get("date", "")
        header = f"📅 <b>{group_name}</b> — {day_name}"
        if date_str:
            header += f" ({date_str})"
        lines = [header, ""]

        for lesson in day_block["lessons"]:
            num = lesson.get("number", "•")
            time_str = lesson.get("time") or "время не указано"
            subject = lesson.get("subject") or "Предмет не указан"
            room = lesson.get("room")
            teacher = lesson.get("teacher")

            line = f"<b>{num}.</b> <code>{time_str}</code> — {subject}"
            extras = []
            if room:
                extras.append(f"каб. {room}")
            if teacher:
                extras.append(teacher)
            if extras:
                line += f"\n    <i>{', '.join(extras)}</i>"
            lines.append(line)

        text = "\n".join(lines)

    week_start = group_data.get("weekStart", "2026-12-07")
    week_end = group_data.get("weekEnd", "2026-12-13")
    text += f"\n\n⚠️ <i>Показано резервное расписание ({week_start} — {week_end}).</i>"
    return text