"""Cross-process ownership of a source folder while its drafts or files change."""

from contextlib import ExitStack, contextmanager, nullcontext
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import threading

import source_claims
from image_zip import InputError, load_json, require
from path_identity import local_input_path, location_key, windows_spellings
from task_journal import (COMPLETED_RENAME_STATES, ORIGINAL_FILE_JOURNALS, PENDING_RENAME_STATES, file_claim,
                          rename_record_roots, rename_roots_overlap, transaction as registry_transaction)


_held = threading.local()


def path_hash(path):
    return sha256(str(path).casefold().encode('utf-8')).hexdigest()


@cache
def _windows_local_appdata():
    import ctypes
    from ctypes import wintypes
    from uuid import UUID

    # FOLDERID_LocalAppData, encoded as a Windows GUID.
    identifier = (ctypes.c_byte * 16).from_buffer_copy(UUID('F1B32785-6FBA-4FCF-9D55-7B8E7F157091').bytes_le)
    lookup = ctypes.WinDLL('shell32').SHGetKnownFolderPath
    lookup.argtypes = (ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p))
    lookup.restype = ctypes.HRESULT
    free = ctypes.WinDLL('ole32').CoTaskMemFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    result = ctypes.c_wchar_p()
    try:
        status = lookup(ctypes.byref(identifier), 0, None, ctypes.byref(result))
        require(status == 0 and result.value, '无法从 Windows 获取当前用户的本机应用数据目录')
        return Path(result.value)
    finally:
        if result:
            free(result)


def state_directory():
    isolated = os.getenv('IMAGE_ORDERER_TEST_STATE_ROOT')
    if isolated:
        path = Path(isolated)
        require(path.is_absolute(), '测试协调目录需要绝对路径')
        return path.resolve()
    base = _windows_local_appdata() if os.name == 'nt' else Path.home() / '.local' / 'state'
    return base / 'ImageOrderer'


def pending_directory():
    return state_directory() / 'pending-renames-v1'


def active_directory():
    return state_directory() / 'root-locks-v1'


def _drop_marker(journal):
    return state_directory() / 'pending-drops-v1' / (path_hash(journal) + '.drop-pending')


def _registration_markers(directory, journal, suffix):
    # Existing v1 records use the literal spelling at the time of registration.
    candidates = [directory / (path_hash(path) + suffix) for path in windows_spellings(journal)]
    return [marker for marker in candidates if marker.is_file()] or candidates[:1]


def track_drop(journal, root, preview_id, *, finished=False, shared=True, stage=None, initial_record=None):
    """Publish a root reservation until drop cleanup or a draft commit is durable."""
    journal = Path(journal).resolve()
    root = Path(root).resolve()
    directory = state_directory() / 'pending-drops-v1'
    if finished and not directory.is_dir():
        if shared:
            source_claims.release(journal, receipt=preview_id)
        return
    from rename_files import durable_json

    directory.mkdir(parents=True, exist_ok=True)
    reference = {'journal': str(journal), 'root': str(root), 'preview_id': preview_id}
    roots = [root, stage] if stage is not None else [root]
    claim = (source_claims.reserve(journal, roots, receipt=preview_id, stage=stage)
             if shared and not finished else nullcontext())
    with claim:
        if initial_record is not None:
            durable_json(journal, initial_record)
    with registry_transaction(directory / 'index'):
        for marker in _registration_markers(directory, journal, '.drop-pending'):
            if marker.is_file():
                saved = load_json(marker)
                require(isinstance(saved, dict) and saved.keys() == reference.keys() and saved['preview_id'] == preview_id
                        and all(isinstance(saved[field], str) for field in ('journal', 'root'))
                        and location_key(saved['journal']) == location_key(journal)
                        and location_key(saved['root']) == location_key(root), '补图恢复登记与记录不一致：' + str(journal))
                if finished:
                    marker.unlink()
            elif not finished:
                durable_json(marker, reference)
    if shared and finished:
        source_claims.release(journal, receipt=preview_id)


_RETIRED = object()


def _read_registered_marker(marker):
    try:
        return load_json(marker)
    except FileNotFoundError:
        # Confirm the directory entry itself is gone. An existing dangling or
        # unreadable entry still protects its transaction.
        try:
            marker.lstat()
        except FileNotFoundError:
            return _RETIRED
        raise


