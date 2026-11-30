"""Reattach a draft to the exact originals moved by another committed batch."""

from collections import defaultdict
from pathlib import Path
import re
from stat import S_ISREG

from image_zip import load_json
from session_v3 import check_file


def _stat_matches(path, row):
    try:
        info = path.stat()
    except OSError:
        return False
    return (S_ISREG(info.st_mode) and [info.st_dev, info.st_ino] == row['file_id']
            and info.st_size == row['size'])


def _fingerprint(row):
    return tuple(row['file_id']), row['size'], row['sha256']


def _committed_records(workspace, root, session_id):
    for path in (workspace / 'tasks').glob('v3-*/organize-record.json'):
        if not re.fullmatch(r'v3-[0-9a-f]{24}', path.parent.name):
            continue
        try:
            record = load_json(path)
            owner = Path(record['root'])
            if not owner.is_absolute() or not (root.is_relative_to(owner) or owner.is_relative_to(root)):
                continue
            task = load_json(path.with_name('task.json'))
            if (task['task_id'] != path.parent.name or task['session_id'] != record['session_id']
                    or task['session_id'] == session_id or Path(task['root']) != owner
                    or record['format'] != 'glassbox-organize-record' or record['format_version'] != 3
                    or record['status'] not in {'applied', 'undone', 'names-undone'}):
                continue
            yield owner, record
            if record['status'] == 'names-undone':
                undo = load_json(path.with_name('name-undo-v31.json'))
                if (undo['status'] == 'undone' and undo['session_id'] == task['session_id']
                        and undo.get('job_id', task['task_id']) == task['task_id']):
                    yield owner, undo
        except (OSError, ValueError, KeyError, TypeError):
            # Unavailable records cannot prove a move. The usual file check still applies.
            continue


def _move_index(sessions, state, root, fingerprints):
    links, archive_roots = defaultdict(set), set()
    for owner, record in _committed_records(sessions.workspace, root, state['session_id']):
        try:
            boundaries = [Path(value) for value in record['allowed_roots']]
            for entry in record['entries']:
                fingerprint = _fingerprint(entry)
                if fingerprint not in fingerprints:
                    continue
                old, new = Path(entry['old']), Path(entry['new'])
                if not all(path.is_absolute() and any(path.is_relative_to(base) for base in boundaries)
                           for path in (old, new)):
                    continue
                links[fingerprint, old].add(new)
                links[fingerprint, new].add(old)
            if owner == root:
                archive_roots.update(base for base in boundaries if base != root)
        except (KeyError, TypeError, ValueError):
            continue
    return links, archive_roots


def _verified_replacement(row, links, allowed):
    fingerprint = _fingerprint(row)
    source = Path(row['source_path'])
    pending, visited, matches = [source], {source}, []
    while pending:
        current = pending.pop()
        for path in links.get((fingerprint, current), frozenset()) - visited:
            visited.add(path)
            pending.append(path)
            try:
                if _stat_matches(path, row) and path.resolve() == path:
                    check_file({**row, 'source_path': str(path)}, allowed)
                    matches.append(path)
            except (OSError, ValueError):
                continue
    return matches[0] if len(matches) == 1 else None


def rebind_shared_paths(sessions, state):
    """Use completed move records under the owning source lock, preserving layout and membership."""
    missing = [row for row in state['files'] if not _stat_matches(Path(row['source_path']), row)]
    if not missing or state['session_id'] in sessions.busy or sessions.has_unfinished_batch(state['session_id']):
        return False
    root = Path(state['root'])
    try:
        allowed = sessions.allowed(state)
        sessions.require_recovered_sources(allowed)
    except (OSError, ValueError):
        return False
    links, candidates = _move_index(sessions, state, root, {_fingerprint(row) for row in missing})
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
        path = _verified_replacement(row, links, recognized)
        if path is not None:
            row['source_path'] = str(path)
            changed = True
            for archive in new_archives:
                if path.is_relative_to(archive) and str(archive) not in state['archive_roots']:
                    state['archive_roots'].append(str(archive))
    return changed
