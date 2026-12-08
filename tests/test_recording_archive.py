import base64
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from tools.recording_archive import local_move


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'source'
        self.destination = self.root / 'destination'
        self.source.mkdir()
        self.destination.mkdir()
        self.log = logging.getLogger('test-recording-archive')

    def make_file(self, room='7-房间', name='一个_分段.flv', content=b'recorded'):
        path = self.source / room / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def archive(self, get_rooms=lambda: {'7': False}, dry_run=False):
        return local_move.move_tree(self.source, self.destination, '.*_.*.flv',
                                    dry_run, self.log, get_rooms)

    def test_move_closed_fallback_and_nested_recordings_without_copying(self):
        regular = self.make_file(name='第二层/一个_分段.flv')
        fallback = self.make_file(name='录制-7-20260101-120001-999-标题.flv')
        unrelated = self.make_file(name='slide_deck.flv.bak')
        link = regular.parent / 'another_file.flv'
        link.symlink_to(regular)
        inodes = {p.relative_to(self.source): p.stat().st_ino for p in (regular, fallback)}
        self.assertEqual(self.archive()['moved'], 2)
        for relative, inode in inodes.items():
            self.assertFalse((self.source / relative).exists())
            self.assertEqual((self.destination / relative).stat().st_ino, inode)
        self.assertTrue(link.is_symlink())
        self.assertTrue(unrelated.is_file())

    def test_active_unknown_and_empty_files_stay_in_source(self):
        active = self.make_file('8-active')
        unknown = self.make_file('9-unknown')
        misplaced = self.make_file(name='录制-99-20260101-120001-999-标题.flv')
        empty = self.make_file(content=b'')
        with self.assertLogs(self.log, 'WARNING') as logs:
            report = self.archive(lambda: {'7': False, '8': True})
        self.assertEqual((report['unknown'], report['recording'], report['empty']), (2, 1, 1))
        self.assertTrue(all(p.exists() for p in (active, unknown, misplaced, empty)))
        self.assertTrue(any(str(empty.relative_to(self.source)) in line for line in logs.output))
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_freeze_candidates_before_single_status_read(self):
        stable = self.make_file()
        stale = self.make_file(name='old_changed.flv', content=b'old')
        replaced = self.make_file(name='old_replaced.flv')
        calls = []

        def get_rooms():
            calls.append(True)
            self.make_file(name='brand_new.flv')
            stale.write_bytes(b'changed during status read')
            replacement = self.make_file(name='replacement_file.flv')
            replacement.replace(replaced)
            return {'7': False}

        result = self.archive(get_rooms)
        self.assertEqual(len(calls), 1)
        self.assertEqual((result['moved'], result['changed']), (1, 2))
        self.assertFalse(stable.exists())
        self.assertTrue(stale.exists() and replaced.exists())
        self.assertTrue((stable.parent / 'brand_new.flv').exists())

    def test_preview_conflict_retry_and_symlinked_destination(self):
        source_file = self.make_file()
        self.assertEqual(self.archive(dry_run=True)['planned'], 1)
        self.assertEqual(list(self.destination.iterdir()), [])
        target = self.destination / source_file.relative_to(self.source)
        target.parent.mkdir()
        target.write_bytes(b'other contents')
        with self.assertLogs(self.log, 'WARNING'):
            self.assertEqual(self.archive(dry_run=True)['conflicts'], 1)
            self.assertEqual(self.archive()['conflicts'], 1)
        self.assertTrue(source_file.is_file())
        self.assertEqual(target.read_bytes(), b'other contents')
        external = self.root / 'outside'
        external.mkdir()
        target.unlink()
        target.parent.rmdir()
        target.parent.symlink_to(external, target_is_directory=True)
        with self.assertLogs(self.log, 'ERROR'):
            self.assertEqual(self.archive()['errors'], 1)
        self.assertEqual(list(external.iterdir()), [])
        target.parent.unlink()
        self.assertEqual(self.archive()['moved'], 1)
        self.assertEqual(self.archive()['moved'], 0)

    def test_unavailable_recorder_preserves_whole_batch(self):
        files = [self.make_file(), self.make_file('8-other')]
        def offline():
            raise ConnectionRefusedError('offline')
        with self.assertLogs(self.log, 'ERROR'):
            result = self.archive(offline)
        self.assertEqual((result['errors'], result['moved']), (1, 0))
        self.assertTrue(all(p.is_file() for p in files))
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_room_endpoint_and_basic_auth(self):
        requests = []
        expected_auth = 'Basic ' + base64.b64encode(b'user:fixture').decode()
        rooms = [{'roomId': 7, 'recording': False}, {'roomId': 8, 'recording': True}]
        body = json.dumps(rooms).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                requests.append((handler.path, handler.headers.get('Authorization')))
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, format, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                config = self.root / 'recorder-api.json'
                config.write_text(json.dumps({'url': f'http://127.0.0.1:{server.server_port}',
                                              'username': 'user', 'password': 'fixture'}))
                self.assertEqual(local_move.room_states(config), {'7': False, '8': True})
                self.assertEqual(requests, [('/api/room', expected_auth)])
                body = b'[{"roomId":7,"recording":"false"}]'
                with self.assertRaises(ValueError):
                    local_move.room_states(config)
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipIf(os.geteuid() == 0, 'production CLI requires a non-root identity')
    def test_cli_retains_files_and_reports_auth_failure_and_overlapping_run(self):
        recording = self.make_file()
        state = self.root / 'state'
        state.mkdir()
        config = self.root / 'config.json'
        config.write_text(json.dumps({'source': str(self.source), 'destination': str(self.destination),
                                      'pattern': '.*_.*.flv', 'state_dir': str(state)}))
        command = [sys.executable, local_move.__file__, '--config', str(config)]

        with (state / 'archive.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            subprocess.run(command, check=True, capture_output=True)
            self.assertFalse((state / 'last-run.json').exists())

        # No recorder configuration means no file can be declared closed.
        run = subprocess.run(command, capture_output=True)
        self.assertEqual(run.returncode, 1)
        report = json.loads((state / 'last-run.json').read_text())
        self.assertEqual((report['errors'], report['moved']), (1, 0))
        self.assertTrue(recording.exists())

    def test_cross_device_fails_without_copying(self):
        if not Path('/dev/shm').is_dir():
            self.skipTest('no temporary memory filesystem')
        with tempfile.TemporaryDirectory(dir='/dev/shm') as dest:
            self.destination = Path(dest)
            if self.source.stat().st_dev == self.destination.stat().st_dev:
                self.skipTest('fixture directories share a device')
            recording = self.make_file()
            with self.assertRaises(OSError) as exc:
                self.archive()
            self.assertEqual(exc.exception.errno, errno.EXDEV)
            self.assertTrue(recording.exists())


if __name__ == '__main__':
    unittest.main()
