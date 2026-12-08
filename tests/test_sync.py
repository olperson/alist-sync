import http.client
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import alist_sync as sync


SOURCE = "/local/incoming"
DEST = "/cloud/archive"
NAME = "sample (final).flv"
MODIFIED = "2026-01-02T03:04:05.123456789Z"


def entry(name=NAME, size=100, modified=MODIFIED):
    return {"name": name, "size": size, "modified": modified, "is_dir": False}


def finished(name=NAME):
    return {"name": f"copy [/local](/incoming/{name}) to [/cloud](/archive)", "id": "test-id",
            "state": 2, "error": "", "total_bytes": 100,
            "start_time": "2026-01-03T02:30:00Z", "end_time": "2026-01-03T03:00:00Z"}


class FakeOpenList:
    def __init__(self):
        self.files = {SOURCE: {NAME: entry()}, DEST: {}}
        self.done = []
        self.undone = []
        self.events = []
        self.writes = []
        self.copy_error = None
        self.copy_response = {"tasks": [{"id": "test-id"}]}

    def fs(self, op, **args):
        self.events.append((op, args))
        if op == "list":
            if args["path"] not in self.files:
                raise sync.APIError("/api/fs/list", 500, "failed to get obj: object not found")
            rows = list(self.files[args["path"]].values())
            size, start = args["per_page"], (args["page"] - 1) * args["per_page"]
            return {"data": {"total": len(rows), "content": rows[start:start + size]}}
        self.writes.append((op, args))
        if op == "copy":
            if self.copy_error:
                raise self.copy_error
            return {"data": self.copy_response}
        if op == "remove":
            for name in args["names"]:
                del self.files[args["dir"]][name]
        elif op == "mkdir":
            self.files[args["path"]] = {}
        return {"data": None}

    def tasks(self, method, op, **kwargs):
        if method == "POST":
            self.writes.append(("retry", op))
            return {"data": None}
        return {"data": {"copy/undone": self.undone, "copy/done": self.done}[op]}


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "copy.sqlite3"
        self.api = FakeOpenList()

    def client(self, move=True, action="none"):
        client = sync.AlistSync("http://example.test", token="placeholder", move_file_action=move,
                                sync_delete_action=action, state_db=self.db)
        client._directory_operation = self.api.fs
        client._task_operation = self.api.tasks
        self.addCleanup(client.close)
        return client

    def run_pair(self, client):
        client.sync_directories(SOURCE, DEST)
        return client.result

    def test_submit_wait_finish_with_refreshed_metadata_and_no_source_folder_removal(self):
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.PENDING)
        self.api.undone = [finished()]
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.PENDING)
        self.api.undone = []
        self.api.done = [finished()]
        self.api.files[DEST][NAME] = entry()
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.COMPLETE)
        self.assertEqual([x[0] for x in self.api.writes], ["copy", "remove"])
        self.assertIn(SOURCE, self.api.files)
        self.assertEqual(self.api.writes[-1][1], {"dir": SOURCE, "names": [NAME]})
        for _, args in self.api.events[-3:-1]:
            self.assertTrue(args["refresh"])

    def test_no_blind_replay_after_unknown_write_across_restart(self):
        self.api.copy_error = sync.SyncError("unknown copy result")
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.api.copy_error = None
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.assertEqual([e[0] for e in self.api.writes], ["copy"])
        self.assertIn(NAME, self.api.files[SOURCE])
        reopened = self.client()
        self.run_pair(reopened)
        self.assertTrue(reopened.journal.forget(SOURCE + "/" + NAME, DEST))
        self.assertEqual(self.run_pair(reopened), sync.SyncResult.PENDING)

    def test_one_targeted_retry_for_verified_failure_without_new_copy(self):
        failed = dict(finished(), state=7, error="upload failed")
        self.api.done = [failed, dict(finished("different.flv"), state=7, error="upload failed")]
        c = self.client()
        self.assertEqual(self.run_pair(c), sync.SyncResult.PENDING)
        self.assertEqual(self.run_pair(c), sync.SyncResult.PENDING)
        self.assertEqual(self.api.writes, [("retry", "copy/retry?tid=test-id")])
        self.assertIn(NAME, self.api.files[SOURCE])
        self.api.done = [finished()]
        self.api.files[DEST][NAME] = entry()
        self.assertEqual(self.run_pair(c), sync.SyncResult.COMPLETE)

    def test_explicit_rejection_releases_intent(self):
        self.api.copy_error = sync.APIError("/api/fs/copy", 403, "permission denied")
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.api.copy_error = None
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.PENDING)

    def test_rfc3339nano_on_python310(self):
        for n in range(1, 10):
            fraction = "123456789"[:n]
            zulu = sync.time_key("2026-01-03T02:30:00." + fraction + "Z")
            offset = sync.time_key("2026-01-03T10:30:00." + fraction + "+08:00")
            self.assertIsNotNone(zulu)
            self.assertEqual(zulu, offset)
        self.assertLess(sync.time_key("2026-01-03T02:30:00.123456781Z"),
                        sync.time_key("2026-01-03T02:30:00.123456782Z"))

    def test_preexisting_equal_file_needs_matching_completed_task(self):
        self.api.files[DEST][NAME] = entry()
        for case in ([], [finished(NAME + ".other")], [dict(finished(), total_bytes=99)],
                     [dict(finished(), state=5)], [dict(finished(), error="transfer failed")],
                     [dict(finished(), start_time="2025-01-01T00:00:00Z")],
                     [dict(finished(), end_time=None)]):
            with self.subTest(case=case):
                self.api.done = case
                self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
                self.assertEqual(self.api.writes, [])
        self.api.done = [finished()]
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.COMPLETE)

    def test_recorded_id_must_match(self):
        self.run_pair(self.client())
        self.api.files[DEST][NAME] = entry()
        self.api.done = [dict(finished(), id="another-id")]
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.assertIn(NAME, self.api.files[SOURCE])

    def test_newer_smaller_destination_keeps_both_files(self):
        self.api.done = [finished()]
        self.api.files[DEST][NAME] = entry(size=50, modified="2026-12-01T00:00:00Z")
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.assertEqual(self.api.writes, [])

    def test_source_change_after_snapshot_keeps_source(self):
        self.api.files[DEST][NAME] = entry()
        self.api.done = [finished()]
        c = self.client()
        calls = 0

        def listing(op, **args):
            nonlocal calls
            if op == "list" and args["path"] == SOURCE:
                calls += 1
                if calls == 2:
                    self.api.files[SOURCE][NAME] = entry(modified="2026-04-04T00:00:00Z")
            return self.api.fs(op, **args)

        c._directory_operation = listing
        self.assertEqual(self.run_pair(c), sync.SyncResult.FAILED)
        self.assertEqual(self.api.writes, [])

    def test_unavailable_queue_or_directory_performs_no_writes(self):
        c = self.client()
        for data in (None, {}, [{"name": "unrecognized active transfer"}]):
            with self.subTest(data=data):
                c._task_operation = lambda *a: {"data": data}
                self.assertEqual(self.run_pair(c), sync.SyncResult.FAILED)
                self.assertEqual(self.api.writes, [])
        for action in ("none", "delete", "move"):
            c = self.client(move=(action == "none"), action=action)
            c.get_directory_contents = Mock(side_effect=sync.SyncError("list timed out"))
            self.assertEqual(self.run_pair(c), sync.SyncResult.FAILED)
            self.assertEqual(self.api.writes, [])

    def test_complete_pagination_before_mirror_deletions(self):
        self.api.files[SOURCE] = {"a": entry("a"), "b": entry("b")}
        self.api.files[DEST] = {"a": entry("a"), "b": entry("b"), "extra": entry("extra")}
        with patch.object(sync, "PAGE_SIZE", 1):
            self.assertEqual(self.run_pair(self.client(move=False, action="delete")), sync.SyncResult.COMPLETE)
        self.assertEqual(self.api.writes, [("remove", {"dir": DEST, "names": ["extra"]})])
        self.assertFalse(any(op == "get" for op, _ in self.api.events))

    def test_invalid_page_stops_without_deletion(self):
        c = self.client(move=False, action="delete")
        c._directory_operation = Mock(return_value={"data": {"total": 2, "content": [entry()]}})
        self.assertEqual(self.run_pair(c), sync.SyncResult.FAILED)
        self.assertEqual({call.args[0] for call in c._directory_operation.call_args_list}, {"list"})

    def test_v3_task_id_and_source_version_are_required(self):
        old = {k: v for k, v in finished().items() if k not in ("start_time", "end_time", "total_bytes")}
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.PENDING)
        self.api.done = [old]
        self.api.files[DEST][NAME] = entry()
        self.api.files[SOURCE][NAME] = entry(modified="2025-01-01T00:00:00Z")
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.api.files[SOURCE][NAME] = entry()
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.COMPLETE)

    def test_immediate_copy_receipts_on_v3_and_v4(self):
        for response in ({"message": "Copy operations completed immediately"}, {"tasks": None}, {"tasks": []}):
            with self.subTest(response=response):
                self.api.files[SOURCE][NAME] = entry()
                self.api.files[DEST].clear()
                self.api.copy_response = response
                self.assertEqual(self.run_pair(self.client()), sync.SyncResult.PENDING)
                self.api.files[DEST][NAME] = entry()
                self.assertEqual(self.run_pair(self.client()), sync.SyncResult.COMPLETE)

    def test_unrecognized_copy_receipt_cannot_delete_source(self):
        self.api.copy_response = {"message": "enqueued, pending confirmation"}
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.PENDING)
        self.api.files[DEST][NAME] = entry()
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.FAILED)
        self.assertIn(NAME, self.api.files[SOURCE])

    def test_batch_refresh_per_directory_keeps_changed_item(self):
        names = ["a.flv", "b.flv", "changed.flv"]
        self.api.files[SOURCE] = {n: entry(n) for n in names}
        self.api.files[DEST] = self.api.files[SOURCE].copy()
        self.api.done = [finished(n) for n in names]
        c = self.client()
        calls = {SOURCE: 0, DEST: 0}

        def listing(op, **args):
            if op == "list":
                calls[args["path"]] += 1
                if args["path"] == SOURCE and calls[SOURCE] == 2:
                    self.api.files[SOURCE]["changed.flv"] = entry("changed.flv", size=101)
            return self.api.fs(op, **args)

        c._directory_operation = listing
        self.assertEqual(self.run_pair(c), sync.SyncResult.FAILED)
        self.assertEqual(self.api.writes, [("remove", {"dir": SOURCE, "names": names[:2]})])
        self.assertEqual(calls, {SOURCE: 2, DEST: 2})
        self.assertEqual(list(self.api.files[SOURCE]), ["changed.flv"])

    def test_partial_batch_removal_is_reported_as_failure_and_reconciled(self):
        names = ["a.flv", "b.flv"]
        self.api.files[SOURCE] = {n: entry(n) for n in names}
        self.api.files[DEST] = self.api.files[SOURCE].copy()
        self.api.done = [finished(n) for n in names]
        c = self.client()
        c.journal = sync.CopyJournal(self.db, c.base_url)
        for n in names:
            c.journal.claim(SOURCE + "/" + n, DEST, entry(n))

        def partial(op, **args):
            if op == "remove":
                del self.api.files[SOURCE][names[0]]
                raise sync.APIError("/api/fs/remove", 500, "storage error")
            return self.api.fs(op, **args)

        c._directory_operation = partial
        self.assertEqual(self.run_pair(c), sync.SyncResult.FAILED)
        self.assertIsNone(c.journal.get(SOURCE + "/" + names[0], DEST))
        self.assertIsNotNone(c.journal.get(SOURCE + "/" + names[1], DEST))
        self.assertEqual(self.run_pair(self.client()), sync.SyncResult.COMPLETE)

    def test_tasks_match_exact_paths_with_nested_mounts(self):
        self.assertEqual(sync.task_paths("copy [/a/mount](/x/a (1).flv) to [/target/mount](/y)"),
                         ("/a/mount/x/a (1).flv", "/target/mount/y"))
        self.assertEqual(sync.task_paths("copy [/](/sample) to [/drive](/)"), ("/sample", "/drive"))

    def test_protocol_retries_reads_but_does_not_repeat_a_write(self):
        c = self.client()
        def connection(body, status=200):
            conn = Mock()
            res = conn.getresponse.return_value
            res.status = status
            res.read.return_value = body
            return conn
        for first in (connection(b"bad"), connection(b"temporarily unavailable", 503),
                      connection(json.dumps({"code": 500, "message": "TLS handshake timeout"}).encode())):
            with self.subTest(first=first), patch.object(sync.time, "sleep"):
                c._create_connection = Mock(side_effect=[first, connection(b'{"code":200,"data":null}')])
                self.assertEqual(c._make_request("POST", "/api/fs/list")["code"], 200)
                self.assertEqual(c._create_connection.call_count, 2)
                self.assertEqual(c._make_request("GET", "/api/admin/task/copy/done")["code"], 200)
                self.assertEqual(c._create_connection.call_count, 2)
                c._disconnect()
        bad = Mock()
        bad.getresponse.side_effect = http.client.RemoteDisconnected()
        c._create_connection = Mock(return_value=bad)
        with self.assertRaises(sync.SyncError):
            c._make_request("POST", "/api/fs/copy")
        self.assertEqual(bad.request.call_count, 1)
        c._create_connection = Mock(return_value=connection(b'{"code":403,"message":"denied"}'))
        with self.assertRaises(sync.APIError):
            c._make_request("POST", "/api/fs/remove")
        self.assertEqual(c._create_connection.call_count, 1)

    def test_cli_and_main_report_failure(self):
        with patch.object(sync, "setup_logger"):
            self.assertFalse(sync.main(environ={}))
            self.assertEqual(sync.run_sync(environ={}), sync.SyncResult.FAILED)
        with patch.dict("os.environ", {}, clear=True), patch.object(sync, "setup_logger"), patch.object(sys, "argv", ["sync"]):
            self.assertEqual(sync.cli(), 1)
        self.assertEqual(Path(sync.__file__).read_bytes(),
                         Path(sync.__file__).with_name("alist-sync-ql.py").read_bytes())


if __name__ == "__main__":
    unittest.main()
