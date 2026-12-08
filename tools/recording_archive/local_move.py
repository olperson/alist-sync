#!/usr/bin/env python3
"""Move closed BililiveRecorder recordings into the local upload directory."""

import argparse
import base64
from contextlib import ExitStack
import ctypes
import errno
import fcntl
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib.parse import urlsplit


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
RENAME_NOREPLACE = 1
renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                      ctypes.c_char_p, ctypes.c_uint]
renameat2.restype = ctypes.c_int
DEFAULT_FILENAME = re.compile(r'录制-([0-9]+)-[0-9]{8}-[0-9]{6}-[0-9]{3}-.*\.flv')


def room_states(api_config):
    """Fetch one room list from the configured recorder; never follow redirects."""
    api = json.loads(api_config.read_text(encoding='utf-8'))
    base = urlsplit(api['url'])
    if base.scheme not in ('http', 'https') or not base.hostname:
        raise ValueError('录播姬 url 必须是 HTTP(S) 地址')
    headers = {'Accept': 'application/json'}
    if 'username' in api or 'password' in api:
        auth = (api['username'] + ':' + api['password']).encode()
        headers['Authorization'] = 'Basic ' + base64.b64encode(auth).decode('ascii')
    connection = http.client.HTTPSConnection if base.scheme == 'https' else http.client.HTTPConnection
    client = connection(base.hostname, base.port, timeout=10)
    try:
        client.request('GET', base.path.rstrip('/') + '/api/room', headers=headers)
        response = client.getresponse()
        if response.status != 200:
            raise ValueError(f'录播姬返回 HTTP {response.status}')
        rooms = json.load(response)
    finally:
        client.close()
    if not isinstance(rooms, list):
        raise ValueError('录播姬返回的房间列表无效')
    states = {}
    for room in rooms:
        if not isinstance(room, dict) or type(room.get('roomId')) is not int:
            raise ValueError('录播姬返回的房间编号无效')
        if type(room.get('recording')) is not bool:
            raise ValueError('录播姬返回的 recording 状态无效')
        room_id = str(room['roomId'])
        states[room_id] = states.get(room_id, False) or room['recording']
    return states


def rename_without_replace(src_fd, dst_fd, name):
    encoded = os.fsencode(name)
    if renameat2(src_fd, encoded, dst_fd, encoded, RENAME_NOREPLACE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), name)


def snapshot(directory_fd, relative, device, expression, candidates, result, logger):
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            path = relative / entry.name
            try:
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    raise OSError(errno.EXDEV, 'Nested filesystem is not allowed')
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, DIR_FLAGS, dir_fd=directory_fd)
                    try:
                        snapshot(child, path, device, expression, candidates, result, logger)
                    finally:
                        os.close(child)
                elif (stat.S_ISREG(info.st_mode) and entry.name.endswith('.flv')
                      and (expression.match(entry.name) or DEFAULT_FILENAME.fullmatch(entry.name))):
                    candidates.append((path, info))
                else:
                    result['skipped'] += 1
            except OSError as exc:
                result['errors'] += 1
                logger.error('未扫描 %s：%s', path, exc)