def registered_drop_stage(path, preview_id):
    """Only a pending drop may reserve its exact scratch directory from source scans."""
    if source_claims.registered_stage(path, preview_id):
        return True
    directory = state_directory() / 'pending-drops-v1'
    if not directory.is_dir():
        return False
    with registry_transaction(directory / 'index'):
        for marker in directory.glob('*.drop-pending'):
            reference = _read_registered_marker(marker)
            if reference is _RETIRED or reference['preview_id'] != preview_id:
                continue
            root = Path(reference['root'])
            if location_key(path.parent) not in (location_key(root), location_key(root.parent)):
                continue
            journal = Path(reference['journal'])
            require(journal.is_absolute() and journal.name == 'drop-pending.json' and _drop_marker(journal) == marker,
                    '补图登记无法核对：' + str(marker))
            saved = load_json(journal)
            require(saved['preview_id'] == preview_id, '补图暂存登记与恢复记录不一致：' + str(journal))
            if not saved.get('cleanup_complete') and location_key(saved.get('stage', root.parent / path.name)) == location_key(path):
                return True
    return False


def require_no_registered_drops(workspace, roots, *, allow_own=False):
    directory = state_directory() / 'pending-drops-v1'
    if not directory.is_dir():
        return
    workspace = Path(workspace).resolve() if workspace is not None else None
    with registry_transaction(directory / 'index'):
        for marker in directory.glob('*.drop-pending'):
            try:
                reference = _read_registered_marker(marker)
                if reference is _RETIRED:
                    continue
                root = Path(reference['root'])
                require(root.is_absolute(), '补图登记中没有有效源目录')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise InputError('补图恢复登记无法核对，请恢复此记录后重试：' + str(marker)) from exc
            if not rename_roots_overlap(roots, [root]):
                continue
            journal = Path(reference['journal'])
            require(root.is_absolute() and journal.is_absolute() and journal.name == 'drop-pending.json'
                    and _drop_marker(journal) == marker, '补图恢复登记无法核对：' + str(marker))
            owner = journal.parent.parent
            if allow_own and owner.name in {'sessions-v3', 'sessions-selected-v34'} and workspace is not None and location_key(owner.parent) == location_key(workspace):
                continue
            raise InputError(f'原图目录有未完成的补图恢复，请从原工作区继续并完成恢复。记录：{journal}')


def _rename_reference(path, record):
    entries = [[row['old'], row['new'], row['file_id'], row['size'], row['sha256']] for row in record['entries']]
    signature = sha256(json.dumps(entries, ensure_ascii=False).encode('utf-8')).hexdigest()
    return {'record': str(path), 'roots': sorted(map(str, rename_record_roots(record))), 'signature': signature}


def _same_rename_reference(saved, expected):
    return (isinstance(saved, dict) and saved.keys() == expected.keys()
            and isinstance(saved['record'], str) and location_key(saved['record']) == location_key(expected['record'])
            and saved['signature'] == expected['signature']
            and isinstance(saved['roots'], list) and all(isinstance(root, str) for root in saved['roots'])
            and {location_key(root) for root in saved['roots']} == {location_key(root) for root in expected['roots']})


def _changes_originals(record):
    return any(row['old'] != row['new'] for row in record['entries'])


def reserve_pending_rename(journal, record):
    """Check shared admission before updating the private move journal."""
    if (source_claims.enabled() and record.get('status') in PENDING_RENAME_STATES
            and _changes_originals(record)):
        return source_claims.reserve(journal, rename_record_roots(record))
    return nullcontext()


def track_rename(path, record):
    """Register durable write-ahead evidence before source files can move."""
    status = record.get('status')
    journal = Path(path).resolve()
    directory = pending_directory()
    if status in PENDING_RENAME_STATES:
        from rename_files import durable_json

        directory.mkdir(parents=True, exist_ok=True)
        reference = _rename_reference(journal, record)
        with registry_transaction(directory / 'index'):
            for marker in _registration_markers(directory, journal, '.rename-pending'):
                if marker.is_file():
                    require(_same_rename_reference(load_json(marker), reference), '改名恢复登记与记录不一致：' + str(journal))
                else:
                    durable_json(marker, reference)
    elif status in COMPLETED_RENAME_STATES:
        try:
            # A recovered legacy batch may have a shared claim only.
            if source_claims.enabled() and _changes_originals(record):
                source_claims.release(journal)
            if not directory.is_dir():
                return
            with registry_transaction(directory / 'index'):
                for marker in _registration_markers(directory, journal, '.rename-pending'):
                    if marker.is_file() and _same_rename_reference(load_json(marker), _rename_reference(journal, record)):
                        marker.unlink()
        except (InputError, OSError, ValueError, KeyError, TypeError):
            # A complete journal remains authoritative if the marker is locked.
            pass


