from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime
from pathlib import Path
import sys
from queue import SimpleQueue
from requests.exceptions import HTTPError, Timeout, ConnectionError as RequestConnectionError
from threading import Lock, Thread
from uuid import uuid4
from io import BytesIO, StringIO
import csv
import json
import logging
import sqlite3
import pickle
from flask import Response, send_file
from utils.transfer_history import history_db, start_batch, record
from utils.project_report import build_report, write_workbook
from flask import Flask, jsonify, redirect, render_template, request, url_for

from utils.app_config import (
    APP_DEBUG,
    APP_HOST,
    APP_PORT,
    TRANSFER_WORKERS,
    ASSIGNEE_ORDER,
    AVAILABLE_AREAS,
    DEFAULT_AREA,
    SYSTEM_ORDER,
    PROJECTS_ORDER,
    CACHE_PROJECTS_ENABLED,
    RESOURCE_DIR,
    SFERA_BASE_URL,
)
from utils.sfera_api import (
    replace_task_project, project_change_request, live_task_projects, set_task_projects,
    _load_funding_cache_from_db,
    generate_tasks_dates, 
    generate_tasks_label, 
    _init_funding_cache_db,
    FUNDING_CACHE_DB,
    FUNDING_CACHE_LOCK,
    _get_funding_info_cached,
    get_sfera_token,
)
RESOURCE_APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


if CACHE_PROJECTS_ENABLED:
    _init_funding_cache_db()


app = Flask(
    __name__,
    template_folder=str(RESOURCE_APP_DIR / "templates"),
    static_folder=str(RESOURCE_APP_DIR / "static"),
)
app.json.ensure_ascii = False


@app.template_filter('estimate')
def format_estimate(value):
    formatted = f"{value:.3f}".rstrip('0').rstrip('.')
    return ('0' if formatted == '-0' else formatted).replace('.', ',')


tasks = []
last_fetch_params = None
_pickle_path = Path('tasks_dict.pickle')
if _pickle_path.exists():
    try:
        with _pickle_path.open('rb') as stream:
            tasks = pickle.load(stream)
            # Old snapshots contain just the task list.
            if stream.peek(1):
                last_fetch_params = pickle.load(stream)
    except Exception:
        app.logger.exception('Не удалось прочитать сохранённую выборку')

transfer_lock = Lock()
fetch_jobs_lock = Lock()
fetch_jobs = {}
projects_loading = False
active_job = None


def board_row(task):
    """Expose only the fields used by the board, never the raw API payload."""
    def record(item):
        return dict(number=item.get('number'), area=item.get('area') or DEFAULT_AREA,
                    name=item.get('name') or '', projects=current_projects(item),
                    fundings=_task_fundings_list(item))

    systems = task.get('systems') or []
    return dict(record(task), systems=[systems] if isinstance(systems, str) else systems,
                assignee=task.get('assignee') or 'Без исполнителя',
                status=task.get('status') or 'Создано', date=task.get('date'),
                estimation=task.get('estimation') or 0, label=task.get('label'),
                description=task.get('description') or '',
                parents=[record(p) for p in task.get('parents') or []],
                mismatch=bool(task.get('funding_mismatch')))


def start_job(params):
    global active_job, projects_loading
    # Reserve the dataset before starting the thread. Transfers must not race a refresh.
    if not transfer_lock.acquire(blocking=False):
        return None
    try:
        with fetch_jobs_lock:
            if active_job:
                return None
            job_id = uuid4().hex
            while len(fetch_jobs) >= 16:
                del fetch_jobs[next(iter(fetch_jobs))]
            fetch_jobs[job_id] = dict(params=params, status='running', message='Получаем задачи…',
                                      logs=[], error=None, progress_current=0, progress_total=None,
                                      partial=[], revision=0)
            active_job = job_id
            projects_loading = True
            return job_id
    finally:
        transfer_lock.release()


