"""Reattach a draft to the exact originals moved by another committed batch."""

from collections import defaultdict
from pathlib import Path
import re
from stat import S_ISREG

from image_zip import PHOTO_EXT, InputError, _relative_source_path, load_json, require
from path_identity import in_named_tree, in_namespace_of
from session_v3 import archive_directory, check_file, recorded_archive_root


def _matches_current_path(path, row):
    try:
        info = path.stat()
        return (S_ISREG(info.st_mode) and [info.st_dev, info.st_ino] == row['file_id']
                and info.st_size == row['size'] and str(path.resolve()) == str(path))
    except OSError:
        return False


def _fingerprint(row):
    return tuple(row['file_id']), row['size'], row['sha256']


def _committed_records(workspace, root):
    for path in (workspace / 'tasks').glob('v3-*/organize-record.json'):
        if not re.fullmatch(r'v3-[0-9a-f]{24}', path.parent.name):
            continue
        try:
            record = load_json(path)
            owner = Path(record['root'])
            if not owner.is_absolute():
                continue
            related = in_named_tree(root, owner) or in_named_tree(owner, root)
            if not related:
                archive_owner = _parent_archive_path(root, owner)
                # An archive draft can also observe an exact rename approved by a child draft.
                shared_root = root if _parent_archive_path(owner, root) else None
                if not archive_owner and shared_root is None:
                    continue
            task = load_json(path.with_name('task.json'))
            recorded_archive_root(record, path.parent)
            if (task['task_id'] != path.parent.name or task['session_id'] != record['session_id']
                    or Path(task['root']) != owner
                    or record['format'] != 'glassbox-organize-record' or record['format_version'] != 3
                    or record['status'] not in {'applied', 'undone', 'names-undone'}):
                continue
            if not related:
                entries = _confirmed_archive_moves(path, owner, record,
                                                   archive_owner=archive_owner, shared_root=shared_root)
                if not entries:
                    continue
                record = {**record, 'entries': entries}
            yield owner, record
            if record['status'] == 'names-undone':
                undo = load_json(path.with_name('name-undo-v31.json'))
                if (undo['status'] == 'undone' and undo['session_id'] == task['session_id']
                        and undo.get('job_id', task['task_id']) == task['task_id']):
                    if not related:
                        undo = {**undo, 'entries': _confirmed_archive_undo(owner, record['entries'], undo['entries'])}
                    yield owner, undo
        except (OSError, ValueError, KeyError, TypeError):
            # Unavailable records cannot prove a move. The usual file check still applies.
            continue
    for path in (workspace / 'tasks').glob('*/rename-record.json'):
        if not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{8}', path.parent.name):
            continue
        try:
            committed = _legacy_rename_record(path, root)
            if committed is not None:
                yield committed
        except (OSError, ValueError, KeyError, TypeError):
            continue
    for path in (workspace / 'prep-tasks-v33').glob('prep-*/rename-record.json'):
        if not re.fullmatch(r'prep-[0-9a-f]{24}', path.parent.name):
            continue
        try:
            record = load_json(path)
            if (record['format'] != 'glassbox-suffix-record' or record['format_version'] != 3
                    or record['status'] not in {'applied', 'undone'}):
                continue
            task = load_json(path.with_name('task.json'))
            plan = load_json(path.with_name('plan.json'))
            owner = Path(plan['destination'])
            if (plan['mode'] != 'suffix' or task['mode'] != 'suffix'
                    or plan['task_id'] != task['task_id'] or task['task_id'] != path.parent.name
                    or record.get('task_id', path.parent.name) != path.parent.name
                    or task['destination'] != str(owner) or not owner.is_absolute()
                    or plan['sources'] != record['allowed_roots'] or plan['sources'] != [str(owner)]):
                continue
            if not (in_named_tree(root, owner) or in_named_tree(owner, root) or _parent_archive_path(root, owner)):
                continue
            recorded = [(entry['old'], entry['new'], _fingerprint(entry)) for entry in record['entries']]
            expected = [(row['source'], row['destination'], _fingerprint(row)) for row in plan['rows']]
            if recorded == expected:
                yield owner, {**record, 'created_at': record.get('created_at') or task.get('created_at')}
        except (OSError, ValueError, KeyError, TypeError):
            continue


