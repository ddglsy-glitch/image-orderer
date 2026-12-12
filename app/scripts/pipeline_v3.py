"""Previewed, journaled organize/package batches over registered local sessions."""
from __future__ import annotations

import copy
import csv_export
import json
import os
import re
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from functools import cached_property
from path_identity import local_input_path
from pathlib import Path
from stat import S_ISREG

import archive_stage
import catalog_data
import image_zip
import scope_v32
from draft_moves import require_latest_rename
from image_validation import require_image
from image_zip import InputError, color_key, load_json, require, sha256, write_json
from launch_support import registered_process_exited, windows_process_state
from output_mapping import check_temporary_json_asins, hold_output_directory, validate_previous_mapping
from picture_move import locate_transaction_pictures, move_picture_verified
from rename_files import durable_json, require_movable_picture, valid_name
from session_v3 import (Sessions, check_file, draft_root_id, hold_draft_root, identity, new_archive_root, now, path_key, require_color_confirmation,
                        read_draft_record, recorded_archive_root, require_external_archive, require_output_outside_sources, slot)
import task_journal


INTERRUPTED_ORGANIZE_ERROR = '上次执行意外中断；请按本批记录恢复，或在整理成功后只重试输出'


def read_organize_plan(job, task):
    plan = load_json(job / 'plan-v3.json')
    require(isinstance(plan, dict) and plan.get('job_id') == task['task_id'] == job.name
            and plan.get('session_id') == task['session_id'] and plan.get('root') == task['root'],
            '冻结的整理计划与本批不一致')
    return plan


def read_organize_record(job, task):
    plan = read_organize_plan(job, task)
    record = load_json(job / 'organize-record.json')
    require(isinstance(record, dict) and record.get('format') == 'glassbox-organize-record'
            and record.get('format_version') == 3
            and all(record.get(key) == plan[key] for key in ('session_id', 'root', 'allowed_roots'))
            and recorded_archive_root(record, job, plan) == plan['archive_root'],
            '整理记录与本批计划不一致')
    keys = ('id', 'old', 'new', 'file_id', 'size', 'sha256')
    require([[entry[key] for key in keys] for entry in record['entries']] ==
            [[entry[key] for key in keys] for entry in plan['entries']], '整理记录中的图片与本批计划不一致')
    return record


def require_legacy_full_scope(state):
    require(scope_v32.normalize(state.get('scope'))['mode'] == 'all',
            '此旧版不支持局部颜色处理。请用当前图序CLI或桌面预览所选颜色。')


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return code.value == 259
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def legacy_worker_active(journal, task):
    """A process created after the old journal write cannot own that attempt."""
    pid = task.get('worker_pid')
    if type(pid) is not int or pid <= 0:
        return False
    if os.name != 'nt':
        return registered_process_exited({'pid': pid}) is not True
    if pid > 0xffffffff:
        return False
    exited, creation = windows_process_state(pid)
    if exited is True:
        return False
    if creation is None:
        return True
    import ctypes

    # A remote server's file timestamps need not share the local process clock.
    drive_type = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(journal.anchor))
    if drive_type not in {2, 3, 6}:  # Local removable, fixed or RAM volumes.
        return True
    try:
        with journal.open(encoding='utf-8-sig') as stream:
            observed = os.fstat(stream.fileno())
            if json.load(stream) != task:
                return True
        latest = journal.stat()
    except (OSError, ValueError):
        return True
    if (observed.st_dev, observed.st_ino, observed.st_mtime_ns) != (latest.st_dev, latest.st_ino, latest.st_mtime_ns):
        return True
    # FILETIME counts 100 ns intervals since 1601. Allow for Windows
    # filesystems whose write timestamps have two-second granularity.
    created_ns = (creation - 116444736000000000) * 100
    return (observed.st_mtime_ns <= 0 or created_ns > time.time_ns()
            or created_ns <= observed.st_mtime_ns + 2_000_000_000)


def batch_is_running(task):
    return task['status'] in {'queued', 'running'} or (
        task['status'] == 'organized' and task.get('action') == 'package')


def batch_blocks_edits(task):
    return batch_is_running(task) or undo_blocks_edits(task) or (
        task['status'] != 'undone' and task.get('recovery_status') == 'needs-recovery')


def undo_blocks_edits(task):
    return (bool(task.get('undo_worker_lock') or task.get('undo_worker_pid') or task.get('undo_recovery_pending'))
            or task.get('naming_undo_status') in {'moving', 'needs-recovery'})


def undo_work_running(task):
    # Raw snapshots continue to block edits until the lock and recovery evidence
    # can be checked by the pipeline; legacy receipts only have a PID.
    return bool(task.get('undo_worker_lock')) or process_alive(task.get('undo_worker_pid')) or (
        task.get('naming_undo_status') == 'moving' and process_alive(task.get('naming_undo_worker_pid')))


def undo_claim(task, state, operation, *, committed=False):
    return dict(task, undo_worker_lock=operation, undo_started_revision=state['revision'],
                undo_started_committed=committed)


def clear_undo_claim(task):
    for key in ('undo_worker_lock', 'undo_started_revision', 'undo_started_committed',
                'undo_worker_pid', 'naming_undo_worker_pid', 'undo_recovery_pending'):
        task.pop(key, None)


def same_registered_file(path, entry):
    try:
        stat = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return (S_ISREG(stat.st_mode) and [stat.st_dev, stat.st_ino] == entry['file_id']
            and stat.st_size == entry['size'])


def matches(path, entry):
    path = Path(path)
    return same_registered_file(path, entry) and sha256(path) == entry['sha256']


def locate(entry, directories=None):
    if directories is None:
        directories = {}
    hits, inspected = set(), set()
    for name in dict.fromkeys(v for v in (entry['old'], entry.get('temporary'), entry['new']) if v):
        candidate = Path(name)
        if not same_registered_file(candidate, entry):
            continue
        parent = candidate.parent
        if parent not in directories:
            spellings = {}
            for path in parent.iterdir():
                spellings.setdefault(path.name.casefold(), []).append(path)
            directories[parent] = spellings
        actuals = directories[parent].get(candidate.name.casefold(), ())
        require(actuals, f"目录内容已变化，请重新核对：{candidate}")
        for actual in actuals:
            # Distinguish exact names even on a case-insensitive Windows volume.
            spelling = str(actual.absolute())
            if spelling not in inspected:
                inspected.add(spelling)
                if matches(actual, entry):
                    hits.add(spelling)
    require(len(hits) == 1, f"找不到唯一且未改动的图片：{entry['old']}")
    return Path(hits.pop())


def in_scope(path, allowed):
    require(any(Path(path).resolve().is_relative_to(Path(root).resolve()) for root in allowed), f"文件超出本任务范围：{path}")


def exact_sibling_rename(source, destination, allowed):
    """Confine a rename of an individually registered file to its named sibling."""
    return (source in allowed and not any(source.parent.is_relative_to(root) for root in allowed)
            and source.parent == destination.parent and source.suffix == destination.suffix
            and source.resolve() == source and destination.resolve() == destination)