def run_fetch_job(job_id):
    global tasks, last_fetch_params, active_job, projects_loading
    job = fetch_jobs[job_id]
    params = job['params']

    def log(message):
        with fetch_jobs_lock:
            job['message'] = message
            job['logs'].append(message)
            del job['logs'][:-20]

    def progress(current, total):
        with fetch_jobs_lock:
            job.update(progress_current=current, progress_total=total)

    def publish(batch):
        # Keep the previous complete selection available for reports and error recovery.
        rows = [board_row(task) for task in batch]
        with fetch_jobs_lock:
            job['partial'].extend(rows)

    def projects_ready(records):
        rows = [board_row(task) for task in records]
        with fetch_jobs_lock:
            job.update(partial=rows, revision=1, message='Сверяем родительские задачи…')

    callbacks = dict(on_page=publish, on_projects_ready=projects_ready,
                     on_progress=progress, progress_callback=log)
    try:
        if params['mode'] == 'dates':
            start, end = params['start_date'], params['end_date']
            label = datetime.fromisoformat(start).strftime('%d.%m') + '-' + datetime.fromisoformat(end).strftime('%d.%m.%Y')
            loaded = generate_tasks_dates(start, end, label, params['area'], **callbacks)
        else:
            loaded = generate_tasks_label(params['label'], params['area'], **callbacks)

        warning = save_snapshot(loaded, params)
    except Exception:
        app.logger.exception('Ошибка загрузки задач')
        result = dict(status='error', error='Не удалось загрузить задачи. Проверьте соединение и повторите запрос.')
    else:
        result = dict(status='done', message=warning or 'Задачи загружены', warning=warning)
    with fetch_jobs_lock:
        if result['status'] == 'done':
            tasks, last_fetch_params = loaded, params
        job.update(result)
        job.pop('partial', None)
        active_job = None
        projects_loading = False


@app.route('/')
def query_page():
    return redirect(url_for('kanban'))


@app.get('/api/v1/projects-status')
def get_projects_status():
    with fetch_jobs_lock:
        return jsonify(loading=projects_loading, task_projects_pending=bool(active_job and not fetch_jobs[active_job]['revision']))



@app.route('/api/v1/fetch-project-cache', methods=['GET'])
def fetch_project_cache():
    """
    Возвращает прогресс загрузки/обновления кэша проектов.
    Поддерживает ?force=true для принудительного обновления (в фоне).
    """
    force = request.args.get("force", "false").lower() == "true"
    
    # Статусы: 'idle' | 'loading' | 'completed'
    status_file = RESOURCE_DIR / ".funding_cache_status.json"
    try:
        if status_file.exists():
            with open(status_file, "r") as f:
                status = json.load(f)
        else:
            status = {"status": "idle", "loaded": 0, "total": 0}
    except Exception:
        status = {"status": "error"}

    # Если force=true — обновляем в фоне
    if force and CACHE_PROJECTS_ENABLED:
        def refresh():
            try:
                with FUNDING_CACHE_LOCK:
                    conn = sqlite3.connect(FUNDING_CACHE_DB)
                    cursor = conn.cursor()
                    # Удаляем старые записи (или можно обновить по updated_at)
                    cursor.execute("DELETE FROM funding_cache")
                    conn.commit()
                    conn.close()
                
                # Получаем текущий список задач и UUID из кэша
                uuids = set()
                try:
                    if Path('tasks_dict.pickle').exists():
                        with open('tasks_dict.pickle', 'rb') as f:
                            tasks_list = pickle.load(f)
                            for t in tasks_list:
                                c = t.get("consumer_uuid")
                                if isinstance(c, str) and len(c) == 36:
                                    uuids.add(c)
                except Exception:
                    pass

                # Загружаем заново (в той же функции _get_funding_info_cached)
                token = get_sfera_token()
                if token:
                    res = _get_funding_info_cached(list(uuids), token=token)
                    # Статус обновится при сохранении в DB
            except Exception as e:
                pass

        Thread(target=refresh, daemon=True).start()
        status["status"] = "loading"

    return jsonify({
        **status,
        "cache_file": str(FUNDING_CACHE_DB),
        "enabled": CACHE_PROJECTS_ENABLED
    })


def fetch_parameters():
    areas = list(dict.fromkeys(request.form.getlist('area')))
    if not areas or not set(areas).issubset(AVAILABLE_AREAS):
        raise ValueError('Выберите хотя бы одну доступную команду')
    if request.form.get('mode') == 'dates':
        try:
            start = date.fromisoformat(request.form.get('start_date', ''))
            end = date.fromisoformat(request.form.get('end_date', ''))
        except ValueError:
            raise ValueError('Укажите обе даты') from None
        if start > end:
            raise ValueError('Начало периода не может быть позже окончания')
        return dict(mode='dates', area=areas, start_date=start.isoformat(), end_date=end.isoformat())

    label = request.form.get('query_label', '').strip()
    if not label:
        raise ValueError('Укажите метку')
    return dict(mode='label', label=label, area=areas)