def _confirmed_archive_moves(path, owner, record, *, archive_owner, shared_root):
    """Check recorded moves in an archive beyond the original draft directory."""
    plan = load_json(path.with_name('plan-v3.json'))
    if (plan['job_id'] != path.parent.name or plan['session_id'] != record['session_id']
            or Path(plan['root']) != owner or plan['allowed_roots'] != record['allowed_roots']):
        return []
    entries = record['entries']
    approved = [(row['id'], row['old'], row['new'], _fingerprint(row)) for row in plan['entries']]
    if approved != [(row['id'], row['old'], row['new'], _fingerprint(row)) for row in entries]:
        return []
    archive_parent = archive_directory(owner)
    further_archive = archive_parent / path.parent.name
    can_archive = archive_owner and plan['operation'] == 'organize' and Path(plan['archive_root']) == further_archive
    shared = {}
    exact = set()
    if (shared_root is not None and plan['operation'] == 'rename-only' and plan['action'] == 'organize'
            and plan['before']['session_id'] == record['session_id'] and Path(plan['before']['root']) == owner):
        shared = plan.get('shared_rename_targets', {})
        require(isinstance(shared, dict), '归档改名记录与本批确认不一致')
        exact = set(record['allowed_roots'])
    before = {row['id']: row for row in plan['before']['files']}
    prior_archives = [Path(value) for value in plan['before']['archive_roots'] if Path(value).parent == archive_parent]
    moves = []
    for row in entries:
        old, new = Path(row['old']), Path(row['new'])
        prior = before.get(row['id'])
        if not prior or prior['source_path'] != row['old'] or _fingerprint(prior) != _fingerprint(row):
            continue
        shared_rename = (shared_root is not None and shared.get(row['id']) == row['new']
                         and row['old'] in exact and row['new'] in exact
                         and in_named_tree(old, shared_root) and old.suffix == new.suffix)
        inside_owner = archive_owner and any(old.is_relative_to(base) for base in [owner, *prior_archives])
        if old.parent == new.parent and (inside_owner or shared_rename):
            moves.append(row)
        elif can_archive and old.is_relative_to(owner):
            origin = _original_path(owner, prior)
            if origin is not None and new == further_archive / origin.relative_to(owner).parent / old.name:
                moves.append(row)
    return moves


def _confirmed_archive_undo(owner, approved, entries):
    """An undo can restore the filename in a later archive of the same photo."""
    by_id = {row['id']: row for row in approved}
    moves = []
    for row in entries:
        prior = by_id.get(row['id'])
        old, new = Path(row['old']), Path(row['new'])
        if (prior and _fingerprint(row) == _fingerprint(prior)
                and old.parent == new.parent and old.name != new.name
                and old.name == Path(prior['new']).name and new.name == Path(prior['old']).name
                and (old.is_relative_to(owner) or _parent_archive_path(owner, old))):
            moves.append(row)
    return moves


def _legacy_rename_record(path, root):
    record = load_json(path)
    if (record['format'] != 'glassbox-rename-record' or record['format_version'] != 1
            or record['status'] not in {'applied', 'undone'}):
        return None
    owner = Path(record['root'])
    related = in_named_tree(root, owner) or in_named_tree(owner, root)
    if not owner.is_absolute() or not (related or _parent_archive_path(root, owner, include_container=True)):
        return None
    task = load_json(path.with_name('task.json'))
    if (task['task_id'] != path.parent.name or record.get('task_id', path.parent.name) != path.parent.name
            or Path(task['root']) != owner
            or task['output'] != str(path.parent)
            or task.get('rename_record', str(path)) != str(path)):
        return None
    order = load_json(path.with_name('input-order.json'))
    if (order['format'] != 'glassbox-image-order' or order['format_version'] != 2
            or order['kind'] != 'confirmed' or order['folder_name'] != owner.name
            or order['operation'] not in {'rename-only', 'order-and-rename'}):
        return None
    approved = [(item['source'], item['target']) for item in order['renames']]
    if not approved or approved != [(item['old'], item['new']) for item in record['entries']]:
        return None
    inventory = {item['path']: (item['size'], item['sha256']) for item in order['files']}
    require(len(inventory) == len(order['files']), '旧确认清单包含重复图片')
    entries = []
    for item in record['entries']:
        old = _relative_source_path(owner, item['old'])
        new = _relative_source_path(owner, item['new'])
        require(old.parent == new.parent and old.suffix == new.suffix and old.suffix.lower() in PHOTO_EXT
                and isinstance(item['file_id'], list) and len(item['file_id']) == 2
                and all(type(value) is int for value in item['file_id'])
                and type(item['size']) is int and item['size'] >= 0
                and re.fullmatch(r'[0-9a-f]{64}', item['sha256'])
                and inventory[item['old']] == (item['size'], item['sha256']), '旧改名记录与确认清单不一致')
        # The old page can open the entire archive container. Only its batch
        # entries are candidates for a draft outside that directory.
        if related or _parent_archive_path(root, old):
            entries.append({**item, 'old': str(old), 'new': str(new)})
    return owner, {**record, 'allowed_roots': [str(owner)], 'entries': entries}


def _parent_archive_path(root, path, *, include_container=False):
    path = in_namespace_of(path, root)
    for ancestor in (root, *root.parents):
        if not ancestor.name:
            continue
        archive = archive_directory(ancestor)
        if path.is_relative_to(archive):
            parts = path.relative_to(archive).parts
            # A draft opened at the batch folder can archive into its own
            # sibling, inside this same archive tree.
            while parts and re.fullmatch(r'v3-[0-9a-f]{24}-未选用图片', parts[0]):
                parts = parts[1:]
            if not parts and include_container:
                return True
            if parts and re.fullmatch(r'v3-[0-9a-f]{24}', parts[0]):
                return True
    return False


