import argparse
import http.client
import json
import logging
import os
import posixpath
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from enum import Enum
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from urllib.parse import urlencode, urlsplit


DATA_DIR = Path(__file__).resolve().parent / "data"
PAGE_SIZE = 200
logger = logging.getLogger(__name__)


def setup_logger():
    root = logging.getLogger()
    if not root.handlers:
        log_dir = DATA_DIR / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = TimedRotatingFileHandler(log_dir / "alist_sync.log", when="midnight",
                                           backupCount=7, encoding="utf-8")
        logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler()],
                            format="%(asctime)s - %(levelname)s - %(message)s")
    return root


class SyncResult(Enum):
    COMPLETE = "complete"
    PENDING = "pending"
    FAILED = "failed"


def combined(first, second):
    if SyncResult.FAILED in (first, second):
        return SyncResult.FAILED
    if SyncResult.PENDING in (first, second):
        return SyncResult.PENDING
    return SyncResult.COMPLETE


class SyncError(Exception):
    """同步无法安全继续。"""


class APIError(SyncError):
    def __init__(self, path, status, message=""):
        self.status = status
        # 服务端错误信息可能包含带签名的 URL，只把错误类型写入日志。
        self.not_found = status == 404 or message.lower().strip().split(": ")[-1] == "object not found"
        reason = " (object not found)" if self.not_found else ""
        if "timeout" in message.lower():
            reason = " (upstream timeout)"
        super().__init__(f"{path} 返回 {status}{reason}")


def time_key(value):
    """保留 Go RFC3339Nano 的纳秒精度；Python 3.10 解析秒小数须对齐到六位。"""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    if not match:
        return None
    stamp, fraction, zone = match.groups()
    nanos = (fraction or "").ljust(9, "0")
    try:
        dt = datetime.fromisoformat(stamp + "." + nanos[:6] + zone.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc), int(nanos[6:])
    except ValueError:
        return None


def parse_time_and_adjust_utc(value):
    key = time_key(value)
    return key[0] if key else None


def absolute_path(value):
    if not value.startswith("/") or ".." in value.split("/") or "\x00" in value:
        raise SyncError("同步路径必须是绝对路径，且不能包含上级目录")
    return "/" + posixpath.normpath(value).lstrip("/")