@app.post('/start-fetch')
@app.post('/fetch-tasks')
@app.post('/refresh-tasks')
def start_fetch():
    try:
        params = last_fetch_params if request.path == '/refresh-tasks' else fetch_parameters()
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not params or not set(params['area']).issubset(AVAILABLE_AREAS):
        return jsonify(ok=False, error='Сначала выберите команды и период'), 400
    job_id = start_job(params)
    if not job_id:
        return jsonify(ok=False, error='Уже выполняется загрузка или перенос. Дождитесь завершения.'), 409
    if request.path == '/refresh-tasks':
        run_fetch_job(job_id)
        error = fetch_jobs[job_id]['error']
        return jsonify(ok=not error, error=error), 500 if error else 200

    try:
        Thread(target=run_fetch_job, args=(job_id,), daemon=True).start()
    except RuntimeError:
        # Keep the reservation until the synchronous fallback completes.
        run_fetch_job(job_id)
    if request.path == '/fetch-tasks':
        return redirect(url_for('kanban'))
    return jsonify(ok=True, job_id=job_id)


@app.get('/fetch-status/<job_id>')
def fetch_status(job_id):
    after = max(0, request.args.get('after', 0, type=int))
    with fetch_jobs_lock:
        job = fetch_jobs.get(job_id)
        if not job:
            return jsonify(ok=False, error='Загрузка не найдена'), 404
        state = {k: v for k, v in job.items() if k != 'partial'}
        state['logs'] = list(job['logs'])
        if 'after' in request.args and job['status'] == 'running':
            state['reset'] = request.args.get('revision', 0, type=int) != job['revision']
            state['rows'] = job['partial'][0 if state['reset'] else after:]
    return jsonify(ok=True, **state)


@app.get('/api/v1/board')
def board_data():
    with fetch_jobs_lock:
        snapshot, params, job_id = tasks, last_fetch_params, active_job
        pending = fetch_jobs[job_id]['params'] if job_id else None
    return jsonify(rows=[board_row(t) for t in snapshot], params=params, job_id=job_id, pending=pending)


@app.get('/kanban')
def kanban():
    return render_template('kanban.html', areas=AVAILABLE_AREAS, default_area=DEFAULT_AREA,
                           sfera_base_url=SFERA_BASE_URL.rstrip('/'),
                           order=dict(source=PROJECTS_ORDER, systems=SYSTEM_ORDER, assignee=ASSIGNEE_ORDER))


@app.context_processor
def navigation():
    return dict(mismatch_count=sum(bool(t.get('funding_mismatch')) for t in tasks),
                fetching=projects_loading)



@app.route('/mismatch-report')
def mismatch_report():
    """Отчёт по задачам, в которых источники финансирования расходятся с родительскими."""
    mismatched = [t for t in tasks if t.get('funding_mismatch')]
    # Стабильная сортировка: сначала по убыванию оценки, потом по номеру.
    mismatched.sort(key=lambda t: (-(t.get('estimation') or 0), str(t.get('number') or '')))

    total_estimation = sum((t.get('estimation') or 0) for t in mismatched)

    # Прирост часов по источникам родительских задач.
    # Если бы у задачи стояли источники её родителей, каждый из них «получил» бы
    # estimation этой задачи (без деления — одна и та же оценка засчитывается
    # каждому источнику родителей, как и сейчас работает кейс с несколькими
    # источниками у одной задачи).
    hours_by_parent_funding = {}
    tasks_without_parent_funding = 0
    for t in mismatched:
        parent_fundings = {}
        for parent in t.get('parents') or []:
            for f in parent.get('fundings') or []:
                uuid = f.get('uuid')
                if uuid:
                    parent_fundings[uuid] = f
        if not parent_fundings:
            tasks_without_parent_funding += 1
            continue
        est = t.get('estimation') or 0
        for uuid, f in parent_fundings.items():
            entry = hours_by_parent_funding.setdefault(uuid, {
                'code': f.get('code', '') or '',
                'name': f.get('name', '') or '',
                'hours': 0.0,
                'tasks_count': 0,
            })
            entry['hours'] += est
            entry['tasks_count'] += 1

    increases = sorted(
        hours_by_parent_funding.values(),
        key=lambda x: (-x['hours'], x['code']),
    )
    return render_template(
        'mismatch_report.html',
        tasks=mismatched,
        total_estimation=total_estimation,
        increases=increases,
        tasks_without_parent_funding=tasks_without_parent_funding,
        sfera_base_url=SFERA_BASE_URL.rstrip('/'),
    )