def require_latest_rename(workspace, root, job_id, started, entries, *, names_only=True):
    """Reject undo of an original changed by a later applied batch."""
    if workspace is None or not started:
        return

    def changes_file(row):
        if names_only:
            return Path(row['old']).name != Path(row['new']).name
        return row['old'] != row['new']

    affected = {_fingerprint(row) for row in entries if changes_file(row)}
    if not affected:
        return
    for _, record in _committed_records(workspace, root):
        other = record.get('job_id') or record.get('task_id')
        later = record.get('created_at')
        if (other == job_id or record['status'] != 'applied' or not isinstance(later, str) or later <= started
                or not isinstance(record.get('entries'), list)):
            continue
        for row in record['entries']:
            try:
                tracked = _fingerprint(row) in affected and changes_file(row)
            except (KeyError, TypeError, ValueError):
                continue
            if tracked:
                raise InputError(f"图片已有后续移动或改名，请先撤销较新批次：{other or row['new']}")


def _move_index(sessions, root, fingerprints):
    links, archive_roots = defaultdict(set), set()
    for owner, record in _committed_records(sessions.workspace, root):
        try:
            owner = in_namespace_of(owner, root)
            boundaries = [in_namespace_of(value, root) for value in record['allowed_roots']]
            for entry in record['entries']:
                fingerprint = _fingerprint(entry)
                if fingerprint not in fingerprints:
                    continue
                old, new = (in_namespace_of(entry[field], root) for field in ('old', 'new'))
                if not all(path.is_absolute() and any(path.is_relative_to(base) for base in boundaries)
                           for path in (old, new)):
                    continue
                # Windows Path equality is case-insensitive, but an executed
                # case-only move has two different names in the history.
                links[fingerprint, str(old)].add(str(new))
                links[fingerprint, str(new)].add(str(old))
            if owner == root and record.get('format') == 'glassbox-organize-record':
                archive_roots.update(base for base in boundaries if base != root)
        except (KeyError, TypeError, ValueError):
            continue
    return links, archive_roots


def _reachable(source, fingerprint, links):
    pending, visited = [str(source)], {str(source)}
    while pending:
        current = pending.pop()
        for path in links.get((fingerprint, current), frozenset()) - visited:
            visited.add(path)
            pending.append(path)
            yield Path(path)


def _original_path(root, row):
    relative = Path(row.get('origin_relative') or '')
    if relative.parts and not relative.anchor and '..' not in relative.parts:
        return root / relative
    return None


def _verified_replacement(row, links, allowed, root):
    source = Path(row['source_path'])
    fingerprint = _fingerprint(row)
    matches = []
    original = _original_path(root, row)
    exact_archives = set(_reachable(original, fingerprint, links)) if original is not None else set()
    for path in _reachable(source, fingerprint, links):
        try:
            if not _matches_current_path(path, row):
                continue
            # An ancestor's verified archive grants this exact file as a
            # recovery candidate, never access to the folder around it.
            bound = {path} if path in exact_archives and _parent_archive_path(root, path) else allowed
            check_file({**row, 'source_path': str(path)}, bound)
            matches.append(path)
        except (OSError, ValueError):
            continue
    return matches[0] if len(matches) == 1 else None


def rebind_shared_paths(sessions, state):
    """Use completed move records under the owning source lock, preserving layout and membership."""
    missing = [row for row in state['files'] if not _matches_current_path(Path(row['source_path']), row)]
    if not missing or state['session_id'] in sessions.busy or sessions.has_unfinished_batch(state['session_id']):
        return False
    root = Path(state['root'])
    try:
        allowed = sessions.allowed(state)
        sessions.require_recovered_sources(allowed)
    except (OSError, ValueError):
        return False
    links, candidates = _move_index(sessions, root, {_fingerprint(row) for row in missing})
    recognized = set(allowed)
    for archive in candidates - recognized:
        try:
            if archive.resolve() == archive:
                recognized.update(sessions.allowed({**state, 'archive_roots': [str(archive)]}))
        except (OSError, ValueError):
            continue
    new_archives = sorted(recognized - set(allowed))
    changed = False
    for row in missing:
        path = _verified_replacement(row, links, recognized, root)
        if path is not None:
            row['source_path'] = str(path)
            changed = True
            for archive in new_archives:
                if path.is_relative_to(archive) and str(archive) not in state['archive_roots']:
                    state['archive_roots'].append(str(archive))
    return changed


def shared_archive_files(sessions, state, allowed):
    """Grant only registered originals traceable to an ancestor's archive."""
    root = Path(state['root'])
    rows = [row for row in state['files'] if not any(Path(row['source_path']).is_relative_to(base) for base in allowed)]
    if not rows:
        return []
    links, _ = _move_index(sessions, root, {_fingerprint(row) for row in rows})
    granted = []
    for row in rows:
        path = Path(row['source_path'])
        original = _original_path(root, row)
        if original is None or not _parent_archive_path(root, path) or path.resolve() != path:
            continue
        if path in _reachable(original, _fingerprint(row), links):
            granted.append(path)
    return granted