def transition(record, record_path, destination, *, fault_after=None):
    entries, allowed = record["entries"], record["allowed_roots"]
    explicit_paths = set(map(Path, allowed))

    def check_scope(entry, current, desired):
        if 'archive_location' in record:
            archive, location = Path(record['archive_root']), Path(record['archive_location'])
            for path in (current, desired):
                if path.is_relative_to(archive):
                    require(path.resolve() == location / path.relative_to(archive),
                            '备用目录位置已变化，请检查路径并重新预览')
        if str(current) != str(desired):
            require_movable_picture(current)
        # A shared archive permits an exact file. Once staged, only the
        # journaled temporary sibling of that exact original can stand in for it.
        staged_shared = (entry.get('temporary') == str(current)
                         and re.fullmatch(r'\.__glassbox_v3_[0-9a-f]{32}_\d+\.tmp', current.name)
                         and current.resolve() == current
                         and any(current.parent == Path(entry[key]).parent and Path(entry[key]) in explicit_paths
                                 for key in ('old', 'new')))
        if not staged_shared:
            in_scope(current, allowed)
        in_scope(desired, allowed)

    def move_to_destination(entry, current):
        desired = Path(entry[destination])
        if str(current) == str(desired):
            return
        check_scope(entry, current, desired)
        if desired not in explicit_paths:
            in_scope(desired.parent, allowed)
        desired.parent.mkdir(parents=True, exist_ok=True)
        require(not (desired.exists() or desired.is_symlink()), f"目标文件已存在：{desired}")
        move_picture_verified(current, desired, entry)

    def preflight(locations):
        moving = {path_key(current) for _, current in locations}
        approved_suffix = (destination == 'new' and record.get('format') == 'glassbox-suffix-record'
                           and record['status'] == 'prepared')
        for entry, current in locations:
            desired = Path(entry[destination])
            if approved_suffix:
                require(str(local_input_path(current)) == entry['old'],
                        '源图片或目录的名称大小写已变化，请重新预览：' + str(current))
            if destination == 'old' and record['status'] == 'applied':
                require(str(current) == entry['new'], f'图片已有后续改名，请先撤销较新批次：{current}')
            check_scope(entry, current, desired)
            require(not (desired.exists() or desired.is_symlink()) or path_key(desired) in moving,
                    f"目标名称已被其他文件占用：{desired}")

    recovering = destination == 'old' and record['status'] in {'moving', 'needs-recovery'}
    if record['status'] in {'moving', 'needs-recovery', 'undoing'}:
        from root_journal import register_rename_recovery
        register_rename_recovery(record_path, record)
    directories = {}
    locations = locate_transaction_pictures(entries, lambda entry: locate(entry, directories), preflight,
                                             restore=move_to_destination if recovering else None)
    staging = []
    for index, (entry, current) in enumerate(locations):
        # An interrupted transition may already have staged this file. Reuse
        # that location so the durable record always points to the live file.
        if str(current) in {entry[destination], entry.get('temporary')}:
            continue
        temporary = current.with_name(f".__glassbox_v3_{uuid.uuid4().hex}_{index}.tmp")
        entry["temporary"] = str(temporary)
        staging.append((entry, current, temporary))
    if staging:
        # Every future location is durable before the first move. Recovery
        # finds each original by identity at its old, staged or final name.
        durable_json(record_path, {**record, "status": "moving"})
        record["status"] = "moving"
    for count, (entry, current, temporary) in enumerate(staging, 1):
        require(not (temporary.exists() or temporary.is_symlink()), "临时文件名已存在")
        move_picture_verified(current, temporary, entry)
        if fault_after == count:
            raise OSError("Injected organize failure")
    # The staging moves changed the directory names. Final moves use a fresh snapshot.
    directories.clear()
    for entry in entries:
        current = locate(entry, directories)
        if str(current) != entry[destination]:
            move_to_destination(entry, current)
    for entry in entries:
        require(matches(entry[destination], entry), f"操作后图片校验失败：{entry[destination]}")