def _task_fundings_list(task):
    """Возвращает [{'code', 'name', 'uuid'}, ...] для задачи с фолбэком на legacy-поля."""
    fundings = task.get('fundings') if isinstance(task.get('fundings'), list) else None
    if fundings:
        return fundings
    code = task.get('funding_code') or ''
    name = task.get('funding_name') or ''
    if code or name:
        return [{'code': code, 'name': name, 'uuid': None}]
    return []


def _parent_fundings_union(task):
    """Уникальные источники родителей (по uuid; если uuid нет — по паре code+name)."""
    by_uuid = {}
    by_text = {}
    ordered = []
    for parent in task.get('parents') or []:
        for f in parent.get('fundings') or []:
            uuid = f.get('uuid')
            code = f.get('code') or ''
            name = f.get('name') or ''
            if uuid:
                if uuid in by_uuid:
                    continue
                by_uuid[uuid] = f
                ordered.append(f)
            else:
                key = (code, name)
                if not (code or name) or key in by_text:
                    continue
                by_text[key] = f
                ordered.append(f)
    return ordered




def transfer_catalog():
    catalog = _load_funding_cache_from_db() if CACHE_PROJECTS_ENABLED else {}
    for task in tasks:
        for record in [task, *(task.get('parents') or [])]:
            for funding in _task_fundings_list(record):
                key = funding.get('uuid')
                if key and key not in catalog:
                    catalog[key] = (funding.get('code'), funding.get('name'))
    return catalog


def current_projects(task):
    return task.get('consumer_uuids') or ([task['consumer_uuid']] if task.get('consumer_uuid') else [])


@app.post('/tasks/<number>/apply-parent-funding')
def apply_parent_funding(number):
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify(error='Некорректный запрос'), 400
    with transfer_lock:
        task = next((t for t in tasks if t['number'] == number), None)
        if projects_loading or not task or not task.get('funding_mismatch'):
            return jsonify(error='Данные изменились. Обновите карточку.'), 409
        parent = next((p for p in task.get('parents', [])
                       if p['number'] == data.get('parent')), None)
        target = current_projects(parent) if parent else []
        expected = current_projects(task)
        if not target or target != data.get('target') or expected != data.get('expected'):
            return jsonify(error='Источники изменились. Обновите карточку.'), 409
        catalog = transfer_catalog()
        try:
            token = get_sfera_token()
            if (set(live_task_projects(parent['number'], token)) != set(target)
                    or set(live_task_projects(number, token)) != set(expected)):
                return jsonify(error='Источники изменились в Сфере. Обновите данные.'), 409
            set_task_projects(number, target, token)
        except Exception as exc:
            return jsonify(error=transfer_error(exc)), 502
        update_task_projects(task, target, catalog)
        for child in tasks:
            for linked in child.get('parents') or []:
                if linked['number'] == number:
                    update_task_projects(linked, target, catalog)
                    update_task_projects(child, current_projects(child), catalog)
        return jsonify(warning=save_transfer_cache())


@app.get('/task-transfer')
def transfer_page():
    catalog = transfer_catalog()
    projects = {key: ' '.join(filter(None, value)) or key for key, value in catalog.items()}
    base = SFERA_BASE_URL.rstrip('/')
    rows = [dict(number=t['number'], url=f"{base}/tasks/area/{t.get('area') or DEFAULT_AREA}/task/{t['number']}",
                 seconds=t.get('estimate_seconds') if t.get('estimate_seconds') is not None else (t.get('estimation') or 0) * 3600,
                 name=t.get('name', ''), assignee=t.get('assignee', ''),
                 systems=[t['systems']] if isinstance(t.get('systems'), str) else t.get('systems') or [],
                 projects=current_projects(t)) for t in tasks]
    return render_template('task_transfer.html', rows=rows, projects=projects)


