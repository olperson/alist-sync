import hashlib
import importlib.util
import logging
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        runtime = Path(temp.name)
        for name in ('alist-sync-web.py', 'alist_sync.py', 'VERSION'):
            shutil.copyfile(ROOT / name, runtime / name)
        spec = importlib.util.spec_from_file_location('web_test_app', runtime / 'alist-sync-web.py')
        cls.web = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: cls.web}), patch.dict(
                os.environ, ALIST_SYNC_ADMIN_PASSWORD=secrets.token_urlsafe()):
            spec.loader.exec_module(cls.web)
        cls.addClassCleanup(cls.web.web_log_handler.close)
        cls.addClassCleanup(logging.getLogger().removeHandler, cls.web.web_log_handler)
        cls.web.app.config.update(TESTING=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        config = self.web.ConfigManager(temp.name)
        self.manager = self.web.TaskManager(config)
        config.save('alist_sync_base_config', {'baseUrl': 'https://example.com'})
        self.move = {'id': 1, 'syncMode': 'file_move', 'regexPatterns': 'videos',
                     'paths': [{'srcPathMove': '/a', 'dstPathMove': '/b'}]}
        self.copy = {'id': 2, 'syncMode': 'file', 'paths': [{'srcPath': '/c', 'dstPath': '/d'}]}
        self.save_tasks(self.move)
        self.client = self.web.app.test_client()
        with self.client.session_transaction() as session:
            session['user_id'] = 'test'
        manager = patch.object(self.web, 'task_manager', self.manager)
        manager.start()
        self.addCleanup(manager.stop)

    def save_tasks(self, *tasks):
        self.manager.config_manager.save('alist_sync_sync_config', {'tasks': list(tasks)})

    def test_manual_run_reports_actual_result(self):
        outcome = self.web.alist_sync.SyncResult
        for result, code in [(outcome.COMPLETE, 200), (outcome.PENDING, 202), (outcome.FAILED, 500)]:
            with self.subTest(result=result), patch.object(self.web.alist_sync, 'run_sync', return_value=result):
                response = self.client.post('/api/run-task', json={'id': 1})
                self.assertEqual(response.status_code, code)
                self.assertEqual(response.json['code'], code)
        self.assertEqual(self.client.post('/api/run-task', json={'id': 99}).status_code, 400)

    def test_adjacent_tasks_use_independent_config_and_report_partial_failure(self):
        self.save_tasks(self.move, self.copy)
        outcome = self.web.alist_sync.SyncResult
        with patch.dict(os.environ, {'MOVE_FILE': 'external', 'DIR_PAIRS1': '/wrong:/target'}), patch.object(
                self.web.alist_sync, 'run_sync', side_effect=[outcome.FAILED, outcome.PENDING]) as run:
            self.assertEqual(self.manager.execute_task(), outcome.FAILED)
            self.assertEqual(os.environ['MOVE_FILE'], 'external')
        first, second = [call.kwargs['environ'] for call in run.call_args_list]
        self.assertEqual((first['DIR_PAIRS'], first['MOVE_FILE'], first['REGEX_PATTERNS']),
                         ('/a:/b', 'true', 'videos'))
        self.assertEqual((second['DIR_PAIRS'], second['MOVE_FILE'], second['REGEX_PATTERNS']),
                         ('/c:/d', 'false', ''))
        self.assertNotIn('DIR_PAIRS1', first)
        self.assertNotIn('DIR_PAIRS1', second)

    def test_data_mode_expands_storage_directories_and_exclusions(self):
        self.save_tasks({'id': 8, 'syncMode': 'data', 'sourceStorage': '/source',
                         'targetStorages': ['/one', '/two', '/source'], 'syncDirs': '/movies, clips ',
                         'excludeDirs': 'movies/tmp, /source/clips/work,/clips/drafts'})
        with patch.object(self.web.alist_sync, 'run_sync', return_value=self.web.alist_sync.SyncResult.COMPLETE) as run:
            self.manager.execute_task(8)
        env = run.call_args.kwargs['environ']
        self.assertEqual(env['DIR_PAIRS'].split(';'), ['/source/movies:/one/movies', '/source/clips:/one/clips',
                                                       '/source/movies:/two/movies', '/source/clips:/two/clips'])
        self.assertEqual(env['EXCLUDE_DIRS'], '/source/movies/tmp,/source/clips/work,/source/clips/drafts')

    def test_sync_errors_are_available_from_logs_without_credentials(self):
        secret = secrets.token_urlsafe()
        self.manager.config_manager.save('alist_sync_base_config', {
            'baseUrl': 'https://example.com', 'password': secret, 'token': secret})
        failure = self.web.alist_sync.APIError('/api/fs/list', 500, 'timeout https://example.com/?sign=' + secret)
        with patch.object(self.web.AlistSync, 'get_setting', side_effect=failure):
            self.assertEqual(self.client.post('/api/run-task', json={}).status_code, 500)
        response = self.client.get('/api/logs')
        self.assertEqual(response.json['code'], 200)
        log = response.json['data'][0]['content']
        self.assertIn('同步失败', log)
        self.assertIn('/api/fs/list', log)
        self.assertNotIn(secret, log)

    def test_scheduled_and_manual_run_of_same_task_do_not_overlap(self):
        entered = threading.Event()
        release = threading.Event()
        scheduler = self.web.SchedulerManager(self.manager.config_manager, self.manager)

        def run(*, environ):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.web.alist_sync.SyncResult.COMPLETE

        with patch.object(self.web.alist_sync, 'run_sync', side_effect=run), ThreadPoolExecutor(1) as pool:
            scheduled = pool.submit(scheduler._run_scheduled_task, 1)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.client.post('/api/run-task', json={}).status_code, 409)
            finally:
                release.set()
            scheduled.result()
            self.assertEqual(self.client.post('/api/run-task', json={'id': 1}).status_code, 200)

    def test_scheduler_propagates_failure(self):
        scheduler = self.web.SchedulerManager(self.manager.config_manager, self.manager)
        with patch.object(self.web.alist_sync, 'run_sync', return_value=self.web.alist_sync.SyncResult.FAILED):
            with self.assertRaises(RuntimeError):
                scheduler._run_scheduled_task(1)

    def test_missing_user_file_requires_explicit_password(self):
        path = self.directory / 'users.json'
        with patch.dict(os.environ, clear=True):
            for value in ('', 'admin'):
                os.environ['ALIST_SYNC_ADMIN_PASSWORD'] = value
                with self.assertRaisesRegex(ValueError, 'ALIST_SYNC_ADMIN_PASSWORD'):
                    self.web.UserManager(path)
                self.assertFalse(path.exists())
            password = secrets.token_urlsafe()
            os.environ['ALIST_SYNC_ADMIN_PASSWORD'] = password
            users = self.web.UserManager(path)
            self.assertTrue(users.verify_user('admin', password))
            del os.environ['ALIST_SYNC_ADMIN_PASSWORD']
            self.assertTrue(self.web.UserManager(path).verify_user('admin', password))

    def test_existing_users_keep_their_password_and_upgrade_on_change(self):
        path = self.directory / 'users.json'
        old = secrets.token_urlsafe()
        path.write_text(json.dumps({'users': [{'username': 'owner', 'password': hashlib.sha256(old.encode()).hexdigest()}]}))
        users = self.web.UserManager(path)
        self.assertTrue(users.verify_user('owner', old))
        self.assertFalse(users.verify_user('admin', 'admin'))
        new = secrets.token_urlsafe()
        self.assertTrue(users.change_user_password('owner', 'owner', old, new)[0])
        self.assertTrue(users.verify_user('owner', new))
        self.assertNotEqual(users.load_config()['users'][0]['password'], hashlib.sha256(new.encode()).hexdigest())

    def test_version_uses_only_stable_tags_from_published_image(self):
        cache = self.directory / 'version.json'
        now = self.web.datetime.datetime.now().isoformat()
        cache.write_text(json.dumps({'source': 'github', 'latest_version': '99.0.0', 'update_time': now}))
        with patch.object(self.web, 'VERSION_CONFIG_FILE', cache), patch.object(self.web.http.client, 'HTTPSConnection') as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 503
            self.assertEqual(self.web.get_latest_version(), 'unknown')
            response.status = 200
            pages = [
                {'results': [{'name': 'latest'}, {'name': '2.0.0-beta.1'}], 'next': None},
                {'results': [{'name': '1.2.0'}], 'next': 'page2'},
                {'results': [{'name': 'v1.10.0'}, {'name': '2.0.0-rc'}], 'next': None},
            ]
            response.read.side_effect = [json.dumps(page).encode() for page in pages]
            self.assertEqual(self.web.get_latest_version(), 'unknown')
            self.assertEqual(self.web.get_latest_version(), '1.10.0')
            self.assertEqual(self.web.get_latest_version(), '1.10.0')
            self.assertEqual(conn.call_count, 3)
            self.assertEqual(conn.call_args.args[0], 'hub.docker.com')
            self.assertEqual(conn.return_value.request.call_args.args[1],
                             '/v2/namespaces/clearlove13z/repositories/alist-sync/tags?page_size=100&page=2')
            cached = json.loads(cache.read_text())
            cached['update_time'] = '2020-01-01T00:00:00'
            cache.write_text(json.dumps(cached))
            response.status = 429
            self.assertEqual(self.web.get_latest_version(), '1.10.0')