def register_rename_recovery(journal, record):
    # Legacy recovery can move a staged original without writing another
    # journal entry. Keep local evidence for retrying the shared release.
    if source_claims.enabled() and _changes_originals(record):
        with reserve_pending_rename(journal, record):
            track_rename(journal, record)


def require_no_registered_renames(workspace, roots, *, excluding=None):
    directory = pending_directory()
    if not directory.is_dir():
        return
    workspace = Path(workspace).resolve() if workspace is not None else None
    shared_cleanup = []
    with registry_transaction(directory / 'index'):
        for marker in directory.glob('*.rename-pending'):
            try:
                reference = _read_registered_marker(marker)
                if reference is _RETIRED:
                    continue
                marker_roots = [Path(root) for root in reference['roots']]
                require(marker_roots and all(root.is_absolute() for root in marker_roots), '登记中没有有效源目录')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise InputError('改名恢复登记无法核对，请恢复此记录后重试：' + str(marker)) from exc
            if not rename_roots_overlap(roots, marker_roots):
                continue
            journal = Path(reference['record'])
            if (journal.parent.name == excluding and workspace is not None
                    and location_key(journal.parent.parent.parent) == location_key(workspace)):
                continue
            message = f'原图目录有未完成的改名恢复，请从原工作区恢复批次 {journal.parent.name}。记录：{journal}'
            try:
                require(journal.is_absolute() and journal.name in ORIGINAL_FILE_JOURNALS and
                        marker.name == path_hash(journal) + '.rename-pending', '登记路径无法核对')
                record = load_json(journal)
                require(_same_rename_reference(reference, _rename_reference(journal, record)), '改名记录与登记不一致')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise InputError(message + '。记录暂无法核对，请恢复记录后继续。') from exc
            require(record.get('status') in COMPLETED_RENAME_STATES, message)
            if source_claims.enabled() and _changes_originals(record):
                shared_cleanup.append((marker, journal, reference))
            else:
                try:
                    marker.unlink()
                except OSError:
                    pass
    # Do not acquire the machine mutex while holding the private registry
    # lock. Check the journal again before removing a possibly renewed claim.
    for marker, journal, reference in shared_cleanup:
        def finished():
            current = load_json(journal)
            return (current.get('status') in COMPLETED_RENAME_STATES
                    and _same_rename_reference(reference, _rename_reference(journal, current)))

        if source_claims.release(journal, confirm=finished):
            with registry_transaction(directory / 'index'):
                try:
                    if marker.is_file() and finished():
                        marker.unlink()
                except OSError:
                    pass


def _lock_keys(path):
    # Both legacy formats must see an OS-locked owner for their own root spelling.
    keys = {path_hash(p) for p in windows_spellings(path)}
    keys.add(sha256(json.dumps(location_key(path)).encode('ascii')).hexdigest())
    return keys


def overlaps(directory, keys, ancestors, own):
    for marker in directory.glob('*.owner'):
        other = marker.stem
        if other in own:
            continue
        # A killed worker leaves a marker, but its OS lock is already free.
        with file_claim(marker.with_suffix('.lock')) as free:
            if free:
                marker.unlink()
                continue
        if other in keys or other in ancestors or keys.intersection(json.loads(marker.read_text(encoding='ascii'))):
            return True
    return False


@contextmanager
def transaction(root, *, required=True):
    # Desktop and CLI (including separate workspaces) must resolve aliases to
    # the same lock without adding private files to the user's source folder.
    canonical = local_input_path(root)
    directory = active_directory()
    directory.mkdir(parents=True, exist_ok=True)
    keys = _lock_keys(canonical)
    ancestors = {key for parent in canonical.parents for key in _lock_keys(parent)}
    own = getattr(_held, 'paths', None)
    if own is None:
        own = _held.paths = set()
    if keys.intersection(own):
        yield True
        return
    registry = directory / 'owners.json'
    markers = [directory / (key + '.owner') for key in sorted(keys)]
    with ExitStack() as lease:
        with registry_transaction(registry):
            claimed = (not overlaps(directory, keys, ancestors, own) and
                       all(lease.enter_context(file_claim(marker.with_suffix('.lock'))) for marker in markers))
            if claimed:
                evidence = json.dumps(sorted(ancestors))
                for marker in markers:
                    marker.write_text(evidence, encoding='ascii')
        if claimed:
            own.update(keys)
            try:
                yield True
            finally:
                own.difference_update(keys)
                with registry_transaction(registry):
                    for marker in markers:
                        marker.unlink(missing_ok=True)
        else:
            require(not required, '该原图目录正由另一个进程处理，请完成后刷新草稿再试')
            yield False