@app.post('/task-transfer/preview')
def transfer_preview():
    from urllib.parse import urlsplit, urlunsplit
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify(error='Некорректный запрос'), 400
    project, selected = data.get('project'), data.get('selected')
    if not isinstance(project, str) or project not in transfer_catalog() or not isinstance(selected, dict) or not selected:
        return jsonify(error='Выберите задачи и проект назначения'), 400
    by_number = {str(task['number']): task for task in tasks}
    specs = []
    for number, expected in selected.items():
        if number not in by_number or current_projects(by_number[number]) != expected:
            return jsonify(error='Выборка изменилась. Обновите страницу.'), 409
        if expected != [project]:
            spec = project_change_request(number, project)
            url = urlsplit(spec['url'])
            spec['url'] = urlunsplit((url.scheme, url.netloc.rsplit('@', 1)[-1], url.path, '', ''))
            specs.append(spec)
    return jsonify(requests=specs)


@app.post('/task-transfer')
def transfer_selected():
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify(error='Некорректный запрос'), 400
    selected = data.get('selected')
    project = data.get('project')
    if request.args.get('progress') != '1':
        result, status = run_transfer(project, selected, lambda *args, **kwargs: None)
        return jsonify(result), status

    events = SimpleQueue()

    def notify(kind, **fields):
        events.put(dict(kind=kind, time=datetime.now().strftime('%H:%M:%S'), **fields))

    def worker():
        try:
            result, _ = run_transfer(project, selected, notify)
            result.pop('results', None)
            notify('end', **result)
        except Exception:
            app.logger.exception('Ошибка обработки переноса')
            notify('end', error='Перенос прерван. Обновите данные из Сферы.')

    def stream():
        while True:
            event = events.get()
            yield json.dumps(event, ensure_ascii=False) + '\n'
            if event['kind'] == 'end':
                break

    notify('waiting')
    Thread(target=worker).start()
    return Response(stream(), mimetype='application/x-ndjson', headers={'Cache-Control': 'no-store'})


def transfer_error(exc):
    if isinstance(exc, Timeout):
        return 'Истекло время ожидания ответа Сферы'
    if isinstance(exc, HTTPError) and exc.response is not None:
        return f'Сфера вернула HTTP {exc.response.status_code}'
    if isinstance(exc, RequestConnectionError):
        return 'Ошибка соединения со Сферой'
    return 'Сфера не подтвердила перенос'


def run_transfer(project, selected, notify):
    with transfer_lock, history_db() as db:
        catalog = transfer_catalog()
        if not isinstance(project, str) or project not in catalog or not isinstance(selected, dict) or not selected:
            return dict(error='Выберите задачи и проект назначения'), 400
        if projects_loading:
            return dict(error='Дождитесь загрузки проектов и обновите страницу'), 409
        by_number = {task['number']: task for task in tasks}
        batch = start_batch(db, project, ' '.join(filter(None, catalog[project])) or project, selected)
        try:
            token = get_sfera_token()
        except Exception:
            with db:
                db.execute("UPDATE entries SET state='failed',note=? WHERE batch=?",
                           ('Не удалось авторизоваться в Сфере', batch))
            return dict(error='Не удалось авторизоваться в Сфере'), 502
        results = {}
        remaining = iter(selected.items())
        pending = {}
        overload = None

        def finish(number, state, error=None):
            record(db, batch, number, state, error or '')
            if state == 'moved':
                update_task_projects(by_number[number], [project], catalog)
            results[number] = error
            notify('result', number=number, error=error, unchanged=state == 'unchanged')

        with ThreadPoolExecutor(max_workers=TRANSFER_WORKERS) as pool:
            while True:
                while len(pending) < TRANSFER_WORKERS and overload is None:
                    item = next(remaining, None)
                    if item is None:
                        break
                    number, expected = item
                    notify('current', number=number)
                    task = by_number.get(number)
                    if task is None or current_projects(task) != expected:
                        finish(number, 'failed', 'Выборка изменилась. Обновите страницу.')
                    elif expected == [project]:
                        finish(number, 'unchanged')
                    else:
                        future = pool.submit(move_checked_task, number, expected, project, token)
                        pending[future] = number
                if not pending:
                    break
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    number = pending.pop(future)
                    try:
                        future.result()
                    except ProjectConflict:
                        finish(number, 'failed', 'Проекты задачи изменились в Сфере')
                    except Exception as exc:
                        error = transfer_error(exc)
                        if isinstance(exc, HTTPError) and exc.response is not None and exc.response.status_code in (429, 503):
                            overload = error
                        finish(number, 'failed', error)
                    else:
                        finish(number, 'moved')
        for number, _ in remaining:
            finish(number, 'failed', f'Перенос не начат: {overload}. Повторите позже.')
        if any(value is None for value in results.values()):
            warning = save_transfer_cache()
            if warning:
                return dict(results=results, warning=warning), 200
        return dict(results=results), 200


