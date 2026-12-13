from concurrent.futures import ThreadPoolExecutor, as_completed
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List, Any, Tuple
import pickle
import time
import sys
import requests
import urllib3
from requests import RequestException
from threading import Thread
from utils.app_config import (
    CACHE_PROJECTS_ENABLED,
    DEFAULT_AREA,
    REQUEST_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
    RETRY_SLEEP_SECONDS,
    SFERA_BASE_URL,
    SFERA_PASSWORD,
    SFERA_USERNAME,
    RESOURCE_DIR
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


BASE_URL = SFERA_BASE_URL
TASK_URL = f"{BASE_URL}/app/tasks/api/v1/entities"
LOGIN_URL = f"{BASE_URL}/api/auth/login"
FUNDING_CACHE_DB = RESOURCE_DIR / "funding_cache.db"
FUNDING_CACHE_LOCK = threading.Lock()
PARENT_PROJECT_TTL = 300
# Each shard owns its entries. Concurrent loads of the same parent share one request.
_PARENT_CACHES = [(threading.Lock(), {}) for _ in range(64)]


def _parent_cache(number):
    return _PARENT_CACHES[hash(number) % len(_PARENT_CACHES)]

sfera_attributes = ['number', 'name', 'description', 'relations', 'status', 'assignee', 'systems', 'dueDate', 'estimation', 'label', 'parent', 'projectConsumer']
atributes = ''
for atr in sfera_attributes[:-1]:
    atributes += f'{atr}%2C'
atributes += sfera_attributes[-1]


def _notify(progress_callback, message):
    if progress_callback:
        progress_callback(message)
    else:
        print(message)


def _init_funding_cache_db():
    with FUNDING_CACHE_LOCK:
        conn = sqlite3.connect(FUNDING_CACHE_DB)
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS funding_cache (
                uuid TEXT PRIMARY KEY,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        conn.close()


def _load_funding_cache_from_db() -> Dict[str, Tuple[str, str]]:
    cache = {}
    with FUNDING_CACHE_LOCK:
        try:
            conn = sqlite3.connect(FUNDING_CACHE_DB)
            cursor = conn.cursor()
            cursor.execute("SELECT uuid, code, name FROM funding_cache WHERE code != '' AND name != ''")
            for row in cursor.fetchall():
                cache[row[0]] = (row[1], row[2])
            conn.close()
        except Exception as e:
            _notify(None, f"Ошибка загрузки кэша проектов: {e}")
    return cache


def _save_funding_to_cache(uuids_data: Dict[str, Tuple[str, str]]) -> None:
    if not uuids_data:
        return
    with FUNDING_CACHE_LOCK:
        try:
            conn = sqlite3.connect(FUNDING_CACHE_DB)
            cursor = conn.cursor()
            now = datetime.utcnow().isoformat()
            for uuid, (code, name) in uuids_data.items():
                cursor.execute("""
                    INSERT OR REPLACE INTO funding_cache (uuid, code, name, updated_at)
                    VALUES (?, ?, ?, ?)
                """, (uuid, code, name, now))
            conn.commit()
            conn.close()
        except Exception as e:
            _notify(None, f"Ошибка сохранения кэша проектов: {e}")


def _request_record(uuid: str, token: str) -> Optional[Tuple[str, str]]:
    """Запрос к /api/v1/records/{uuid}?type=short"""
    url = f"{SFERA_BASE_URL}/app/tasks/api/v1/records/{uuid}?type=short"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    try:
        response = _request_with_retries(
            "GET", url, headers=headers, verify=False
        )
        data = response.json()
        if isinstance(data, dict):
            code = data.get("CODE") or ""
            name = data.get("NAME") or ""
            return (str(code).strip(), str(name).strip())
    except Exception:
        pass
    return None


def _extract_consumer_uuids(consumer_raw) -> List[str]:
    """Все UUID источников финансирования из произвольного значения projectConsumer."""
    if consumer_raw is None:
        return []
    if isinstance(consumer_raw, list):
        items = consumer_raw
    elif isinstance(consumer_raw, str):
        items = [consumer_raw]
    else:
        return []

    uuids: List[str] = []
    for item in items:
        candidate = None
        if isinstance(item, str):
            candidate = item.strip()
        elif isinstance(item, dict):
            for key in ("id", "uuid", "value"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    candidate = val.strip()
                    break
        if candidate and len(candidate) == 36:
            candidate = candidate.lower()
            if candidate not in uuids:
                uuids.append(candidate)
    return uuids


def _request_task_project_consumers(number: str, token: str) -> List[str]:
    """Получает UUID-ы projectConsumer для одной задачи по её number.

    Важно: фильтра по area намеренно нет — area родителя в Sfera-ответе
    у поля `parent` не всегда совпадает с area самой задачи (и не всегда
    приходит), а номер задачи уникален в системе.
    """
    if not CACHE_PROJECTS_ENABLED:
        return live_task_projects(number, token)
    lock, entries = _parent_cache(number)
    with lock:
        now = time.monotonic()
        cached = entries.get(number)
        if cached and cached[0] > now:
            return list(cached[1])
        projects = live_task_projects(number, token)
        if len(entries) >= 256:
            entries.pop(next(iter(entries)))
        entries[number] = (time.monotonic() + PARENT_PROJECT_TTL, tuple(projects))
        return projects


def _get_funding_info_cached(
    uuids: List[str],
    token: Optional[str] = None,
    progress_callback=None
) -> Dict[str, Tuple[str, str]]:
    """
    Возвращает dict[uuid → (code, name)] для списка UUID-проектов.
    Использует кэш SQLite + фоновые запросы в Sfera.
    """
    if not uuids:
        return {}

    # 1. Загружаем из кэша
    cached = _load_funding_cache_from_db()
    result: Dict[str, Tuple[str, str]] = {}
    missing_uuids = []

    for uuid in set(uuids):
        if uuid and uuid in cached:
            result[uuid] = cached[uuid]
        else:
            missing_uuids.append(uuid)

    # 2. Если нет токена — возвращаем только кэшированные (остальные как "Без источника")
    if not token or not missing_uuids:
        for uuid in missing_uuids:
            result[uuid] = ("", "")
        return result

    _notify(progress_callback, f"Загрузка проектов: {len(missing_uuids)} новых / {len(result)} из кэша")

    # 3. Параллельные запросы
    max_workers = min(8, len(missing_uuids))
    new_records = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_request_record, uuid, token): uuid for uuid in missing_uuids
        }
        for future in as_completed(futures):
            uuid = futures[future]
            try:
                record = future.result()
                if record and all(record):
                    new_records[uuid] = record
                else:
                    new_records[uuid] = ("", "")
            except Exception:
                new_records[uuid] = ("", "")

    # 4. Обновляем кэш и результат
    _save_funding_to_cache({uuid: record for uuid, record in new_records.items() if all(record)})
    result.update(new_records)

    return result



def _request_with_retries(method, url, *, progress_callback=None, stop_on_overload=False, timeout=REQUEST_TIMEOUT_SECONDS, **kwargs):
    last_error = None
    for attempt in range(1, REQUEST_RETRIES + 1):
        try:
            response = requests.request(method, url, timeout=timeout, **kwargs)
            response.raise_for_status()
            return response
        except RequestException as exc:
            if stop_on_overload and exc.response is not None and exc.response.status_code in (429, 503):
                raise
            last_error = exc
            _notify(
                progress_callback,
                f"Ошибка запроса к Sfera (попытка {attempt}/{REQUEST_RETRIES}): {exc}"
            )
            if attempt < REQUEST_RETRIES:
                time.sleep(RETRY_SLEEP_SECONDS)

    raise RuntimeError(f"Не удалось получить данные из Sfera после {REQUEST_RETRIES} попыток: {last_error}")


def normalize_parent(parent_raw):
    if not parent_raw:
        return []

    parent_items = parent_raw if isinstance(parent_raw, list) else [parent_raw]
    normalized = []

    for item in parent_items:
        if not isinstance(item, dict):
            continue
        parent_number = item.get('number')
        parent_name = item.get('name')
        parent_area = item.get('area') or DEFAULT_AREA

        if parent_number:
            normalized.append({
                'number': parent_number,
                'name': parent_name or parent_number,
                'area': parent_area,
            })

    return normalized


def get_sfera_token(progress_callback=None):
    get_token_headers = {
        "Content-Type": "application/json"
    }
    get_token_body = {
        "username": SFERA_USERNAME,
        "password": SFERA_PASSWORD
    }
    _notify(progress_callback, "Авторизация в Sfera...")
    response = _request_with_retries(
        "POST",
        LOGIN_URL,
        json=get_token_body,
        headers=get_token_headers,
        verify=False,
        progress_callback=progress_callback,
    )
    token = response.json()['access_token']
    return token


def project_change_request(number, project):
    return _project_list_request(number, [project])


def _project_list_request(number, projects):
    from urllib.parse import quote
    return dict(method="PATCH", url=f"{TASK_URL}/{quote(str(number), safe='')}",
                headers={"Content-Type": "application/json"}, json={"projectConsumer": projects})


def live_task_projects(number, token, *, stop_on_overload=False):
    from urllib.parse import urlencode
    query = urlencode(dict(attributes='number,projectConsumer', query=f"number = '{number}'"))
    response = _request_with_retries('GET', f"{BASE_URL}/app/tasks/api/v1/entity-views?{query}",
                                     headers={'Authorization': f'Bearer {token}'}, verify=False,
                                     stop_on_overload=stop_on_overload)
    response.raise_for_status()
    rows = response.json()['content']
    if len(rows) != 1 or rows[0].get('number') != number:
        raise ValueError('Не удалось проверить задачу')
    raw = rows[0]['projectConsumer']
    items = raw if isinstance(raw, list) else ([] if raw is None else [raw])
    projects = []
    for item in items:
        ids = _extract_consumer_uuids([item])
        if not ids:
            raise ValueError('Не удалось проверить проект')
        if ids[0] not in projects:
            projects.append(ids[0])
    return projects


def replace_task_project(number, project, token):
    set_task_projects(number, [project], token)


def set_task_projects(number, projects, token):
    spec = _project_list_request(number, projects)
    spec["headers"]["Authorization"] = f"Bearer {token}"
    response = requests.request(**spec, verify=False, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    lock, entries = _parent_cache(str(number))
    with lock:
        entries.pop(str(number), None)


def get_pagination(token, sfera_query, progress_callback=None):
    get_pages_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    get_pages_url = f"{BASE_URL}/app/tasks/api/v1/entity-views?size=20&attributes=name&query={sfera_query}"
    response = _request_with_retries(
        "GET",
        get_pages_url,
        headers=get_pages_headers,
        verify=False,
        progress_callback=progress_callback,
    )
    metadata = response.json()
    pages = int(metadata.get('totalPages', 0))
    total = metadata.get('totalElements')
    _notify(progress_callback, f"Фильтр вернул страниц: {pages}")
    return pages, int(total) if total is not None else None


def get_all_tasks(token, page, sfera_query, progress_callback=None):
    page_size = f"page={page}&size=20&"
    get_all_tasks_url = f"{BASE_URL}/app/tasks/api/v1/entity-views?{page_size}attributes={atributes}&query={sfera_query}"
    get_all_tasks_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    response = _request_with_retries(
        "GET",
        get_all_tasks_url,
        headers=get_all_tasks_headers,
        verify=False,
        progress_callback=progress_callback,
    )
    all_tasks = response.json().get('content', [])
    _notify(progress_callback, f"Страница {page + 1}: задач получено {len(all_tasks)}")
    return all_tasks


def _get_funding_info(sfera_token, consumer_id: str):
    """
    Получает информацию об источнике финансирования по consumer_id.
    Возвращает словарь с CODE и NAME или None, если данные не найдены.
    """
    funding_url = f"{BASE_URL}/app/tasks/api/v1/records/{consumer_id}?type=short"
    funding_headers = {
            "Authorization": f"Bearer {sfera_token}",
            "Content-Type": "application/json"
        }
    
    try:
        response = _request_with_retries(
            "GET", 
            funding_url, 
            headers=funding_headers,
            verify=False,
            progress_callback=None # Можно добавить callback для прогресс-бара
        )
        
        data = response.json()
        code = data.get('CODE')
        name = data.get('NAME')
        
        return {'code': code, 'name': name} if (code or name) else None

        
    except Exception as exc:
        _notify(None, f"Ошибка получения данных финансирования для {consumer_id}: {exc}")
        return None
    

def _build_task(sfera_token: str, task_data: dict, area: str) -> dict:
    try:
        consumer_uuids = _extract_consumer_uuids(task_data.get("projectConsumer"))
    except Exception:
        consumer_uuids = []

    funding_info = {
        "consumer_uuids": consumer_uuids,
        "consumer_uuid": consumer_uuids[0] if consumer_uuids else None,
        "fundings": [
            {"uuid": uuid, "code": "⏳", "name": "…"} for uuid in consumer_uuids
        ],
        "funding_code": "⏳" if consumer_uuids else "",
        "funding_name": "…" if consumer_uuids else "",
        "funding_mismatch": False,
    }

    label_raw = task_data.get('label')
    if isinstance(label_raw, dict):
        label = [label_raw.get('name')] if label_raw.get('name') else []
    elif isinstance(label_raw, list):
        label = []
        for item in label_raw:
            if isinstance(item, dict) and item.get('name'):
                label.append(item['name'])
            elif isinstance(item, str):
                label.append(item)
    elif isinstance(label_raw, str):
        label = [label_raw] if label_raw else []
    else:
        label = []

    task_due_date = task_data.get("dueDate")
    task_parents = normalize_parent(task_data.get("parent"))

    try:
        estimate_seconds = float(task_data.get("estimation"))
        task_estimation = round(estimate_seconds / 3600, 1)
    except Exception:
        estimate_seconds = 0
        task_estimation = 0

    return {
        **task_data,
        "area": area,
        "assignee": (task_data.get("assignee") or {}).get("name") or "Без исполнителя",
        "status": (task_data.get("status") or {}).get("name") or "Создано",
        "date": task_due_date,
        "label": ", ".join(label),
        "parents": task_parents,
        "estimation": task_estimation,
        "estimate_seconds": estimate_seconds,
        "systems": [s.get("name", "") for s in task_data.get("systems", [])] if task_data.get("systems") else ["! Нет Системы"],
        **funding_info
    }


def _generate_tasks_by_query(
    sfera_query: str,
    area,
    progress_callback=None,
    force_reload_projects=False,
    on_projects_done=None,
    on_progress=None,
    on_page=None,
    on_projects_ready=None,
) -> list:
    """
    В режиме on_page передаёт порции задач и возвращает готовую выборку после
    сверки родителей. Снимок сохраняет вызывающий обработчик. Для старых
    вызовов без on_page сохраняет асинхронную загрузку и локальный кэш.
    """
    token = get_sfera_token(progress_callback=progress_callback)
    if not token:
        raise ValueError("Не получен токен Сферы")

    _notify(progress_callback, "Запрос списка задач...")
    if on_progress:
        on_progress(0, None)
    areas = [area] if isinstance(area, str) else area

    def apply_projects(record, catalog, pending=False):
        fundings = []
        for uuid in record.get("consumer_uuids") or []:
            code, name = catalog.get(uuid, ("", ""))
            fundings.append({
                "uuid": uuid,
                "code": code or ("⏳" if pending else "Без источника"),
                "name": name or ("…" if pending else ""),
            })
        record.update(fundings=fundings,
                      funding_code=fundings[0]["code"] if fundings else "",
                      funding_name=fundings[0]["name"] if fundings else "")


    cached = _load_funding_cache_from_db() if CACHE_PROJECTS_ENABLED else {}
    tasks_list = []
    all_consumer_uuids = set()
    total_tasks = 0
    for team in areas:
        query = f"area%20%3D%20%27{team}%27%20and%20{sfera_query}"
        pages, total = get_pagination(token, query, progress_callback)
        total_tasks += total or 0
        # Start drawing the first team without waiting on the other teams' metadata.
        known_total = total_tasks if team == areas[-1] and total is not None else None
        _notify(progress_callback, f"Загрузка задач команды {team}")
        for page in range(pages):
            rows = get_all_tasks(token, page, query, progress_callback)
            batch = []
            for task_data in rows:
                task = _build_task(token, task_data, team)
                all_consumer_uuids.update(task["consumer_uuids"])
                apply_projects(task, cached, pending=True)
                batch.append(task)
            tasks_list.extend(batch)
            if on_page:
                on_page(batch)
            if on_progress:
                on_progress(len(tasks_list), known_total)
        total_tasks = len(tasks_list)
    if on_progress:
        on_progress(len(tasks_list), len(tasks_list))
    missing = all_consumer_uuids.difference(cached)
    if not missing and on_projects_ready:
        on_projects_ready(tasks_list)

    def load_task_projects():
        catalog = dict(cached)
        catalog.update(_get_funding_info_cached(list(missing), token, progress_callback))
        for task in tasks_list:
            apply_projects(task, catalog)
        if on_projects_ready:
            on_projects_ready(tasks_list)
        return catalog

    if not on_page:
        with open('tasks_dict.pickle', 'wb') as f:
            pickle.dump(tasks_list, f)

    _notify(progress_callback, f"Получено задач: {len(tasks_list)}. Проверяем проекты…")

    def background_funding_load():
        try:
            # 1. Карта number → task: чтобы для родителей, попавших в выборку,
            #    переиспользовать уже известные UUID-ы без лишнего запроса.
            #    Ключ — только number: area родителя в Sfera-ответе ненадёжна.
            task_index: Dict[str, dict] = {}
            for task in tasks_list:
                number = task.get("number")
                if number:
                    task_index[str(number)] = task

            # 2. Уникальные родители, для которых нужно узнать consumer_uuids.
            parents_to_resolve: List[str] = []
            seen_parent_numbers: set = set()
            for task in tasks_list:
                for parent in task.get("parents") or []:
                    p_number = parent.get("number")
                    if not p_number:
                        continue
                    p_number = str(p_number)
                    if p_number in seen_parent_numbers:
                        continue
                    seen_parent_numbers.add(p_number)
                    if p_number in task_index:
                        continue
                    parents_to_resolve.append(p_number)

            with ThreadPoolExecutor(max_workers=1) as task_loader:
                task_future = task_loader.submit(load_task_projects) if missing else None
                # 3. Запрашиваем consumer_uuids недостающих родителей параллельно.
                parent_uuids_by_number: Dict[str, List[str]] = {}
                if parents_to_resolve:
                    _notify(
                        progress_callback,
                        f"Загрузка проектов родительских задач: {len(parents_to_resolve)}",
                    )
                    max_workers = min(8, len(parents_to_resolve))
                    with ThreadPoolExecutor(max_workers=max_workers) as executor:
                        futures = {
                            executor.submit(_request_task_project_consumers, p_number, token): p_number
                            for p_number in parents_to_resolve
                        }
                        for future in as_completed(futures):
                            p_number = futures[future]
                            try:
                                parent_uuids_by_number[p_number] = future.result() or []
                            except Exception:
                                parent_uuids_by_number[p_number] = []

                funding_info = task_future.result() if task_future else dict(cached)

            # 4. Проставляем consumer_uuids каждому parent и собираем общий список UUID.
            all_uuids = set(all_consumer_uuids)
            for task in tasks_list:
                for parent in task.get("parents") or []:
                    p_number = parent.get("number")
                    if not p_number:
                        continue
                    p_number = str(p_number)
                    sibling = task_index.get(p_number)
                    if sibling is not None:
                        parent_uuids = list(sibling.get("consumer_uuids") or [])
                    else:
                        parent_uuids = list(parent_uuids_by_number.get(p_number) or [])
                    parent["consumer_uuids"] = parent_uuids
                    parent["consumer_uuid"] = parent_uuids[0] if parent_uuids else None
                    for uuid in parent_uuids:
                        all_uuids.add(uuid)

            funding_info.update(_get_funding_info_cached(
                list(all_uuids.difference(all_consumer_uuids)), token, progress_callback
            ))
            for task in tasks_list:
                task_uuids = task.get("consumer_uuids") or []
                parent_uuids_union: set = set()
                for parent in task.get("parents") or []:
                    p_uuids = list(parent.get("consumer_uuids") or [])
                    apply_projects(parent, funding_info)
                    parent_uuids_union.update(p_uuids)

                # Рассогласование: у задачи есть источники и хоть один из них
                # не покрыт объединением источников всех её родителей.
                if task.get("parents") and task_uuids:
                    task["funding_mismatch"] = not set(task_uuids).issubset(parent_uuids_union)
                else:
                    task["funding_mismatch"] = False
        except Exception as e:
            if on_page:
                raise
            _notify(progress_callback, f"Ошибка фоновой загрузки проектов: {e}")
        finally:
            try:
                if not on_page:
                    with open('tasks_dict.pickle', 'wb') as f:
                        pickle.dump(tasks_list, f)
            finally:
                if on_projects_done:
                    on_projects_done()

    # Фоновая загрузка нужна, даже если у самих задач нет consumer'ов:
    # их могут иметь родительские задачи.
    has_parents = any(task.get("parents") for task in tasks_list)
    if all_consumer_uuids or has_parents:
        # Streaming callers already run in a worker and commit the snapshot themselves.
        if on_page:
            background_funding_load()
        else:
            Thread(target=background_funding_load, daemon=True).start()
    else:
        # Нечего загружать — сразу сигнализируем
        if on_projects_done:
            on_projects_done()

    return tasks_list


def generate_tasks_label(query, area, progress_callback=None, on_projects_done=None, on_progress=None,
                         on_page=None, on_projects_ready=None):
    sfera_query = f"label%20%3D%20%27{query}%27"
    return _generate_tasks_by_query(sfera_query, area, progress_callback=progress_callback, on_projects_done=on_projects_done, on_progress=on_progress,
                                    on_page=on_page, on_projects_ready=on_projects_ready)


def generate_tasks_dates(start_date, end_date, label, area, progress_callback=None, on_projects_done=None, on_progress=None,
                         on_page=None, on_projects_ready=None):
    sfera_query = f"dueDate%20%3C%3D%20%22{end_date}%22%20and%20dueDate%20%3E%3D%20%22{start_date}%22"
    return _generate_tasks_by_query(sfera_query, area, progress_callback=progress_callback, on_projects_done=on_projects_done, on_progress=on_progress,
                                    on_page=on_page, on_projects_ready=on_projects_ready)
