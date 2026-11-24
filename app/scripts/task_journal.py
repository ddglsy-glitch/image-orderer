"""Short, reentrant interprocess transactions for one job journal."""

from contextlib import contextmanager
from errno import EACCES, EAGAIN, EDEADLK
import os
from pathlib import Path
import re
import threading
import time

from image_zip import load_json, require


_held = threading.local()


def is_batch_task(path):
    path = Path(path)
    return (path.name == 'task.json' and path.parent.parent.name == 'tasks'
            and re.fullmatch(r'v3-[0-9a-f]{24}', path.parent.name) is not None)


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
