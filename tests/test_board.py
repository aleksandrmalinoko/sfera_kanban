"""Regression tests for the board. No network, application config or working snapshots."""
import os
import pickle
import shutil
import tempfile
from threading import Thread
import unittest
from contextlib import ExitStack, chdir
from pathlib import Path
from threading import Event
from unittest.mock import patch
from xml.etree import ElementTree


class BoardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global service, api
        root = Path(__file__).resolve().parents[1]
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        config = directory / 'app.ini'
        shutil.copy(root / 'config/app.ini.example', config)
        stack.enter_context(patch.dict(os.environ, SFERA_KANBAN_CONFIG=str(config)))
        stack.enter_context(chdir(directory))
        import utils.app_config as settings
        stack.enter_context(patch.object(settings, 'RESOURCE_DIR', directory))
        stack.enter_context(patch('requests.sessions.Session.request', side_effect=AssertionError('Network')))
        import utils.sfera_api as api
        import app as service
        cls.client = service.app.test_client()
        cls.params = dict(mode='dates', area=settings.DEFAULT_AREA,
                          start_date='2026-12-01', end_date='2026-12-31')

    def setUp(self):
        service.tasks = [dict(number='old', name='Прошлая выборка', status='Создано')]
        service.last_fetch_params = None
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(api, 'get_sfera_token', return_value='test'))
        self.stack.enter_context(patch.object(api, 'get_pagination', return_value=(2, 2)))
        self.stack.enter_context(patch.object(api, '_load_funding_cache_from_db', return_value={}))

    def test_partial_loading(self):
        first, release = Event(), Event()
        key = '00000000-0000-0000-0000-000000000001'

        def fetch(token, page, query, callback):
            if page:
                first.set()
                self.assertTrue(release.wait(5))
            return [dict(number=str(page), name='Задача', assignee=None, status=None,
                         projectConsumer=[key], private='not a board field')]

        self.stack.enter_context(patch.object(api, 'get_all_tasks', fetch))
        self.stack.enter_context(patch.object(api, '_get_funding_info_cached',
                                             return_value={key: ('P1', 'Общие сервисы')}))
        with patch.object(service, 'Thread', wraps=service.Thread) as threads:
            started = []
            def capture(**kwargs):
                started.append(Thread(**kwargs))
                return started[-1]
            threads.side_effect = capture
            job = self.client.post('/start-fetch', data=self.params).json['job_id']
            try:
                self.assertTrue(first.wait(5))
                url = '/fetch-status/' + job
                data = self.client.get(url+'?after=0').json
                self.assertEqual(data['status'], 'running')
                self.assertEqual(data['rows'][0]['number'], '0')
                self.assertNotIn('private', data['rows'][0])
                self.assertEqual(self.client.get(url+'?after=1').json['rows'], [])
                self.assertEqual(self.client.get('/api/v1/board').json['rows'][0]['number'], 'old')
                self.assertEqual(self.client.post('/start-fetch', data=self.params).status_code, 409)
                self.assertEqual(self.client.post('/task-transfer/history/1/rollback', json=['0']).status_code, 409)
            finally:
                release.set()
                started[0].join(5)
        self.assertEqual(self.client.get(url).json['status'], 'done')
        self.assertFalse(service.projects_loading)
        with service._pickle_path.open('rb') as stream:
            tasks, params = pickle.load(stream), pickle.load(stream)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]['funding_code'], 'P1')
        self.assertEqual(params['area'], [self.params['area']])
        self.assertEqual(params['start_date'], self.params['start_date'])

    def test_failure_after_first_page_preserves_snapshot(self):
        service.save_transfer_cache()
        before = service._pickle_path.read_bytes()
        with patch.object(api, 'get_all_tasks', side_effect=[[{'number':'1'}], TimeoutError()]), \
                self.assertLogs(service.app.logger, level='ERROR'):
            job = service.start_job(dict(self.params, area=[self.params['area']]))
            service.run_fetch_job(job)
        self.assertEqual(self.client.get('/fetch-status/'+job).json['status'], 'error')
        self.assertEqual(service.tasks[0]['number'], 'old')
        self.assertEqual(service._pickle_path.read_bytes(), before)
        self.assertFalse(service.projects_loading)
        self.assertIsNone(service.active_job)

    def test_entry_and_validation(self):
        self.assertEqual(self.client.get('/').location, '/kanban')
        for change in (dict(area=''), dict(start_date='bad'), dict(start_date='2027-01-01')):
            response = self.client.post('/start-fetch', data=self.params | change)
            self.assertEqual(response.status_code, 400)
        for url in ('/kanban','/task-transfer','/task-transfer/history','/project-report','/mismatch-report'):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        for asset in ('berry.svg','icons.svg'):
            ElementTree.parse(Path(service.app.static_folder) / asset)