class Pipeline:
    retry_mapping_guard = validate_previous_mapping
    layout_color_key = staticmethod(color_key)

    def __init__(self, sessions):
        self.sessions: Sessions = sessions
        self.workspace = sessions.workspace
        self.tasks = self.workspace / "tasks"
        self.tasks.mkdir(parents=True, exist_ok=True)
        self.previews = self.workspace / "previews-v3"
        self.previews.mkdir(parents=True, exist_ok=True)
        self.guard = threading.RLock()
        self.running_roots = set()
        self.reviewed_pack_jobs = set()
        self.organize_startup = task_journal.WorkerStartup()

    @cached_property
    def product_provenance(self):
        if hasattr(self.sessions, 'check_product'):
            return self.sessions
        from session_v33 import Sessions as ProvenanceSessions

        return ProvenanceSessions(self.workspace)

    def task_path(self, job_id):
        require(isinstance(job_id, str) and re.fullmatch(r"v3-[0-9a-f]{24}", job_id), "无效批次标识")
        return self.tasks / job_id

    def task(self, job_id):
        path = self.task_path(job_id) / "task.json"
        recovered = self.organize_startup.reconcile(path, durable_json)
        if recovered is not None:
            return recovered
        require(path.is_file(), "找不到该执行批次")
        task = task_journal.read_task(path)
        if task.get('operation') == 'export-only':
            # Slot output has its own journal and publication recovery in PipelineV33.
            return task
        if task.get('undo_worker_lock') == 'organize':
            return self._reconcile_organize_undo(path, task)
        if (task['status'] == 'organize-failed' and task.get('stage') == 'organizing'
                and task.get('recovery_status') == 'prepared'):
            return self._recover_ordinary_batch(path, task)
        failed_output = task['status'] == 'package-failed' and task.get('stage') == 'packaging'
        if not (batch_is_running(task) or failed_output) or task.get('stage') == 'reviewed-packaging':
            return task
        if task.get('ordinary_worker_claim'):
            with task_journal.transaction(path):
                current = task_journal.read_task(path)
                if current != task or task_journal.worker_active(path, 'ordinary'):
                    return current
            return self._recover_ordinary_batch(path, current)
        if failed_output or not legacy_worker_active(path, task):
            return self._recover_ordinary_batch(path, task)
        return task

    def _recover_ordinary_batch(self, path, observed):
        task = dict(observed)
        record_path = path.parent / "organize-record.json"
        record = read_organize_record(path.parent, task) if record_path.exists() else {"status": "prepared"}
        running = batch_is_running(task)
        empty_commit = (task.get('stage') == 'organizing' and record.get('entries') == []
                        and record['status'] in ({'prepared', 'moving'} if running else {'prepared', 'applied'}))
        organized = (record['status'] == 'applied' and record.get('session_id') == task['session_id']
                     and record.get('root') == task['root'])
        if organized and task.get('stage') == 'packaging':
            completed = self._read_ordinary_completion(path.parent, task)
            if completed:
                task.update(completed, recovery_status='applied')
                task.pop('error', None)
                changed, recovered = task_journal.compare_and_write(path, observed, task, durable_json)
                return self._finish_ordinary_recovery(path, recovered) if changed else recovered
        if not (running or empty_commit):
            return observed
        state = read_draft_record(self.sessions.file(task['session_id']))
        if empty_commit:
            recovered = self._reconcile_empty_organize(path, observed, record, state)
            if recovered is not None:
                return recovered
        if not running:
            return observed
        if (organized and task['task_id'] in state['history'] and state.get('session_id') == task['session_id']
                and state.get('root') == task['root']):
            if 'revision_after' not in task:
                task['revision_after'] = load_json(path.with_name('plan-v3.json'))['revision'] + 1
            task.update(status="package-failed" if task["action"] == "package" else "organized",
                        recovery_status='applied', stage="packaging" if task["action"] == "package" else "organized")
        else:
            task.update(status="organize-failed", recovery_status="needs-recovery" if record["status"] in {"moving", "needs-recovery", "applied"} else record["status"])
        task["error"] = INTERRUPTED_ORGANIZE_ERROR
        return task_journal.compare_and_write(path, observed, task, durable_json)[1]

    def _reconcile_empty_organize(self, journal, task, record, state):
        job = journal.parent
        job_id, sid, root = task['task_id'], task['session_id'], task['root']
        plan = load_json(job / 'plan-v3.json')
        if (plan.get('entries') != [] or plan.get('job_id') != job_id
                or record.get('session_id') != sid or plan.get('session_id') != sid or state.get('session_id') != sid
                or record.get('root') != root or plan.get('root') != root or state.get('root') != root):
            return None
        replacement = dict(task)
        order_path = job / 'order-after-organize-v3.json'
        if job_id in state['history']:
            if 'draft_before' in plan:
                # A changed imported manifest must remain eligible to restore its prior draft.
                return None
            if state['revision'] < plan['revision'] + 1 or not order_path.is_file():
                return None
            order = load_json(order_path)
            if (order.get('kind') != 'confirmed' or order.get('task_id') != sid or order.get('source_root') != root
                    or order.get('revision') != plan['revision'] + 1
                    or any(order.get(key) != plan['before'].get(key) for key in ('files', 'product', 'catalog_version'))
                    or (state['revision'] == order['revision'] and
                        (state['last_job'] != job_id or
                         any(state.get(key) != order.get(key) for key in ('files', 'product', 'catalog_version', 'archive_roots'))))):
                return None
            record_status = 'applied'
            replacement.update(status='organized', stage='organized', recovery_status='applied',
                               revision_after=order['revision'], archive_roots=order['archive_roots'], order=str(order_path))
            replacement.pop('error', None)
            if task['action'] == 'package':
                replacement.update(status='package-failed', stage='packaging',
                                   error='整理已提交，输出意外中断；可以按原范围重试输出')
        elif record['status'] == 'moving':
            record_status = 'rolled-back'
            replacement.update(status='organize-failed', recovery_status='rolled-back',
                               error='上次执行在保存草稿前中断；原图保留，请重新预览')
        else:
            return None
        record_path = job / 'organize-record.json'
        with task_journal.transaction(journal):
            latest = load_json(journal)
            if latest != task or load_json(record_path) != record:
                return latest
            if record['status'] != record_status:
                durable_json(record_path, dict(record, status=record_status))
            durable_json(journal, replacement)
        return replacement

    def _read_ordinary_completion(self, job, task):
        if task.get('output_root') or task.get('action') != 'package':
            return None
        try:
            plan, order, order_digest, expected = self._legacy_ordinary_zip_plan(job, task)
            storage = job / 'packages'
            require(storage.resolve() == storage, '内部 ZIP 路径越界')
        except (OSError, ValueError, KeyError, TypeError):
            return None
        for folder in sorted(storage.glob('image-zip-*')):
            try:
                packages = self._verify_legacy_ordinary_zip(folder, plan, order, order_digest, expected)
                return {'status': 'packaged', 'stage': 'done', 'zip_output': str(folder), 'packages': packages,
                        'zip_files': [str(folder / item['name']) for item in packages], 'image_count': expected['image_count'],
                        'ordinary_output_recovered': True}
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return None

    @staticmethod
    def _legacy_ordinary_zip_plan(job, task):
        plan = load_json(job / 'plan-v3.json')
        require(plan['job_id'] == task['task_id'] == job.name and plan['session_id'] == task['session_id']
                and plan['root'] == task['root'] and plan['action'] == 'package'
                and plan['before']['product'] == task['product'] and str(job) == task['output']
                and job.resolve() == job, '内部 ZIP 与本批不一致')
        order_path = job / 'package-order-v2.json'
        require(order_path.resolve() == order_path, '内部 ZIP 清单路径越界')
        order_digest = sha256(order_path)
        order = load_json(order_path)
        require(order['product'] == task['product'] and order['catalog_version'] == task['catalog_version'],
                '内部 ZIP 的排序清单与本批不一致')
        root = Path(plan['root'])
        _, files, groups = image_zip._order_inputs(root, order, verify_files=False)
        expected = image_zip._assemble_plan(root, files, groups, order, plan['mapping'], 'full', None, 'sequential',
                                            legacy_color_match=True)
        return plan, order, order_digest, expected

    @classmethod
    def verify_historical_zip(cls, job, task, path, index):
        packages = cls._verify_legacy_ordinary_zip(path.parent, *cls._legacy_ordinary_zip_plan(job, task),
                                                    allow_undigested=True)
        require(0 <= index < len(packages) and packages[index]['name'] == path.name, '内部 ZIP 与本批下载编号不一致')
        return packages[index]

    @staticmethod
    def _verify_legacy_ordinary_zip(folder, plan, order, order_digest, common, *, allow_undigested=False):
        members = {path.name for path in archive_stage.direct_children(folder)}
        report = load_json(folder / 'report.json')
        require(report['status'] == 'passed' and report['input_sha256'] == {
                    'order': order_digest, 'mapping': plan['mapping_sha256'], 'slots': None}
                and report['image_count'] == common['image_count']
                and load_json(folder / 'order.json') == order and load_json(folder / 'mapping.json') == plan['mapping']
                and load_json(folder / 'plan.json') == common, '内部 ZIP 回执与本批不一致')
        batches = image_zip.split_entries(common['entries'])
        named = archive_stage.archive_names(order['product'], len(batches))
        recorded = report['packages']
        require(batches and len(recorded) == len(batches), '内部 ZIP 回执缺少本批文件')
        packages = []
        for index, (final, batch, item) in enumerate(zip(named, batches, recorded), 1):
            aliases = {final, f'images-{index:03d}.zip'}
            existing = aliases & members
            require(len(existing) == 1 and item['name'] in aliases and item['images'] == len(batch),
                    '内部 ZIP 名称或回执与本批不一致')
            name = next(iter(existing))
            archive = folder / name
            before = archive_stage.file_fingerprint(archive)
            if allow_undigested and not {'bytes', 'sha256'}.issubset(item):
                package = archive_stage.verify_zip(archive, batch, report=True)
                require(all(key not in item or package[key] == item[key] for key in ('bytes', 'sha256')),
                        '内部 ZIP 与回执摘要不一致')
            else:
                require(before[2] == item['bytes'] and sha256(archive) == item['sha256'], '内部 ZIP 与回执摘要不一致')
                archive_stage.verify_zip(archive, batch)
                package = {'name': name, 'images': item['images'], 'bytes': item['bytes'], 'sha256': item['sha256']}
            require(archive_stage.file_fingerprint(archive) == before, '核验期间 ZIP 文件发生变化')
            packages.append(package)
        require(members == {'mapping.json', 'order.json', 'plan.json', 'report.json', *(item['name'] for item in packages)},
                '内部 ZIP 目录不完整或包含其他文件')
        return packages

    def _finish_ordinary_recovery(self, path, task):
        return task

    def session_batches(self, session_id, *, unreadable=None):
        paths = []
        for path in self.tasks.glob("v3-*/task.json"):
            try:
                paths.append((path.stat().st_mtime, path))
            except OSError:
                if unreadable is None:
                    raise
                unreadable.append(path.parent.name)
        for _, path in sorted(paths, reverse=True):
            try:
                owner = task_journal.require_task_identity(path, self.sessions.batch_summary(path))
                if owner['session_id'] != session_id:
                    continue
                task = self.task(path.parent.name)
                require(isinstance(task, dict) and task.get('task_id') == path.parent.name
                        and isinstance(task.get('status'), str), '任务日志与本批不符')
            except (OSError, ValueError, KeyError, TypeError):
                if unreadable is None:
                    raise
                unreadable.append(path.parent.name)
                continue
            yield task

    def pending_job(self, session_id):
        unreadable = []
        for task in self.session_batches(session_id, unreadable=unreadable):
            if batch_blocks_edits(task):
                return task["task_id"]
        if unreadable:
            state = self.sessions.load(session_id)
            known = {*state['history'], state.get('last_job'), state.get('last_output_job')}
            for job_id in unreadable:
                if job_id in known or task_journal.planned_session(self.tasks / job_id) == session_id:
                    return job_id
        return None

    def output_started_at(self, task):
        started_at = task.get("started_at")
        if isinstance(started_at, str) and started_at:
            return started_at
        if task.get("operation") == "export-only":
            # Older slot exports stored preview time in the task. Their saved
            # confirmation was written when execution was accepted.
            path = self.task_path(task["task_id"]) / "input-order-v5.json"
            try:
                order = load_json(path)
            except (OSError, ValueError):
                pass
            else:
                if (isinstance(order, dict) and order.get("task_id") == task["session_id"]
                        and order.get("operation") == "export-only"):
                    exported_at = order.get("exported_at")
                    if isinstance(exported_at, str) and exported_at:
                        return exported_at
        created_at = task.get('created_at')
        return created_at if isinstance(created_at, str) else ''

    def session_batch_links(self, session_id, *, recent_tasks=None):
        """Expose recovery, output and undo actions independently."""
        pending = None
        newest = None
        newest_start = ""
        latest_output = None
        latest_start = ""
        naming_batches = {}
        unreadable = []
        for task in self.session_batches(session_id, unreadable=unreadable):
            if recent_tasks is not None and len(recent_tasks) < 20:
                recent_tasks.append(task)
            if pending is None and batch_blocks_edits(task):
                pending = task["task_id"]
            started = self.output_started_at(task)
            if newest is None or started > newest_start:
                newest = task["task_id"]
                newest_start = started
            if (task.get("operation") != "export-only" and task.get("naming_undo_status") != "undone"
                    and task["status"] in {"organized", "packaged", "images-ready", "package-failed", "review-pack-failed"}):
                naming_batches[task["task_id"]] = task
            if task["status"] in {"packaged", "images-ready", "package-failed", "review-pack-failed"}:
                if latest_output is None or started > latest_start:
                    latest_output = task
                    latest_start = started
        retry = latest_output["task_id"] if latest_output and latest_output["status"] == "package-failed" else None
        undo = self._session_undo_job(session_id, naming_batches) if naming_batches and pending is None else None
        links = {"pending_job": pending, "retry_job": retry, "undo_job": undo, "visible_job": pending or newest}
        if undo and naming_batches[undo].get("version") == "3.0.0":
            links["undo_kind"] = "organize"
        if unreadable:
            links['batch_status_warnings'] = unreadable
        return links

    def _latest_naming_batch(self, state, *, names_only=True, recovering=None):
        """Skip completed batches that the requested undo would leave in place."""
        for job_id in reversed(state['history']):
            try:
                job = self.task_path(job_id)
                record = load_json(job / 'organize-record.json')
                pending = job_id == recovering and record['status'] in {'moving', 'needs-recovery'}
                recorded_archive_root(record, job)
                require(record['format'] == 'glassbox-organize-record' and record['format_version'] == 3
                        and (pending or record['status'] == 'applied') and record['session_id'] == state['session_id']
                        and path_key(record['root']) == path_key(state['root'])
                        and isinstance(record['entries'], list), '整理记录与草稿不一致')
                if pending or (record['entries'] and (not names_only or
                        any(Path(row['old']).name != Path(row['new']).name for row in record['entries']))):
                    return job_id, record
                task = load_json(job / 'task.json')
                require(task['task_id'] == job_id and task['session_id'] == state['session_id']
                        and path_key(task['root']) == path_key(state['root'])
                        and task.get('operation') != 'export-only'
                        and task['status'] in {'organized', 'images-ready', 'packaged', 'package-failed', 'review-pack-failed'}
                        and not batch_blocks_edits(task), '整理批次尚未完成')
                if record['entries'] and task.get('version') == '3.0.0':
                    # Legacy undo also restores files physically or rolls back the saved draft.
                    return job_id, record
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise InputError(f'请先核对或恢复命名批次 {job_id}：{exc}') from exc
        return None, None

    def _undo_is_in_order(self, state, job_id, *, names_only=True, recovering=False):
        return state['last_job'] == job_id or self._latest_naming_batch(
            state, names_only=names_only, recovering=job_id if recovering else None)[0] == job_id

    def _session_undo_job(self, session_id, candidates):
        from pipeline_v31 import naming_undo_entries, validate_naming_undo

        try:
            with self.sessions.lock, self.sessions.lock_session(session_id, required=False) as owned:
                if not owned or session_id in self.sessions.busy:
                    return None
                state = self.sessions.load(session_id)
                if path_key(state["root"]) in self.running_roots or state.get("drop_recovery_warning"):
                    return None
                job_id, record = self._latest_naming_batch(state)
                if job_id not in candidates:
                    return None
                full_restore = candidates[job_id].get("version") == "3.0.0"
                require_latest_rename(self.workspace, Path(state['root']), job_id,
                                      record.get('created_at') or candidates[job_id].get('created_at'), record['entries'],
                                      names_only=not full_restore)
                if full_restore:
                    paths = {row["id"]: row["source_path"] for row in state["files"]}
                    if (not self._undo_is_in_order(state, job_id, names_only=False)
                            or not record["entries"]
                            or any(paths.get(row["id"]) != row["new"] for row in record["entries"])):
                        return None
                    self.sessions.require_recovered_sources(record["allowed_roots"], excluding=job_id)
                    entries = [{**row, "old": row["new"], "new": row["old"]} for row in record["entries"]]
                else:
                    entries = naming_undo_entries(state, record)
                    if not entries:
                        return None
                    undo_record = {"entries": entries, "allowed_roots": list(self.sessions.allowed(state))}
                    validate_naming_undo(self, candidates[job_id], state, record, undo_record)
                sources = {path_key(row["old"]) for row in entries}
                for row in entries:
                    source, target = Path(row["old"]), Path(row["new"])
                    info = source.lstat()
                    if (not S_ISREG(info.st_mode) or [info.st_dev, info.st_ino] != row["file_id"]
                            or info.st_size != row["size"]
                            or (path_key(target) not in sources and (target.exists() or target.is_symlink()))):
                        return None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return job_id

    def prepare(self, session_id, action="package", **kwargs):
        return self._prepare(session_id, action, zip_split=image_zip.split_entries, **kwargs)

    def _prepare(self, session_id, action, *, zip_split, operation="organize", targets=None, mapping_override=None,
                 mapping_path=None, expected_mapping_sha256=None, approved_state=None, mapping_sheet=None):
        require(action in {"organize", "package"} and operation in {"organize", "rename-only"}, "未知执行方式")
        require(operation != "rename-only" or action == "organize", "高级替换仅负责改名，请另行确认图片位置后生成 ZIP")
        with self.sessions.lock:
            require(session_id not in self.sessions.busy, "任务正在执行")
            state = self.sessions.load(session_id)
            require_legacy_full_scope(state)
            draft_before = None
            if approved_state is not None:
                require(all(approved_state[key] == state[key] for key in ('session_id', 'root', 'revision')),
                        '导出之后任务已有变化，请重新确认')
                require_legacy_full_scope(approved_state)
                draft_before, state = state, approved_state
            root_id = draft_root_id(state)
            self.sessions.require_recovered_sources(self.sessions.allowed(state))
            self.sessions.verify(state)
            root = Path(state["root"])
            require(len({tuple(f["file_id"]) for f in state["files"]}) == len(state["files"]), "多张图片指向同一文件，无法安全整理")
            job_id = "v3-" + uuid.uuid4().hex[:24]
            archive = new_archive_root(root, job_id)
            allowed = [str(p) for p in self.sessions.allowed(state)] + [str(archive)]
            desired = {}
            selected = [f for f in state["files"] if f["position"] is not None]
            if operation == "organize":
                for row in state['files']:
                    require_color_confirmation(row)
                require(selected, "请至少选一张图片放入槽位")
                positions = set()
                for row in selected:
                    n, color = row["position"], row["color"]
                    slot(n)
                    valid_name(color)
                    key = self.layout_color_key(color), n
                    require(key not in positions, "同色同位置有多张图片")
                    positions.add(key)
                    relative = Path(row["origin_relative"])
                    target = root / relative.parent / f"{color}-{n}{Path(row['source_path']).suffix}"
                    valid_name(target.name)
                    desired[row["id"]] = str(target.absolute())
                for row in state["files"]:
                    if row["id"] in desired:
                        continue
                    current = Path(row["source_path"])
                    if current.resolve().is_relative_to(root.resolve()):
                        desired[row["id"]] = str(archive / Path(row["origin_relative"]).parent / current.name)
                    else:
                        desired[row["id"]] = row["source_path"]  # Already archived in an earlier batch.
            else:
                require(isinstance(targets, list) and targets, "请勾选图片并输入替换规则")
                by_id = {r["id"]: r for r in state["files"]}
                used = set()
                for entry in targets:
                    uid, name = entry.get("id"), entry.get("name")
                    require(uid in by_id and uid not in used, "高级替换包含重复或未知图片")
                    require_color_confirmation(by_id[uid])
                    used.add(uid)
                    valid_name(name)
                    current = Path(by_id[uid]["source_path"])
                    require(Path(name).suffix == current.suffix, "高级替换必须保留扩展名")
                    desired[uid] = str(current.with_name(name))
            destinations = set()
            old_keys = {path_key(f["source_path"]) for f in state["files"] if f["id"] in desired}
            entries, summary = [], []
            for row in state["files"]:
                if row["id"] not in desired:
                    continue
                target = Path(desired[row["id"]])
                key = path_key(target)
                require(key not in destinations, f"多张图片将同名：{target.name}")
                require(key in old_keys or not os.path.lexists(target), f"目标名被未处理文件占用：{target}")
                in_scope(target, allowed)
                destinations.add(key)
                if str(target) != row["source_path"]:
                    require_movable_picture(Path(row["source_path"]))
                    entries.append({"id": row["id"], "old": row["source_path"], "new": str(target), "temporary": None,
                                    "sha256": row["sha256"], "size": row["size"], "file_id": row["file_id"]})
                summary.append({"id": row["id"], "old": row["source_path"], "new": str(target), "color": row["color"],
                                "slot": slot(row["position"]) if row["position"] else None,
                                "extra": row["position"] is None and operation == "organize"})
            require_external_archive(root, archive, entries)
            mapping, catalog_file, output_count, asin_count = None, None, 0, 0
            if action == "package":
                for row in selected:
                    require_image(row['source_path'])
                require(state["product"], "请输入款号或 seller SKU 后再生成 ZIP；也可先仅整理")
                self.product_provenance.check_product(state, selected_ids={row['id'] for row in selected})
                if mapping_override is None:
                    catalog = self.sessions.catalog(state["catalog_version"])
                    mapping = catalog_data.mapping_for(catalog, state["product"], colors=[row['color'] for row in selected])
                else:
                    require(mapping_path, "临时映射需要记录其来源文件")
                    mapping = mapping_override
                groups = [{"label": c, "order": [r["id"] for r in selected if r["color"] == c]}
                          for c in dict.fromkeys(f["color"] for f in selected)]
                normalized = scope_v32.normalize_mapping(mapping, groups, scope_v32.ALL)
                if mapping_override is not None:
                    check_temporary_json_asins(self.sessions, state, mapping_path, normalized)
                asin_count = len({a for values in normalized.values() for a in values})
                estimates = []
                for row in selected:
                    for asin in normalized[color_key(row["color"])]:
                        estimates.append({"source": row["source_path"], "target": f"{asin}.{slot(row['position'])}{Path(row['source_path']).suffix.lower()}", "size": row["size"]})
                if zip_split is not None:
                    zip_split(estimates)
                output_count = len(estimates)
                catalog_file = str(local_input_path(mapping_path)) if mapping_path else str(self.workspace / "catalogs" / state["catalog_version"] / "catalog.json")
            mapping_sha256 = image_zip.local_input_digest(catalog_file) if catalog_file else None
            if expected_mapping_sha256 and catalog_file:
                require(mapping_sha256 == expected_mapping_sha256, "读取期间临时映射已变化，请重新预览")
            plan = {"preview_id": uuid.uuid4().hex, "job_id": job_id, "session_id": session_id, "revision": state["revision"],
                    "action": action, "operation": operation, "root": state["root"], "archive_root": str(archive),
                    "archive_location": str(archive),
                    "allowed_roots": allowed, "created_at": now(), "entries": entries, "desired": desired, "summary": summary,
                    "mapping": mapping, "catalog_file": catalog_file, "output_count": output_count,
                    "mapping_sha256": mapping_sha256,
                    "asin_count": asin_count,
                    "before": {**state, "root_file_id": root_id}}
            if mapping_sheet is not None and catalog_file:
                plan['mapping_sheet'] = mapping_sheet
            if draft_before is not None:
                plan['draft_before'] = draft_before
            durable_json(self.previews / (plan["preview_id"] + ".json"), plan)
            return plan

    def preview(self, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "预览标识无效")
        path = self.previews / (preview_id + ".json")
        require(path.is_file(), "预览已丢失，请重新预览")
        return image_zip.confirmed_preview(load_json(path), preview_id)

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            job = self.task_path(plan["job_id"])
            if (job / "task.json").exists():
                return self.task(plan["job_id"])  # Idempotent repeated clicks.
            version = plan.get('tool_version') or '3.0.0'
            require(version == getattr(self, 'version', '3.0.0'),
                    '预览版本与当前命令不匹配，请使用对应版本或重新预览')
            require_legacy_full_scope(plan)
            state = self.sessions.load(plan["session_id"])
            require(state["revision"] == plan["revision"], "预览之后布局已变更，请重新预览")
            require_legacy_full_scope(state)
            require_legacy_full_scope(plan['before'])
            approved = plan['before'] if 'draft_before' in plan else state
            handled = {row['id'] for row in plan['summary']}
            for row in approved['files']:
                if row['id'] in handled:
                    require_color_confirmation(row)
            if plan['action'] == 'package':
                selected_ids = {row['id'] for row in plan['summary'] if row.get('slot')}
                self.product_provenance.check_product(approved, selected_ids=selected_ids)
                validate_previous_mapping(self, plan, approved)
            require(plan["session_id"] not in self.sessions.busy and path_key(plan["root"]) not in self.running_roots, "这个图片目录已有任务正在执行")
            self.sessions.require_recovered_sources(plan['allowed_roots'], excluding=plan['job_id'])
            self.sessions.verify(state)
            if plan['action'] == 'package':
                for row in approved['files']:
                    if row['id'] in handled and row['position'] is not None:
                        require_image(row['source_path'])
            if plan.get("catalog_file"):
                require(image_zip.local_input_digest(plan["catalog_file"]) == plan["mapping_sha256"], "映射文件在预览后已变化，请重新预览")
            job.mkdir(exist_ok=True)
            task = {"task_id": plan["job_id"], "version": "3.0.0", "session_id": plan["session_id"], "root": plan["root"],
                    "created_at": now(), "status": "queued", "stage": "organizing", "action": plan["action"],
                    "product": approved["product"], "catalog_version": approved["catalog_version"], "output": str(job),
                    "record": str(job / "organize-record.json"), "zip_files": []}
            task["worker_pid"] = os.getpid()
            confirmed = self._export_confirmed_order(approved, plan)
            return self._queue_ordinary_batch(plan, task, confirmed, background=background)

    def _queue_ordinary_batch(self, plan, task, confirmed, *, background):
        job = self.task_path(task['task_id'])
        journal = job / 'task.json'
        if 'output_root_id' in plan:
            task['output_root_id'] = plan['output_root_id']
        with ExitStack() as lease:
            with task_journal.transaction(journal):
                if journal.is_file():
                    return task_journal.read_task(journal)
                require(lease.enter_context(task_journal.worker_claim(journal, 'ordinary')), '本批文件任务正在执行')
                task['ordinary_worker_claim'] = True
                durable_json(job / 'plan-v3.json', plan)
                durable_json(job / 'input-order-v3.json', {**confirmed, 'batch_snapshot': task['task_id']})
                durable_json(journal, task)
            self.sessions.busy.add(plan['session_id'])
            self.running_roots.add(path_key(plan['root']))
            return self._start_organize_worker(plan, task, lease.pop_all(), background=background)

    def _start_organize_worker(self, plan, task, lease, *, background):
        def run():
            with lease:
                self._execute(plan, task)

        if not background:
            run()
            return self.task(plan['job_id'])
        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError as exc:
            with lease:
                try:
                    self._fail_before_organizing(plan, task, f'启动整理线程失败，请重新预览后执行：{exc}')
                finally:
                    self._release(plan)
            return self.task(plan['job_id'])
        return task

    def _start_reviewed_pack_worker(self, task, worker, *, background, lease=None):
        job_id, preview_id = task['task_id'], task['pack_preview_id']
        self.reviewed_pack_jobs.add(preview_id)
        activity = lease if lease is not None else nullcontext()

        def run():
            try:
                with activity:
                    worker()
            finally:
                with self.guard:
                    self.reviewed_pack_jobs.discard(preview_id)

        if background:
            try:
                threading.Thread(target=run, daemon=True).start()
            except RuntimeError as exc:
                with activity:
                    self.reviewed_pack_jobs.discard(preview_id)
                    failed = dict(task, status='review-pack-failed', stage='done', error=f'无法启动成品打包：{exc}')
                    task_journal.compare_and_write(self.task_path(job_id) / 'task.json', task, failed, durable_json)
        else:
            run()
        return self.task(job_id)

    def _start_retry_worker(self, plan, task, observed, worker, *, background):
        job_id = task['task_id']
        journal = self.task_path(job_id) / 'task.json'
        with ExitStack() as admission:
            if plan.get('output_root'):
                admission.enter_context(hold_output_directory(plan, allow_legacy=True))
            require(admission.enter_context(task_journal.worker_claim(journal, 'ordinary')), '本批文件任务正在执行')
            task['ordinary_worker_claim'] = True
            task_journal.claim_transition(journal, observed, task, durable_json)
            self.sessions.busy.add(plan['session_id'])
            self.running_roots.add(path_key(plan['root']))
            lease = admission.pop_all()

        def run():
            with lease:
                worker()

        if not background:
            run()
            return self.task(job_id)
        accepted = dict(task)
        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError as exc:
            failed = dict(task, status='package-failed', error=f'启动输出线程失败，可以按原范围重试：{exc}')
            with lease:
                try:
                    self.organize_startup.record_failure(journal, task, failed, durable_json)
                finally:
                    self._release(plan)
            return self.task(job_id)
        return accepted

    def _release(self, plan):
        with self.guard:
            self.sessions.busy.discard(plan["session_id"])
            self.running_roots.discard(path_key(plan["root"]))

    def _execute(self, plan, queued=None, *, fault_after=None):
        try:
            # Keep the in-process draft state consistent with its file transaction.
            with self.sessions.lock:
                return self._execute_transaction(plan, queued=queued, fault_after=fault_after)
        finally:
            self._release(plan)

    def _fail_before_organizing(self, plan, task, error):
        journal = self.task_path(plan['job_id']) / 'task.json'
        failed = dict(task, status='organize-failed', error=str(error), recovery_status='prepared')
        self.organize_startup.record_failure(journal, task, failed, durable_json)

    def _execute_transaction(self, plan, *, queued=None, **kwargs):
        journal = self.task_path(plan['job_id']) / 'task.json'
        queued = queued if queued is not None else self.task(plan['job_id'])
        task = dict(queued, status='running', stage='organizing')
        if not self.organize_startup.begin(journal, queued, task, 'organize-failed', '请重新预览后执行。', durable_json):
            return
        with ExitStack() as leases:
            try:
                for root in dict.fromkeys([plan['root'], *plan['allowed_roots']]):
                    leases.enter_context(self.sessions.lock_root(root))
                self.sessions.require_recovered_sources(plan['allowed_roots'], excluding=plan['job_id'])
                archive = Path(plan['archive_root'])
                require_external_archive(Path(plan['root']), archive, plan['entries'])
                require(archive.resolve() == archive == Path(plan.get('archive_location', archive)),
                        '备用目录位置已变化，请检查路径并重新预览')
                current = self.sessions.load(plan['session_id'])
                leases.enter_context(hold_draft_root(current, plan['before'].get('root_file_id')))
                require(current['revision'] == plan['revision'], '预览之后布局已变更，请重新预览')
                if plan.get('catalog_file'):
                    require(image_zip.local_input_digest(plan['catalog_file']) == plan['mapping_sha256'], '映射文件在预览后已变化，请重新预览')
                if plan['action'] == 'package' and plan.get('output_root'):
                    output = Path(plan['output_root'])
                    delivery = Path(plan['delivery_root'])
                    leases.enter_context(hold_output_directory(plan))
                    require_output_outside_sources(output, current['root'], plan['allowed_roots'])
                    require(delivery.parent == output and not delivery.is_symlink() and not delivery.exists()
                            and delivery.resolve() == delivery,
                            '本批输出目录已变化或被占用，请重新预览')
                if 'draft_before' in plan:
                    require(current['root'] == plan['root'], '预览之后原图目录已变更，请重新预览')
                    plan = {**plan, 'draft_before': current}
                # Slot-only output records its latest delivery without changing layout revision.
                before = dict(plan['before'])
                if 'last_output_job' in current:
                    before['last_output_job'] = current['last_output_job']
                else:
                    before.pop('last_output_job', None)
                plan = {**plan, 'before': before}
            except (OSError, ValueError) as exc:
                self._fail_before_organizing(plan, task, exc)
                return
            return self._execute_locked(plan, task=task, **kwargs)

    def _export_confirmed_order(self, state, plan):
        if 'scope' in plan:
            state = {**state, 'scope': plan['scope']}
        return self.sessions.export(state, confirmed=True)

    def _shared_rename_targets(self, plan):
        approved = plan.get('shared_rename_targets', {})
        if not approved:
            return {}
        require(plan['operation'] == 'rename-only' and plan['action'] == 'organize',
                '仅高级替换可以登记归档改名目标')
        before = {row['id']: row for row in plan['before']['files']}
        entries = {entry['id']: entry for entry in plan['entries']}
        shared = {}
        allowed = set(self.sessions.allowed(plan['before']))
        for uid, path in approved.items():
            row, entry = before[uid], entries[uid]
            source, destination = Path(row['source_path']), Path(path)
            valid_name(destination.name)
            require(entry['old'] == str(source) and entry['new'] == plan['desired'][uid] == path
                    and exact_sibling_rename(source, destination, allowed)
                    and all(row[key] == entry[key] for key in ('sha256', 'size', 'file_id')),
                    '归档改名目标与本批确认记录不一致')
            shared[uid] = destination
        authorized = allowed | set(shared.values()) | {Path(plan['archive_root'])}
        require(set(map(Path, plan['allowed_roots'])) == authorized, '归档改名记录包含任务范围外的路径')
        return shared

    def _execute_locked(self, plan, *, task, fault_after=None):
        job = self.task_path(plan["job_id"])
        record_path = job / "organize-record.json"
        record = {"format": "glassbox-organize-record", "format_version": 3, "status": "prepared", "created_at": now(),
                  "job_id": plan["job_id"], "session_id": plan["session_id"], "root": plan["root"], "allowed_roots": plan["allowed_roots"],
                  "archive_root": plan["archive_root"],
                  "archive_location": plan.get("archive_location", plan["archive_root"]),
                  "entries": copy.deepcopy(plan["entries"])}
        draft_before = plan.get('draft_before')
        committed = False
        try:
            durable_json(record_path, record)
            self.sessions.verify(plan['before'])
            shared_targets = self._shared_rename_targets(plan)
            if plan['action'] == 'package':
                selected_ids = {row['id'] for row in plan['summary'] if row.get('slot')}
                self.product_provenance.check_product(plan['before'], selected_ids=selected_ids)
            transitioned = False
            try:
                transition(record, record_path, "new", fault_after=fault_after)
                transitioned = True
                state = copy.deepcopy(plan["before"])
                for row in state["files"]:
                    row["source_path"] = plan["desired"].get(row["id"], row["source_path"])
                if Path(plan["archive_root"]).exists():
                    state["archive_roots"] = list(dict.fromkeys(state["archive_roots"] + [plan["archive_root"]]))
                state["history"].append(plan["job_id"])
                state.update(revision=state["revision"] + 1, last_job=plan["job_id"])
                if shared_targets:
                    ordinary = []
                    for row in state['files']:
                        path = shared_targets.get(row['id'])
                        if path is None:
                            ordinary.append(row)
                        else:
                            check_file(row, [path])
                    self.sessions.verify({**state, 'files': ordinary})
                else:
                    self.sessions.verify(state)
                snapshot = self._export_confirmed_order(state, plan)
                snapshot['batch_snapshot'] = plan['job_id']
                durable_json(job / "order-after-organize-v3.json", snapshot)
                with (job / "file-changes.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                    csv_export.write_rows(stream, ("old", "new", "sha256", "size"), record["entries"])
                if record['status'] == 'prepared':
                    # Record the start of the draft commit even when there are no files to rename.
                    record['status'] = 'moving'
                    durable_json(record_path, record)
                self.sessions.persist(state)
                committed = True
                record["status"] = "applied"
                durable_json(record_path, record)
                if 'selected_images' not in task:
                    task['selected_images'] = sum(row['slot'] is not None for row in plan['summary'])
                if 'extra_images' not in task:
                    task['extra_images'] = sum(row['slot'] is None for row in plan['summary'])
                task.update(status="organized", stage="organized", revision_after=state["revision"],
                            archive_roots=state["archive_roots"],
                            order=str(job / "order-after-organize-v3.json"))
                durable_json(job / "task.json", task)
            except Exception as exc:
                if not transitioned and record['status'] == 'prepared':
                    raise
                record["error"] = str(exc)
                try:
                    transition(record, record_path, "old")
                    saved = draft_before if draft_before is not None else plan['before']
                    self.sessions.verify(saved)
                    if draft_before is None or committed:
                        self.sessions.persist(copy.deepcopy(saved))
                    record["status"] = "rolled-back"
                except Exception as rollback:
                    record.update(status="needs-recovery", recovery_error=str(rollback))
                durable_json(record_path, record)
                raise
            if plan["action"] == "package":
                self._package(plan, state, task)
        except Exception as exc:
            journal = job / 'task.json'
            with task_journal.transaction(journal):
                latest = load_json(journal)
                if latest['status'] not in {'packaged', 'images-ready'}:
                    latest.update(status="package-failed" if latest.get("stage") == "packaging" else "organize-failed", error=str(exc))
                    latest["recovery_status"] = record["status"]
                    durable_json(journal, latest)
    def _package(self, plan, state, task):
        job = self.task_path(plan["job_id"])
        task.update(status="running", stage="packaging")
        durable_json(job / "task.json", task)
        self.sessions.verify(state)
        require(image_zip.local_input_digest(plan["catalog_file"]) == plan["mapping_sha256"], "已固定的映射文件发生变化，请提供原版本后重试")
        order = package_order(state)
        write_json(job / "package-order-v2.json", order)

        def recheck_source():
            self._check_retry_product(state, plan, task)

        output, report = image_zip.build(state["root"], order, plan["mapping"], job / "packages",
                                        order_path=job / "package-order-v2.json", mapping_path=plan["catalog_file"],
                                        input_hashes={"mapping": plan["mapping_sha256"]},
                                        publication=lambda: self.sessions.verify_product_for_publication(recheck_source))
        for index, item in enumerate(report["packages"], 1):
            old = output / item["name"]
            name = f"{state['product']}_ASIN_{index:02d}.zip"
            valid_name(name)
            new = output / name
            require(not new.exists(), "ZIP 交付名称已存在")
            old.rename(new)
            item.update(name=name, path=str(new))
        # Keep the original passed receipt and the exact ZIP directory intact
        # until the renamed receipt can replace it on the same volume.
        updated_report = job / "package-report-pending.json"
        durable_json(updated_report, report)
        updated_report.replace(output / "report.json")
        task.update(status="packaged", stage="done", zip_output=str(output), packages=report["packages"],
                    zip_files=[r["path"] for r in report["packages"]], image_count=report["image_count"])
        durable_json(job / "task.json", task)

    def _require_legacy_ordinary_task(self, job_id, *versions):
        journal = self.task_path(job_id) / 'task.json'
        require(journal.is_file(), '找不到该执行批次')
        task = load_json(journal)
        require(isinstance(task, dict) and task.get('task_id') == job_id and task.get('version') in versions
                and task.get('operation') != 'export-only',
                '此版本无法处理该批次，请用当前图序CLI继续操作')
        return task['version']

    def retry_package(self, job_id, *, background=True):
        from pipeline_v31 import committed_output_signature
        from session_v31 import content_signature

        with self.guard, self.sessions.lock:
            self._require_legacy_ordinary_task(job_id, '3.0.0')
            task = self.task(job_id)
            if task['status'] in {'packaged', 'images-ready'} and task.get('ordinary_output_recovered'):
                return task
            require(task["status"] == "package-failed", "只有打包失败的批次可以重试 ZIP")
            require(not undo_work_running(task), '本批正在恢复命名')
            job = self.task_path(job_id)
            plan = read_organize_plan(job, task)
            state = self.sessions.load(plan["session_id"])
            expected = committed_output_signature(job, state, plan, task, content_signature)
            require(content_signature(state) == expected, '图片位置、命名或映射已变化，请重新预览')
            require(state["session_id"] not in self.sessions.busy, "任务正在执行")
            require(path_key(state["root"]) not in self.running_roots, "同一图片目录有其他批次正在执行")
            self.sessions.verify(state)
            observed = dict(task)
            task.update(status="queued", stage="packaging", worker_pid=os.getpid(), started_at=now())
            def run():
                try:
                    with self.sessions.lock, self.sessions.lock_session(state['session_id']):
                        current = self.sessions.load(state['session_id'])
                        require(job_id in current['history'] and content_signature(current) == expected,
                                '图片位置、命名或映射已变化，请重新预览')
                        self._check_retry_product(current, plan, task)
                        self._package(plan, current, task)
                except Exception as exc:
                    latest = self.task(job_id)
                    latest.update(status="package-failed", error=str(exc))
                    durable_json(job / "task.json", latest)
                finally:
                    self._release(plan)
            return self._start_retry_worker(plan, task, observed, run, background=background)

    def _check_retry_product(self, state, plan, task):
        selected = {row['id'] for row in plan['summary'] if row.get('slot')} if 'summary' in plan else None
        self.product_provenance.check_retry_product(
            state, plan.get('created_at') or task.get('created_at'), selected_ids=selected)
        if self.retry_mapping_guard:
            self.retry_mapping_guard(plan, state)

    def _committed_undo_state(self, task):
        state = read_draft_record(self.sessions.file(task['session_id']))
        if (task['task_id'] not in state['history'] and
                (task.get('undo_started_committed') or state['revision'] > task['undo_started_revision'])):
            return state
        return None

    def _reconcile_organize_undo(self, journal, observed):
        with task_journal.worker_claim(journal, 'undo') as available:
            if not available:
                return observed
            current = load_json(journal)
            if current != observed:
                return current
            record_path = journal.with_name('organize-record.json')
            record = read_organize_record(journal.parent, current)
            state = self._committed_undo_state(current)
            committed = False
            if state is not None and record.get('session_id') == current['session_id'] and record.get('root') == state['root']:
                try:
                    allowed = self.sessions.allowed(state)
                    by_id = {row['id']: row for row in state['files']}
                    for entry in record['entries']:
                        old = Path(entry['old'])
                        in_scope(old, allowed)
                        require(by_id[entry['id']]['source_path'] == str(old) and matches(old, entry),
                                '恢复后的原图与整理记录不一致')
                    self.sessions.verify_recorded_files(state)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                else:
                    committed = True
            replacement = dict(current)
            clear_undo_claim(replacement)
            with task_journal.transaction(journal):
                latest = load_json(journal)
                if latest != current:
                    return latest
                if committed:
                    if record['status'] != 'undone':
                        record.update(status='undone', undone_at=now())
                        durable_json(record_path, record)
                    replacement.update(status='undone', stage='undone', recovery_status='undone')
                elif record['status'] != 'applied' or state is not None:
                    if record['status'] == 'undone':
                        record['status'] = 'needs-recovery'
                        durable_json(record_path, record)
                    replacement.update(recovery_status='needs-recovery', undo_recovery_pending=True)
                durable_json(journal, replacement)
                return replacement

    @contextmanager
    def _claim_undo_work(self, task, state, *, draft_already_restored=False):
        journal = self.task_path(task['task_id']) / 'task.json'
        with task_journal.worker_claim(journal, 'undo') as claimed:
            require(claimed and not undo_work_running(task), '本批正在恢复命名')
            replacement = undo_claim(task, state, 'organize', committed=draft_already_restored)
            replacement['undo_worker_pid'] = os.getpid()
            task_journal.claim_transition(journal, task, replacement, durable_json)
            yield journal

    @staticmethod
    def _finish_undo_work(journal, **changes):
        with task_journal.transaction(journal):
            latest = load_json(journal)
            require(latest.get('undo_worker_pid') == os.getpid() and latest.get('undo_worker_lock') == 'organize',
                    '本批恢复状态已变化，请刷新后重试')
            clear_undo_claim(latest)
            latest.update(changes)
            durable_json(journal, latest)

    def undo(self, job_id):
        return self._restore_organize(job_id, version='3.0.0')

    def _restore_organize(self, job_id, *, version):
        with self.guard, self.sessions.lock, ExitStack() as leases:
            self._require_legacy_ordinary_task(job_id, version)
            task = self.task(job_id)
            require(not batch_is_running(task), '本批正在执行')
            session_id = task["session_id"]
            leases.enter_context(self.sessions.lock_session(session_id))
            task = self.task(job_id)
            require(session_id not in self.sessions.busy, "任务正在执行")
            state = self.sessions.load(session_id)
            require(path_key(state["root"]) not in self.running_roots, "同一图片目录有其他批次正在执行")
            record_path = self.task_path(job_id) / "organize-record.json"
            record = read_organize_record(record_path.parent, task)
            for root in record['allowed_roots']:
                leases.enter_context(self.sessions.lock_root(root))
            leases.enter_context(hold_draft_root(state))
            require(record["status"] in {"applied", "moving", "needs-recovery"}, "该批次尚未执行或已经撤销")
            if record["status"] == "applied" or job_id in state["history"]:
                require(self._undo_is_in_order(state, job_id, names_only=False, recovering=record['status'] != 'applied'),
                        "请先撤销较新的整理批次")
            if record["status"] == "applied":
                self.sessions.require_recovered_sources(record['allowed_roots'], excluding=job_id)
                require_latest_rename(self.workspace, Path(state['root']), job_id,
                                      record.get('created_at') or task.get('created_at'), record['entries'],
                                      names_only=False)
                require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
                self.sessions.verify_recorded_files(state)
                by_id = {row['id']: row for row in state['files']}
                for item in record['entries']:
                    require(Path(by_id[item['id']]['source_path']).name == Path(item['new']).name,
                            '本批整理后图片名称已有变化，请先撤销较新的改名')
            plan = read_organize_plan(self.task_path(job_id), task)
            original_draft = None if record['status'] == 'applied' else plan.get('draft_before')
            if (original_draft is not None and job_id in state['history']
                    and state['revision'] == plan['revision'] + 1):
                # Recover the layout that an interrupted confirmation imported.
                restored = copy.deepcopy(original_draft)
                if 'last_output_job' in state:
                    restored['last_output_job'] = state['last_output_job']
            else:
                # An undo only restores paths recorded by this batch. A newer
                # draft can already contain more photos and different slots.
                restored = copy.deepcopy(state)
                old_paths = {entry['id']: entry['old'] for entry in record['entries']}
                for row in restored['files']:
                    row['source_path'] = old_paths.get(row['id'], row['source_path'])
                restored['history'] = [uid for uid in restored['history'] if uid != job_id]
                archive = plan.get('archive_root')
                if archive in restored['archive_roots'] and not any(
                        Path(row['source_path']).is_relative_to(archive) for row in restored['files']):
                    restored['archive_roots'].remove(archive)
            draft_unchanged = restored == state
            with self._claim_undo_work(task, state, draft_already_restored=draft_unchanged) as journal:
                changes = {}
                transitioned = False
                try:
                    transition(record, record_path, "old")
                    transitioned = True
                    self.sessions.verify_recorded_files(restored)
                    if not draft_unchanged:
                        restored['revision'] = state['revision'] + 1
                        restored['last_job'] = restored['history'][-1] if restored['history'] else None
                        self.sessions.persist(restored)
                    record.update(status="undone", undone_at=now())
                    durable_json(record_path, record)
                    changes.update(status='undone', stage='undone', recovery_status='undone')
                    return restored
                except Exception as exc:
                    if not transitioned and record['status'] == 'applied':
                        raise  # Preflight rejected the undo before staging any file.
                    record["undo_error"] = str(exc)
                    if record["status"] == "moving":
                        record["status"] = "needs-recovery"
                    changes.update(recovery_status='needs-recovery', undo_recovery_pending=True)
                    durable_json(record_path, record)
                    raise
                finally:
                    self._finish_undo_work(journal, **changes)


def package_order(state):
    root = Path(state["root"])
    selected = [f for f in state["files"] if f["position"] is not None]
    records = [{"path": Path(f["source_path"]).relative_to(root).as_posix(), "size": f["size"], "sha256": f["sha256"],
                "file_id": f["file_id"], "source_number": f["position"]} for f in selected]
    groups = []
    for i, color in enumerate(dict.fromkeys(f["color"] for f in selected)):
        rows = sorted((f for f in selected if f["color"] == color), key=lambda f: f["position"])
        paths = [Path(f["source_path"]).relative_to(root).as_posix() for f in rows]
        groups.append({"id": f"g{i}", "label": color, "order": paths, "excluded": [], "confirmed": True,
                       "confirmed_at": now(), "slots": {p: slot(f["position"]) for p, f in zip(paths, rows)}})
    return {"format": "glassbox-image-order", "format_version": 2, "kind": "confirmed", "operation": "pack-only",
            "folder_name": root.name, "product": state["product"], "catalog_version": state["catalog_version"],
            "files": records, "groups": groups, "untouched": [], "unmarked_policy": "keep"}
