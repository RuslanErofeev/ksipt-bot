r=connector) as session:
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
    user_ids = [