class CopyJournal:
    """复制前先占用源/目标这对路径。即使连接断开或重启，也能防止重复提交。"""

    def __init__(self, path, server):
        self.server = server
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS copies(
                server TEXT, source TEXT, destination TEXT, size INTEGER, modified TEXT,
                task_id TEXT, immediate INTEGER DEFAULT 0,
                PRIMARY KEY(server, source, destination))""")

    def get(self, source, destination):
        return self.db.execute("SELECT size, modified, task_id, immediate FROM copies WHERE server=? AND source=? AND destination=?",
                               (self.server, source, destination)).fetchone()

    def claim(self, source, destination, item):
        with self.db:
            cur = self.db.execute("""INSERT OR IGNORE INTO copies(server, source, destination, size, modified)
                                     VALUES (?, ?, ?, ?, ?)""",
                                  (self.server, source, destination, item["size"], item.get("modified")))
            return cur.rowcount == 1

    def record_receipt(self, source, destination, task_id=None, immediate=False):
        with self.db:
            self.db.execute("UPDATE copies SET task_id=?, immediate=? WHERE server=? AND source=? AND destination=?",
                            (task_id, immediate, self.server, source, destination))

    def forget(self, source, destination):
        with self.db:
            cur = self.db.execute("DELETE FROM copies WHERE server=? AND source=? AND destination=?",
                                  (self.server, source, destination))
            return cur.rowcount


def task_paths(name):
    """OpenList 示例：copy [/local](/room/a.flv) to [/cloud](/room)。"""
    m = re.fullmatch(r"copy \[([^\]]*)\]\((.*?)\) to \[([^\]]*)\]\((.*)\)", name)
    if not m or name.count(") to [") != 1:
        return None
    src_mount, src, dst_mount, dst = m.groups()
    return (absolute_path(src_mount.rstrip("/") + "/" + src.lstrip("/")),
            absolute_path(dst_mount.rstrip("/") + "/" + dst.lstrip("/")))


class AlistSync:
    def __init__(self, base_url, username=None, password=None, token=None, sync_delete_action="none",
                 exclude_list=None, move_file_action=False, regex_patterns_list=None, regex_pattern=None,
                 task_list=None, state_db=None):
        parsed = urlsplit(base_url if "://" in base_url else "http://" + base_url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
            raise SyncError("BASE_URL 不是有效的 HTTP(S) 服务地址")
        self.base_url = parsed.geturl().rstrip("/")
        self.url = parsed
        self.username, self.password, self.token = username, password, token
        self.move_file_action = move_file_action
        self.sync_delete_action = "none" if move_file_action else sync_delete_action.lower()
        if self.sync_delete_action not in ("none", "move", "delete"):
            raise SyncError("SYNC_DELETE_ACTION 必须为 none、move 或 delete")
        self.exclude_list = {absolute_path(p.strip()) for p in (exclude_list or []) if p.strip()}
        self.regex_patterns_list = regex_patterns_list or []
        self.regex_pattern = regex_pattern
        self.task_list = task_list or []
        self.state_db = state_db or DATA_DIR / "copy-state.sqlite3"
        self.journal = None
        self.connection = None
        self.result = SyncResult.COMPLETE
        self.retried_ids = set()

    def _create_connection(self):
        cls = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        return cls(self.url.hostname, self.url.port, timeout=20)

    def close(self):
        self._disconnect()
        if self.journal:
            self.journal.db.close()
            self.journal = None

    def _make_request(self, method, path, headers=None, payload=None):
        readable = method == "GET" or path in ("/api/fs/list", "/api/fs/get")
        attempts = 2 if readable else 1
        for attempt in range(attempts):
            try:
                if self.connection is None:
                    self.connection = self._create_connection()
                self.connection.request(method, self.url.path.rstrip("/") + path, body=payload, headers=headers or {})
                response = self.connection.getresponse()
                body = response.read()
                if not 200 <= response.status < 300:
                    raise APIError(path, response.status)
                result = json.loads(body)
                if not isinstance(result, dict) or type(result.get("code")) is not int:
                    raise SyncError(f"{path} 的响应缺少有效业务状态")
                if result["code"] != 200:
                    raise APIError(path, result["code"], str(result.get("message", "")))
                return result
            except APIError as exc:
                self._disconnect()
                if exc.status not in (408, 429, 500, 502, 503, 504) or exc.not_found or attempt + 1 == attempts:
                    raise
            except (OSError, http.client.HTTPException, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._disconnect()
                if attempt + 1 == attempts:
                    raise SyncError(f"{path} 请求结果未知（{type(exc).__name__}）") from exc
            time.sleep(0.25)

    def _disconnect(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _headers(self):
        return {"Content-Type": "application/json", "User-Agent": "alist-sync", "Authorization": self.token or ""}

    def login(self):
        if self.token:
            if self.get_setting():
                return True
        if not self.username or not self.password:
            return False
        response = self._make_request("POST", "/api/auth/login", self._headers(),
                                      json.dumps({"username": self.username, "password": self.password}))
        data = response.get("data")
        if not isinstance(data, dict) or not data.get("token"):
            raise SyncError("登录响应缺少令牌")
        self.token = data["token"]
        return True

    def get_setting(self):
        try:
            self._make_request("GET", "/api/admin/setting/list", self._headers())
        except APIError as exc:
            if exc.status in (401, 403):
                return False
            raise
        return True

    def _directory_operation(self, operation, **kwargs):
        return self._make_request("POST", "/api/fs/" + operation, self._headers(), json.dumps(kwargs))

    def _task_operation(self, method, operation, **kwargs):
        return self._make_request(method, "/api/admin/task/" + operation, self._headers(),
                                  json.dumps(kwargs) if kwargs else None)

    def _copy_tasks(self, group):
        data = self._task_operation("GET", "copy/" + group).get("data")
        if not isinstance(data, list):
            raise SyncError("OpenList 复制队列格式无法识别")
        return data

    def get_copy_task_undone(self):
        self.task_list = self._copy_tasks("undone")
        return self.task_list

    def get_copy_task_done(self):
        return self._copy_tasks("done")

    def _load_tasks(self):
        self.active = set()
        self.finished = {}
        # 先读取进行中的队列，任务若恰好完成，下次扫描再确认。
        for task in self.get_copy_task_undone():
            if not isinstance(task, dict) or not isinstance(task.get("name"), str):
                raise SyncError("无法识别进行中的复制任务，已暂停本轮")
            paths = task_paths(task["name"])
            if paths is None:
                raise SyncError("进行中任务的源和目标不明确，已暂停本轮")
            self.active.add(paths)
        for task in self.get_copy_task_done():
            if not isinstance(task, dict) or not isinstance(task.get("name"), str):
                raise SyncError("无法识别复制任务历史，已暂停本轮")
            paths = task_paths(task["name"])
            if paths:
                self.finished.setdefault(paths, []).append(task)

    def get_directory_contents(self, directory_path, refresh=True):
        page, total = 1, None
        items = {}
        while True:
            result = self._directory_operation("list", path=directory_path, page=page, per_page=PAGE_SIZE,
                                               refresh=refresh and page == 1)
            data = result.get("data")
            if not isinstance(data, dict) or type(data.get("total")) is not int or data["total"] < 0:
                raise SyncError(f"目录列表不完整：{directory_path}")
            if total is None:
                total = data["total"]
            if data["total"] != total:
                raise SyncError(f"翻页时目录已变化：{directory_path}")
            rows = data.get("content")
            if rows is None and total == 0 and "content" in data:
                rows = []
            if not isinstance(rows, list):
                raise SyncError(f"目录列表缺少文件：{directory_path}")
            for item in rows:
                name = item.get("name") if isinstance(item, dict) else None
                if (not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\x00" in name
                        or name in items or type(item.get("is_dir")) is not bool):
                    raise SyncError(f"目录含有无效或重复项目：{directory_path}")
                if not item["is_dir"] and (type(item.get("size")) is not int or item["size"] < 0):
                    raise SyncError(f"文件大小无效：{directory_path}/{name}")
                items[name] = item
            if len(items) == total:
                return list(items.values())
            if not rows or len(items) > total:
                raise SyncError(f"目录分页计数不符：{directory_path}")
            page += 1

    def _listing(self, directory):
        return {entry["name"]: entry for entry in self.get_directory_contents(directory)}

    def get_file_info(self, path):
        if path == "/":
            return {"name": "/", "is_dir": True}
        parent, name = posixpath.split(absolute_path(path))
        try:
            return self._listing(parent).get(name)
        except APIError as exc:
            if not exc.not_found or parent == "/" or self.is_path_exists(parent):
                raise
            return None

    def is_path_exists(self, path):
        return self.get_file_info(path) is not None

    def create_directory(self, directory):
        self._directory_operation("mkdir", path=directory)
        return True

    def get_storage_list(self):
        response = self._make_request("GET", "/api/admin/storage/list?page=1&per_page=0", self._headers())
        data = response.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise SyncError("存储列表格式无效")
        return [r["mount_path"] for r in data["content"]]

    def _get_trash_dir(self, dst):
        mounts = [p for p in self.get_storage_list() if dst == p or dst.startswith(p.rstrip("/") + "/")]
        if not mounts:
            raise SyncError("目标目录没有对应的回收站挂载点")
        mount = max(mounts, key=len)
        return posixpath.join(mount, "trash", dst[len(mount):].lstrip("/")).rstrip("/")

    def check_regex(self, name):
        return any(r.match(name) for r in self.regex_patterns_list) or bool(self.regex_pattern and self.regex_pattern.match(name))

    def sync_directories(self, src_dir, dst_dir):
        try:
            src, dst = absolute_path(src_dir), absolute_path(dst_dir)
            if posixpath.commonpath([src, dst]) in (src, dst):
                raise SyncError("源和目标目录不能重叠")
            if self.journal is None:
                self.journal = CopyJournal(self.state_db, self.base_url)
            self._load_tasks()
            self.result = self._recursive_copy(src, dst)
        except (SyncError, sqlite3.Error, OSError) as exc:
            logger.error("同步失败：%s", exc)
            self.result = SyncResult.FAILED
        return self.result != SyncResult.FAILED

    def _recursive_copy(self, src, dst):
        if src in self.exclude_list:
            return SyncResult.COMPLETE
        source = self._listing(src)
        try:
            destination = self._listing(dst)
        except APIError as exc:
            if not exc.not_found or self.is_path_exists(dst):
                raise
            self.create_directory(dst)
            destination = self._listing(dst)

        result = SyncResult.COMPLETE
        to_remove = []
        for name, item in source.items():
            src_path = posixpath.join(src, name)
            if src_path in self.exclude_list:
                continue
            existing = destination.get(name)
            if existing and existing["is_dir"] != item["is_dir"]:
                logger.error("同名文件和目录冲突，保留两端：%s", src_path)
                outcome = SyncResult.FAILED
            elif item["is_dir"]:
                child = posixpath.join(dst, name)
                if existing is None:
                    self.create_directory(child)
                outcome = self._recursive_copy(src_path, child)
            elif (self.regex_pattern or self.regex_patterns_list) and not self.check_regex(name):
                continue
            else:
                outcome = self._sync_file(src, dst, item, existing)
                if self.move_file_action and outcome == SyncResult.COMPLETE:
                    to_remove.append(item)
            result = combined(result, outcome)

        if to_remove:
            result = combined(result, self._remove_verified_files(src, dst, to_remove))
        if self.sync_delete_action != "none" and result == SyncResult.COMPLETE:
            self._handle_sync_delete(src, dst, source, destination)
        return result

    def _handle_sync_delete(self, src, dst, source, destination):
        extras = destination.keys() - source.keys()
        if not extras:
            return
        current = self._listing(src)
        trash = None
        for name in sorted(extras - current.keys()):
            if posixpath.join(src, name) in self.exclude_list:
                continue
            if self.sync_delete_action == "move":
                if trash is None:
                    trash = self._get_trash_dir(dst)
                    if not self.is_path_exists(trash):
                        self.create_directory(trash)
                if posixpath.join(dst, name) == trash or trash.startswith(posixpath.join(dst, name) + "/"):
                    continue
                self._directory_operation("move", src_dir=dst, dst_dir=trash, names=[name])
            else:
                self._directory_operation("remove", dir=dst, names=[name])

    def _matching_tasks(self, key, item, claim):
        modified = time_key(item.get("modified"))
        if modified is None:
            return []
        matching = []
        for task in self.finished.get(key, []):
            if not task.get("id") or (claim and claim["task_id"] and task["id"] != claim["task_id"]):
                continue
            start = time_key(task.get("start_time"))
            if start and modified <= start:
                matching.append(task)
            elif "start_time" not in task and claim and claim["task_id"] == task["id"]:
                # AList v3 的完成列表不提供时间或字节数，只接受本地保存的原任务 ID。
                if claim["size"] == item["size"] and time_key(claim["modified"]) == modified:
                    matching.append(task)
        return matching

    def _completed(self, tasks, size):
        for task in tasks:
            if task.get("state") != 2 or task.get("error") != "":
                continue
            if not any(k in task for k in ("start_time", "end_time", "total_bytes")):
                return True  # v3 的源文件和任务 ID 已在 _matching_tasks 中核对。
            end = time_key(task.get("end_time"))
            start = time_key(task.get("start_time"))
            if task.get("total_bytes") == size and start and end and start <= end:
                return True
        return False

    def _retry_failed(self, key, task, claim, item):
        # OpenList/tache 的终态失败为 7，处理中和用户取消的任务不重试。
        task_id = task["id"]
        if not claim:
            if not self.journal.claim(*key, item):
                return SyncResult.PENDING
        self.journal.record_receipt(*key, task_id=task_id)
        if task_id not in self.retried_ids:
            self.retried_ids.add(task_id)
            self._task_operation("POST", "copy/retry?" + urlencode({"tid": task_id}))
            logger.info("已请求重试原失败任务：%s -> %s", *key)
        return SyncResult.PENDING

    def _sync_file(self, src, dst, item, existing):
        name = item["name"]
        source = posixpath.join(src, name)
        key = (source, dst)
        if key in self.active:
            logger.info("复制仍在队列中：%s", source)
            return SyncResult.PENDING
        claim = self.journal.get(*key)
        if claim and (claim["size"] != item["size"] or claim["modified"] != item.get("modified")):
            logger.error("源文件自复制请求后发生变化，保留两端，核对后可用 --forget-copy 释放记录：%s", source)
            return SyncResult.FAILED
        matching = self._matching_tasks(key, item, claim)
        if existing is None:
            if matching:
                if (len(matching) == 1 and matching[0].get("state") == 7
                        and matching[0].get("total_bytes", 0) in (0, item["size"])):
                    return self._retry_failed(key, matching[0], claim, item)
                logger.error("复制历史与目标缺失不一致，已保留源文件：%s", source)
                return SyncResult.FAILED
            if claim or not self.journal.claim(*key, item):
                logger.error("复制结果未能核实，保留源文件，核对远端和队列后可用 --forget-copy 解除记录：%s -> %s", *key)
                return SyncResult.FAILED
            try:
                response = self._directory_operation("copy", src_dir=src, dst_dir=dst, names=[name])
            except APIError as exc:
                # 单文件请求在入队前被明确拒绝，下轮修复权限或参数后可重试。
                if exc.status in (400, 401, 403, 404, 405, 422):
                    self.journal.forget(*key)
                raise
            data = response.get("data")
            if isinstance(data, dict):
                tasks = data.get("tasks")
                if isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict) and tasks[0].get("id"):
                    self.journal.record_receipt(*key, task_id=tasks[0]["id"])
                elif (data.get("message") == "Copy operations completed immediately"
                      or (set(data) == {"tasks"} and tasks in (None, []))):
                    # OpenList v4 明确报告同步完成；AList v3 的同存储直拷返回空 tasks。
                    self.journal.record_receipt(*key, immediate=True)
            logger.info("复制请求已接受，等待核实：%s -> %s", *key)
            return SyncResult.PENDING
        if existing["size"] != item["size"]:
            logger.error("大小冲突，保留两端：%s（源 %d，目标 %d）", source, item["size"], existing["size"])
            return SyncResult.FAILED
        if not self.move_file_action:
            self.journal.forget(*key)
            return SyncResult.COMPLETE
        immediate = (claim and claim["immediate"] and claim["size"] == item["size"] and time_key(item.get("modified"))
                     and time_key(claim["modified"]) == time_key(item["modified"]))
        if not immediate and not self._completed(matching, item["size"]):
            logger.error("无对应的成功复制记录，保留同名源文件：%s", source)
            return SyncResult.FAILED
        return SyncResult.COMPLETE

    def _remove_verified_files(self, src, dst, candidates):
        # 每个目录只复核一轮；归档阶段须保证送入这个目录的文件已经关闭且不再改写。
        destination = self._listing(dst)
        source = self._listing(src)
        names = []
        result = SyncResult.COMPLETE
        for original in candidates:
            name = original["name"]
            local, remote = source.get(name), destination.get(name)
            if (not local or not remote or local["is_dir"] or remote["is_dir"]
                    or local["size"] != original["size"] or remote["size"] != original["size"]
                    or local.get("modified") != original.get("modified")):
                logger.error("删源前复核发现文件变化，保留源文件：%s/%s", src, name)
                result = SyncResult.FAILED
            else:
                names.append(name)
        if names:
            try:
                self._directory_operation("remove", dir=src, names=names)
            except SyncError:
                # 接口可能删完前几项才失败。只释放已确认不在源目录的记录，整轮仍报失败。
                remaining = self._listing(src)
                for name in names:
                    if name not in remaining:
                        self.journal.forget(posixpath.join(src, name), dst)
                raise
            for name in names:
                self.journal.forget(posixpath.join(src, name), dst)
                logger.info("目标文件与完成记录已核实，已删源：%s/%s", src, name)
        return result


def get_dir_pairs_from_env(environ=None):
    env = os.environ if environ is None else environ
    pairs = []
    for key in ["DIR_PAIRS"] + [f"DIR_PAIRS{i}" for i in range(1, 51)]:
        pairs.extend(p.strip() for p in env.get(key, "").split(";") if p.strip())
    return pairs


def run_sync(dir_pairs=None, sync_del_action=None, exclude_dirs=None, move_file=False, regex_patterns=None, environ=None):
    env = os.environ if environ is None else environ
    setup_logger()
    client = None
    try:
        pairs = get_dir_pairs_from_env(env) if dir_pairs is None else [p.strip() for p in dir_pairs.split(";") if p.strip()]
        if not env.get("BASE_URL") or not pairs:
            raise SyncError("请配置 BASE_URL 和同步目录对")
        exclude = env.get("EXCLUDE_DIRS", "") if exclude_dirs is None else exclude_dirs
        regex = env.get("REGEX_PATTERNS") if regex_patterns is None else regex_patterns
        client = AlistSync(env["BASE_URL"], env.get("USERNAME"), env.get("PASSWORD"), env.get("TOKEN"),
                           sync_del_action or env.get("SYNC_DELETE_ACTION", "none"), exclude.split(","),
                           move_file or env.get("MOVE_FILE", "").lower() == "true",
                           regex_pattern=re.compile(regex) if regex else None, state_db=env.get("SYNC_STATE_DB"))
        if not client.login():
            raise SyncError("OpenList 身份验证失败")
        outcome = SyncResult.COMPLETE
        for pair in pairs:
            if ":" not in pair:
                raise SyncError("目录对缺少分隔符")
            src, dst = pair.split(":", 1)
            client.sync_directories(src.strip(), dst.strip())
            outcome = combined(outcome, client.result)
        logger.info("本轮同步结果：%s", outcome.value)
        return outcome
    except (SyncError, sqlite3.Error, OSError, ValueError, re.error) as exc:
        logger.error("同步失败：%s", exc)
        return SyncResult.FAILED
    finally:
        if client:
            client.close()


def main(dir_pairs=None, sync_del_action=None, exclude_dirs=None, move_file=False, regex_patterns=None, environ=None):
    return run_sync(dir_pairs, sync_del_action, exclude_dirs, move_file, regex_patterns, environ) != SyncResult.FAILED


def cli():
    parser = argparse.ArgumentParser(description="OpenList 目录同步")
    parser.add_argument("--forget-copy", nargs=2, metavar=("SOURCE_FILE", "DESTINATION_DIR"),
                        help="人工核实后释放一条本地复制意图，允许下轮重新提交")
    args = parser.parse_args()
    if not args.forget_copy:
        return 0 if main() else 1
    try:
        source, destination = (absolute_path(p) for p in args.forget_copy)
        client = AlistSync(os.environ["BASE_URL"])
        journal = CopyJournal(os.environ.get("SYNC_STATE_DB") or DATA_DIR / "copy-state.sqlite3", client.base_url)
        try:
            print("已释放记录" if journal.forget(source, destination) else "没有匹配记录")
        finally:
            journal.db.close()
    except (KeyError, SyncError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"释放记录失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli())