def move_checked_task(number, expected, project, token):
    if live_task_projects(number, token, stop_on_overload=True) != expected:
        raise ProjectConflict()
    replace_task_project(number, project, token)


class ProjectConflict(Exception):
    pass


def update_task_projects(task, ids, catalog):
    fundings = [dict(uuid=key, code=catalog.get(key, ('', ''))[0],
                     name=catalog.get(key, ('', ''))[1]) for key in ids]
    parents = {key for parent in task.get('parents', []) for key in current_projects(parent)}
    task.update(projectConsumer=ids, consumer_uuids=ids, consumer_uuid=ids[0] if ids else None,
                fundings=fundings, funding_code=fundings[0]['code'] if ids else '',
                funding_name=fundings[0]['name'] if ids else '',
                funding_mismatch=bool(task.get('parents')) and not set(ids).issubset(parents))


def save_transfer_cache():
    return save_snapshot(tasks, last_fetch_params)


def save_snapshot(records, params):
    temp = _pickle_path.with_suffix('.transfer.tmp')
    try:
        with temp.open('wb') as stream:
            pickle.dump(records, stream)
            pickle.dump(params, stream)
        temp.replace(_pickle_path)
    except OSError:
        return 'Не удалось сохранить локальную копию. Обновите данные из Сферы.'


@app.get('/task-transfer/history')
def transfer_history():
    with history_db() as db:
        batches = db.execute("""SELECT b.*, count(*) AS total,
            sum(e.state IN ('moved','restored')) AS moved, sum(e.state='restored') AS restored
            FROM batches b JOIN entries e ON b.id=e.batch GROUP BY b.id ORDER BY b.id DESC""").fetchall()
    return render_template('transfer_history.html', batches=batches)


@app.route('/task-transfer/history/<int:batch_id>', methods=['GET', 'POST'])
def transfer_detail(batch_id):
    preview = request.method == 'POST'
    with history_db() as db:
        batch = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
        if not batch:
            return 'Перенос не найден', 404
        entries = [dict(row) for row in db.execute('SELECT * FROM entries WHERE batch=? ORDER BY rowid', (batch_id,))]
    catalog = transfer_catalog()
    error = None
    if preview:
        try:
            token = get_sfera_token()
        except Exception:
            error = 'Не удалось авторизоваться в Сфере'
    for entry in entries:
        previous = json.loads(entry['previous'])
        entry['previous_names'] = [ ' '.join(filter(None, catalog.get(key, ()))) or key for key in previous]
        if preview and not error and entry['state'] == 'moved':
            entry['check'] = check_rollback(entry['number'], batch['target'], token)
    return render_template('transfer_history.html', batch=batch, entries=entries, preview=preview, error=error)


def check_rollback(number, target, token):
    try:
        if live_task_projects(number, token) == [target]:
            return ''
        return 'Конфликт: проекты изменились в Сфере'
    except Exception:
        return 'Не удалось проверить проекты в Сфере'