def open_parent(stack, root_fd, parts, device, create=False):
    parent = root_fd
    for part in parts:
        try:
            child = os.open(part, DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(part, 0o2770, dir_fd=parent)
            except FileExistsError:
                pass  # Another process just created the directory; open and verify below.
            child = os.open(part, DIR_FLAGS, dir_fd=parent)
        stack.callback(os.close, child)
        if os.fstat(child).st_dev != device:
            raise OSError(errno.EXDEV, 'Nested filesystem is not allowed')
        parent = child
    return parent


def archive_file(path, original, source, destination, dry_run, result, logger):
    with ExitStack() as stack:
        src_fd = open_parent(stack, source, path.parent.parts, original.st_dev)
        current = os.stat(path.name, dir_fd=src_fd, follow_symlinks=False)
        if (not os.path.samestat(original, current) or current.st_size != original.st_size
                or current.st_mtime_ns != original.st_mtime_ns):
            result['changed'] += 1
            logger.info('扫描后文件已变化，下次再查：%s', path)
            return
        if not current.st_size:
            result['empty'] += 1
            logger.warning('已结束的空文件，保留在录制目录供复核：%s', path)
            return
        if dry_run:
            try:
                dst_fd = open_parent(stack, destination, path.parent.parts, original.st_dev)
                os.stat(path.name, dir_fd=dst_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError(errno.EEXIST, '目标已存在', str(path))
            result['planned'] += 1
            logger.info('预览移动：%s', path)
        else:
            dst_fd = open_parent(stack, destination, path.parent.parts, original.st_dev, create=True)
            rename_without_replace(src_fd, dst_fd, path.name)
            result['moved'] += 1
            logger.info('直接移动：%s', path)
        result['bytes'] += current.st_size


def move_tree(source, destination, pattern, dry_run, logger, get_rooms):
    source, destination = Path(source), Path(destination)
    common = Path(os.path.commonpath([source.resolve(), destination.resolve()]))
    if common in (source.resolve(), destination.resolve()):
        raise ValueError('Source and destination must be separate directory trees')
    expression = re.compile(pattern)
    result = dict(moved=0, planned=0, bytes=0, skipped=0, conflicts=0, errors=0,
                  recording=0, unknown=0, empty=0, changed=0)
    with ExitStack() as stack:
        src_fd = os.open(source, DIR_FLAGS)
        stack.callback(os.close, src_fd)
        dst_fd = os.open(destination, DIR_FLAGS)
        stack.callback(os.close, dst_fd)
        device = os.fstat(src_fd).st_dev
        if device != os.fstat(dst_fd).st_dev:
            raise OSError(errno.EXDEV, 'Source and destination must be on the same filesystem')
        candidates = []
        snapshot(src_fd, Path(), device, expression, candidates, result, logger)
        # Recorder creates a new file for every session. Only consider files that
        # existed before the room status check, even if a room starts again.
        try:
            states = get_rooms()
        except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:
            result['errors'] += 1
            logger.error('无法读取录播状态，整批保留：%s', exc)
            return result
        for path, info in candidates:
            room_id = path.parts[0].partition('-')[0] if len(path.parts) > 1 else ''
            fallback = DEFAULT_FILENAME.fullmatch(path.name)
            if room_id not in states or (fallback and fallback[1] != room_id):
                result['unknown'] += 1
                logger.warning('无法确认文件所属房间，保留：%s', path)
                continue
            if states[room_id]:
                result['recording'] += 1
                logger.info('房间仍在录制，下次再查：%s', path)
                continue
            try:
                archive_file(path, info, src_fd, dst_fd, dry_run, result, logger)
            except FileExistsError:
                result['conflicts'] += 1
                logger.warning('目标已存在，保留两边：%s', path)
            except OSError as exc:
                result['errors'] += 1
                logger.error('未移动 %s：%s', path, exc)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path(__file__).with_name('config.json'))
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--recorder-config', type=Path, help='录播姬 API 私有配置文件')
    args = parser.parse_args()
    recorder_config = args.recorder_config or args.config.with_name('recorder-api.json')
    if os.geteuid() == 0:
        parser.error('Run as the dedicated non-root UID, not root')
    os.umask(0o007)
    os.environ['TZ'] = 'Asia/Shanghai'
    time.tzset()
    config = json.loads(args.config.read_text())
    state = Path(config['state_dir'])
    logger = logging.getLogger('luboji-local-move')
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(state / 'archive.log', maxBytes=2 * 1024 * 1024,
                                  backupCount=4, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    with (state / 'archive.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info('已有归档任务运行，本次跳过')
            return 0
        try:
            result = move_tree(config['source'], config['destination'], config['pattern'],
                               args.dry_run, logger, lambda: room_states(recorder_config))
            result.update(time=time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                          dry_run=args.dry_run, uid=os.geteuid(), gid=os.getegid())
            text = json.dumps(result, ensure_ascii=False)
            logger.info('任务完成：%s', text)
            output = state / ('last-preview.json' if args.dry_run else 'last-run.json')
            temporary = output.with_suffix('.partial')
            temporary.write_text(text + '\n')
            temporary.replace(output)
            print(text)
            needs_review = any(result[key] for key in ('errors', 'conflicts', 'unknown', 'empty'))
            return 1 if needs_review else 0
        except Exception:
            logger.exception('归档失败；不会回退到复制')
            raise


if __name__ == '__main__':
    sys.exit(main())
