"""Short, reentrant interprocess transactions for one job journal."""

from contextlib import contextmanager
from errno import EACCES, EAGAIN, EDEADLK
import os
from pathlib import Path
import re
import threading
import time

from image_zip import InputError, load_json, require


_held = threading.local()
PENDING_RENAME_STATES = {'moving', 'needs-recovery', 'undoing'}
COMPLETED_RENAME_STATES = {'applied', 'rolled-back', 'undone', 'names-undone'}
ORIGINAL_FILE_JOURNALS = {'organize-record.json', 'name-undo-v31.json', 'rename-record.json'}


def is_batch_task(path):
    path = Path(path)
    prefix = {'tasks': 'v3', 'prep-tasks-v33': 'prep'}.get(path.parent.parent.name)
    return (path.name == 'task.json' and prefix is not None
            and re.fullmatch(prefix + r'-[0-9a-f]{24}', path.parent.name) is not None)


@contextmanager
def file_claim(path):
    """Try one OS lock; closing its handle releases it even on process exit."""
    with path.open('a+b') as stream:
        try:
            if os.name == 'nt':
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {EACCES, EAGAIN, EDEADLK}:
                raise
            yield False
            return
        yield True


def worker_lock_path(journal, purpose):
    require(isinstance(purpose, str) and re.fullmatch(r'[a-z]+(?:-[a-z]+)*', purpose), '无效任务活动锁')
    return Path(journal).with_name(f'.{purpose}-worker.lock')


@contextmanager
def worker_claim(journal, purpose):
    """Hold this job's nonblocking OS worker lock across active state and writes."""
    with file_claim(worker_lock_path(journal, purpose)) as claimed:
        yield claimed


def worker_active(journal, purpose):
    with worker_claim(journal, purpose) as claimed:
        return not claimed


@contextmanager
def transaction(path):
    lock_path = Path(path).parent.resolve() / '.task-journal.lock'
    active = getattr(_held, 'paths', None)
    if active is None:
        _held.paths = active = set()
    if lock_path in active:
        yield
        return
    deadline = time.monotonic() + 10
    while True:
        with file_claim(lock_path) as claimed:
            if claimed:
                active.add(lock_path)
                try:
                    yield
                finally:
                    active.remove(lock_path)
                return
        require(time.monotonic() < deadline, '本批状态正在由另一进程保存，请稍后重试')
        time.sleep(.025)


def compare_and_write(path, observed, replacement, save):
    with transaction(path):
        current = load_json(path)
        if current != observed:
            return False, current
        save(path, replacement)
        return True, replacement


def claim_transition(path, observed, replacement, save):
    changed, _ = compare_and_write(path, observed, replacement, save)
    require(changed, '本批状态已变化，请刷新后重试')


def planned_session(directory):
    for name in ('plan-v3.json', 'plan-v33.json'):
        try:
            plan = load_json(directory / name)
        except (OSError, ValueError):
            continue
        if isinstance(plan, dict) and plan.get('job_id') == directory.name and isinstance(plan.get('session_id'), str):
            return plan['session_id']
    return None


class WorkerStartup:
    """Keep startup failures available until the original queued receipt can be checked."""

    def __init__(self):
        self._failures = {}
        self._lock = threading.Lock()

    @staticmethod
    def _check(path, task):
        require(isinstance(task, dict) and task.get('task_id') == path.parent.name
                and isinstance(task.get('status'), str), '任务日志与本批不符')

    def begin(self, path, queued, running, failed_status, next_step, save):
        try:
            changed, current = compare_and_write(path, queued, running, save)
            self._check(path, current)
            return changed
        except Exception as exc:
            failed = dict(queued, status=failed_status, error=f'启动时无法读取或更新本批日志：{exc}。{next_step}')
        self.record_failure(path, queued, failed, save)
        return False

    def record_failure(self, path, queued, failed, save):
        with self._lock:
            self._failures[path] = (queued, failed)
        try:
            self.reconcile(path, save)
        except InputError:
            # Status can still report the cause and reconcile when access returns.
            pass

    def reconcile(self, path, save):
        with self._lock:
            failure = self._failures.get(path)
        if failure is None:
            return None
        queued, failed = failure
        try:
            _, task = compare_and_write(path, queued, failed, save)
            self._check(path, task)
        except Exception as exc:
            raise InputError(f"{failed['error']} 批次 {queued['task_id']} 的日志仍无法核对；恢复访问后请再查看本批。{exc}") from exc
        with self._lock:
            if self._failures.get(path) is failure:
                del self._failures[path]
        return task


def require_recovered_sources(workspace, roots, *, excluding=None):
    """Protect the physical paths still needed by an interrupted rename."""
    from root_journal import require_no_registered_renames

    paths = {Path(root).resolve() for root in roots}
    if not paths:
        return
    require_no_registered_renames(workspace, paths, excluding=excluding)
    if workspace is None:
        return
    for pattern in ('tasks/*/organize-record.json', 'tasks/*/name-undo-v31.json',
                    'tasks/*/rename-record.json', 'prep-tasks-v33/prep-*/rename-record.json'):
        for path in Path(workspace).glob(pattern):
            if path.parent.name == excluding:
                continue
            record = load_json(path)
            if record.get('status') not in PENDING_RENAME_STATES:
                continue
            require(not rename_roots_overlap(paths, rename_record_roots(record)),
                    f'原图目录有未完成的改名恢复，请先恢复批次 {path.parent.name}')


def rename_record_roots(record):
    return {Path(root).resolve() for root in record.get('allowed_roots') or [record['root']]}


def rename_roots_overlap(roots, other_roots):
    return any(root.is_relative_to(other) or other.is_relative_to(root) for root in roots for other in other_roots)