@app.post('/task-transfer/history/<int:batch_id>/rollback')
def rollback_transfer(batch_id):
    numbers = request.get_json()
    if not isinstance(numbers, list) or not numbers or not all(isinstance(n, str) for n in numbers):
        return jsonify(error='Нет задач для отката'), 400
    with transfer_lock, history_db() as db:
        if projects_loading:
            return jsonify(error="Дождитесь загрузки задач"), 409
        batch = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
        if not batch:
            return jsonify(error='Перенос не найден'), 404
        try:
            token = get_sfera_token()
        except Exception:
            return jsonify(error='Не удалось авторизоваться в Сфере'), 502
        catalog = transfer_catalog()
        by_number = {t['number']: t for t in tasks}
        changed = False
        for number in dict.fromkeys(numbers):
            entry = db.execute("SELECT previous FROM entries WHERE batch=? AND number=? AND state='moved'",
                               (batch_id, number)).fetchone()
            if not entry:
                continue
            ids = json.loads(entry['previous'])
            error = check_rollback(number, batch['target'], token)
            if not error:
                try:
                    set_task_projects(number, ids, token)
                except Exception as exc:
                    error = transfer_error(exc)
            record(db, batch_id, number, 'moved' if error else 'restored', error)
            if not error and number in by_number:
                update_task_projects(by_number[number], ids, catalog)
                changed = True
        warning = save_transfer_cache() if changed else None
    return jsonify(warning=warning)


@app.route('/project-report')
def project_report():
    areas = (last_fetch_params or {}).get('area', [])
    report = build_report(tasks, areas, _task_fundings_list)
    if request.args.get('format') == 'xlsx':
        output = BytesIO()
        write_workbook(report, output)
        output.seek(0)
        return send_file(output, as_attachment=True, download_name='project-report.xlsx')
    return render_template('project_report.html', report=report)


@app.route('/export-csv')
def export_csv():
    fields_param = request.args.get('fields', 'number,name,status,assignee,funding_code,estimation,date,systems,label,parents').split(',')
    use_parent_funding = request.args.get('use_parent_funding', 'false').lower() == 'true'

    # Валидация полей — только разрешённые
    allowed_fields = {
        'number', 'name', 'description', 'status', 'assignee',
        'systems', 'date', 'estimation', 'label', 'parents',
        'funding_code', 'funding_name'
    }
    selected_fields = [f for f in fields_param if f.strip() in allowed_fields]

    # Генерация CSV
    output = StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)

    # Заголовки (на русском)
    field_labels = {
        'number': 'Номер',
        'name': 'Название',
        'description': 'Описание',
        'status': 'Статус',
        'assignee': 'Исполнитель',
        'systems': 'Системы',
        'date': 'Дата',
        'estimation': 'Оценка (ч)',
        'label': 'Метки',
        'parents': 'Родительские задачи',
        'funding_code': 'Источник финансирования',
        'funding_name': 'Источник финансирования (полное)'
    }

    headers = [field_labels[f] for f in selected_fields]
    writer.writerow(headers)

    for task in tasks:
        # Определяем «эффективные» источники для строки CSV.
        # Если use_parent_funding=true и у родителей есть известные источники —
        # подменяем funding_code/funding_name на объединение источников родителей.
        # Иначе используем источники самой задачи.
        if use_parent_funding:
            effective = _parent_fundings_union(task) or _task_fundings_list(task)
        else:
            effective = _task_fundings_list(task)

        eff_codes = ', '.join((f.get('code') or '') for f in effective if (f.get('code') or '')) or ''
        eff_names = ', '.join((f.get('name') or '') for f in effective if (f.get('name') or '')) or ''

        row = []
        for field in selected_fields:
            val = task.get(field)

            # Преобразование сложных типов в строку
            if field == 'systems' and isinstance(val, list):
                val = ', '.join(val) or ''
            elif field == 'label' and isinstance(val, list):
                val = ', '.join(val) or ''
            elif field == 'parents':
                if isinstance(val, list):
                    parent_strs = [f"{p['number']} – {p.get('name', '')}" for p in val]
                    val = '; '.join(parent_strs) or ''
                else:
                    val = ''
            elif field == 'estimation':
                val = f'{val:.1f}' if val is not None else ''
            elif field == 'funding_code':
                val = eff_codes
            elif field == 'funding_name':
                val = eff_names

            # Приведение к строке
            row.append(str(val) if val is not None else '')

        writer.writerow(row)

    output.seek(0)
    suffix = '_corrected' if use_parent_funding else ''
    return Response(
        output.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={
            "Content-Disposition": f"attachment; filename=tasks_export{suffix}_{datetime.now().date()}.csv"
        }
    )



if __name__ == '__main__':
    # Console selection can block synchronous Windows access logs before HTTP headers.
    if getattr(sys, 'frozen', False):
        logging.getLogger('werkzeug').setLevel(logging.WARNING)
    app.run(host=APP_HOST, port=APP_PORT, debug=APP_DEBUG)
