"""Explorer drop previews. Only confirmed external additions create working copies."""
from __future__ import annotations

from pathlib import Path
import re
import uuid

from image_zip import PHOTO_EXT, load_json, require, sha256
from pipeline_v32 import copy_verified
from rename_files import durable_json
from session_v3 import BASIC_COLORS, check_file, identity, natural, path_key, scan_photo


def _inputs(values, workspace):
    require(isinstance(values, list) and values, '请拖入本地图片文件夹或图片')
    result = {}
    for value in values:
        require(isinstance(value, str) and Path(value).is_absolute(), '请提供本地完整路径')
        path = Path(value).resolve(strict=True)
        require(not workspace.is_relative_to(path), '请选择商品图片目录，不能包含工作流自身')
        require(path.is_dir() or path.is_file() and path.suffix.lower() in PHOTO_EXT, '不支持此拖入项目：' + path.name)
        result[path_key(path)] = path
    return list(result.values())


def _photos(inputs):
    found = {}
    for item in inputs:
        if item.is_dir():
            for path in item.rglob('*'):
                if path.is_file() and path.suffix.lower() in PHOTO_EXT:
                    require(path.resolve().is_relative_to(item), '图片链接指向所拖目录之外：' + str(path))
                    found[path_key(path)] = path
        else:
            found[path_key(item)] = item
    return sorted(found.values(), key=lambda p: natural(str(p)))


def _check_recorded(state, sessions):
    allowed = sessions.allowed(state)
    for row in state['files']:
        check_file(row, allowed)


def _deferred_count(photos, state):
    recorded = [source for row in state['files'] for source in (row, row.get('drop_origin')) if source]
    paths = {path_key(row['source_path']) for row in recorded}
    identities = {tuple(row['file_id']) for row in recorded}
    # Recovery may have moved a registered image without updating the draft path.
    return sum(path_key(path) not in paths and tuple(identity(path)) not in identities for path in photos)


def _additions(paths, state, sessions, copy_to, *, new_copies=False):
    root = Path(state['root'])
    by_path, by_identity = {}, {}
    reserved = {p.name.casefold() for p in root.iterdir()} if root.exists() else set()
    reserved.update(p.name.casefold() for p in paths if p.is_relative_to(root))
    for row in state['files']:
        for item in (row, row.get('drop_origin')):
            if item:
                by_path[path_key(item['source_path'])] = item
                by_identity[tuple(item['file_id'])] = item
        reserved.add(Path(row['source_path']).name.casefold())
    data = sessions.catalog(state.get('catalog_version'))
    product_colors = list(data['products'].get(state.get('product', ''), {}).get('colors', {}))
    known = list(dict.fromkeys(product_colors + state.get('extra_colors', []) + [f['color'] for f in state['files'] if f['color']]
                                + [c for c, _ in BASIC_COLORS] + data['all_colors']))
    hints = sessions.hints()
    result, duplicates, conflicts = [], 0, []
    for path in paths:
        uid = tuple(identity(path))
        old = by_path.get(path_key(path))
        if old:
            require(uid == tuple(old['file_id']) and path.stat().st_size == old['size'] and sha256(path) == old['sha256'],
                    '原图片缺失或已被替换：' + str(path))
            duplicates += 1
            continue
        if uid in by_identity:
            # Registered external originals and their copies have separate identities.
            # A second path to the very same inode must not become a second rename target.
            require(path_key(path) == path_key(by_identity[uid]['source_path']), '多条路径指向同一文件：' + str(path))
        local = not new_copies and path.is_relative_to(root)
        row = scan_photo(path, root if local else path.parent, known)
        hint = sessions.color_hint(path, row['sha256'], hints)
        if hint:
            row['color'] = hint['color']
        destination = path
        if not local:
            suffix_number, name = 2, path.name
            while name.casefold() in reserved:
                name = path.stem + '-' + str(suffix_number) + path.suffix
                suffix_number += 1
            reserved.add(name.casefold())
            destination = copy_to / name
            if name != path.name:
                conflicts.append({'source': str(path), 'name': name})
        by_identity[uid] = row
        result.append(dict(row, destination=str(destination), copy=not local))
    sessions.normalize_added_colors(state, result)
    return result, duplicates, conflicts


def _plan_file(sessions, preview_id):
    require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '无效拖入预览')
    return sessions.workspace / 'drop-previews-v34' / (preview_id + '.json')


def _paths_for_copy(sessions, plan):
    root, token = Path(plan['root']), plan['preview_id']
    final = Path(plan['copy_to'])
    if plan.get('new_copies'):
        require(final == root and final.parent == sessions.workspace / 'drop-imports-v34' and final.name.endswith(token[:10]),
                '副本目录记录不匹配')
    else:
        require(final == root / ('补图-' + token[:10]), '补图目录记录不匹配')
    require(final.resolve() == final and root.resolve() == root, '补图目录指向其他位置')
    stage = (final.parent if plan.get('new_copies') else root.parent) / ('.glassbox-drop-' + token)
    require(stage.resolve() == stage, '临时补图目录指向其他位置')
    return stage, final


def _clear_empty_stage(stage):
    if stage.is_symlink():
        return False
    if not stage.exists():
        return True
    if not stage.is_dir() or any(stage.iterdir()):
        return False
    stage.rmdir()
    return True


def _clean_copy(directory, plan, *, keep=False, stage_file_id=None):
    if not directory.exists():
        return
    error = '补图目录归属无法确认：' + str(directory)
    require(directory.is_dir() and not directory.is_symlink(), error)
    marker = None
    if stage_file_id is None:
        marker = directory / '.glassbox-drop'
        require(marker.is_file() and not marker.is_symlink() and marker.read_text() == plan['preview_id'], error)
    else:
        require(identity(directory) == stage_file_id, error)
    if not keep:
        allowed = {Path(row['destination']).name: row for row in plan['rows'] if row['copy']}
        copied = [path for path in directory.iterdir() if path != marker]
        for path in copied:
            # A killed copy can leave one private .partial file before its rename.
            partial = path.name.endswith('.partial') and path.name[:-8] in allowed
            require(path.is_file() and not path.is_symlink() and (partial or path.name in allowed and
                    sha256(path) == allowed[path.name]['sha256']), '补图临时内容已改变，请检查：' + str(path))
        for path in copied:
            path.unlink()
    if marker is not None:
        marker.unlink()
    if not keep:
        directory.rmdir()


def recover_pending(sessions, state):
    pending = sessions.file(state['session_id']).parent / 'drop-pending.json'
    if not pending.exists():
        return
    journal = load_json(pending)
    plan = load_json(_plan_file(sessions, journal['preview_id']))
    require(plan['preview_id'] == journal['preview_id'] and plan['session_id'] == state['session_id']
            and plan['root'] == state['root'], '补图恢复记录不匹配')
    stage, final = _paths_for_copy(sessions, plan)
    committed = plan['preview_id'] in state.get('drop_receipts', [])
    if 'stage_file_id' not in journal:
        # Older versions may exit between creating the exact stage directory and writing its marker.
        if not _clear_empty_stage(stage):
            _clean_copy(stage, plan)
        if not committed or (final / '.glassbox-drop').exists():
            _clean_copy(final, plan, keep=committed)
    elif journal['stage_file_id'] is None:
        # Nothing can have been copied or published before the stage identity was recorded.
        require(not final.exists() and _clear_empty_stage(stage), '补图目录归属无法确认：' + str(stage))
    else:
        stage_file_id = journal['stage_file_id']
        _clean_copy(stage, plan, stage_file_id=stage_file_id)
        _clean_copy(final, plan, keep=committed, stage_file_id=stage_file_id)
    pending.unlink()


class Drops:
    def __init__(self, sessions, *, pending_job=None):
        self.sessions = sessions
        self.pending_job = pending_job or sessions.has_unfinished_batch

    def preview(self, paths, session_id=None):
        s = self.sessions
        with s.lock:
            require(not s.busy, '请等待当前任务完成')
            inputs = _inputs(paths, s.workspace)
            token = uuid.uuid4().hex
            plan = dict(preview_id=token, paths=list(map(str, inputs)), session_id=session_id, root=None,
                        added_count=0, copy_count=0, duplicates=0, collision_count=0, conflicts=[], copy_to=None)
            if not session_id and len(inputs) >= 2 and all(p.is_dir() for p in inputs):
                return {**plan, 'kind': 'merge'}
            folder = inputs[0] if not session_id and len(inputs) == 1 and inputs[0].is_dir() else None
            recent = s.find_folder(folder) if folder else None
            photos = _photos(inputs)
            require(photos or recent, '拖入范围没有可识别的图片文件')
            if folder:
                plan.update(kind='resume' if recent else 'open', root=str(folder), recent=recent,
                            session_id=uuid.uuid4().hex, added_count=len(photos))
            elif not session_id and all(p.is_file() and p.parent == inputs[0].parent for p in inputs):
                plan.update(kind='select', root=str(inputs[0].parent), session_id='sel-' + uuid.uuid4().hex,
                            added_count=len(photos))
            else:
                if session_id:
                    state = s.load(session_id)
                    require(not self.pending_job(session_id), '请先恢复或完成旧批次，再补入图片')
                    root = Path(state['root'])
                    _check_recorded(state, s)
                    copy_to = root / ('补图-' + token[:10])
                    plan.update(kind='append', revision=state['revision'])
                    # The generated batch directory must not be included recursively in the dragged source.
                    require(not any(p.is_dir() and root != p and root.is_relative_to(p) for p in inputs),
                            '拖入范围包含当前原图目录，请只拖需要补充的文件夹')
                else:
                    root = s.workspace / 'drop-imports-v34' / (photos[0].parent.name + '-' + token[:10])
                    copy_to = root
                    state = {'root': str(root), 'files': [], 'product': ''}
                    plan.update(kind='select', session_id=uuid.uuid4().hex, new_copies=True)
                rows, duplicates, conflicts = _additions(photos, state, s, copy_to, new_copies=plan.get('new_copies', False))
                ncopy = sum(row['copy'] for row in rows)
                plan.update(root=str(root), rows=rows, added_count=len(rows), copy_count=ncopy,
                            duplicates=duplicates, collision_count=len(conflicts), conflicts=conflicts,
                            copy_to=str(copy_to) if ncopy else None)
            plan['inventory'] = list(map(str, photos))
            file = _plan_file(s, token)
            file.parent.mkdir(parents=True, exist_ok=True)
            durable_json(file, plan)
            return {k: v for k, v in plan.items() if k not in {'inventory', 'rows', 'revision'}}

    def apply(self, preview_id, choice=None):
        s = self.sessions
        with s.lock:
            require(not s.busy, '请等待当前任务完成')
            plan = load_json(_plan_file(s, preview_id))
            kind, sid = plan['kind'], plan['session_id']
            if kind == 'resume':
                require(choice in {'new', 'resume'}, '请选择继续上次排图或重新按文件名排')
                if choice == 'resume':
                    state = s.load(plan['recent']['session_id'])
                    if self.pending_job(state['session_id']):
                        photos = _photos(_inputs(plan['paths'], s.workspace))
                        return dict(session=state, added_count=0, duplicates=0,
                                    deferred_count=_deferred_count(photos, state))
                    # Resume may be the first visit since new photos were placed in this folder.
                    increment = self.preview(plan['paths'], state['session_id'])
                    return self.apply(increment['preview_id'])
            state = s.load(sid) if s.file(sid).exists() else None
            if state and (kind != 'append' or preview_id in state.get('drop_receipts', [])):
                return dict(session=s.present_product(state), added_count=plan['added_count'], duplicates=plan['duplicates'])
            if plan.get('new_copies') and not state:
                recover_pending(s, {'session_id': sid, 'root': plan['root']})
            inputs = _inputs(plan['paths'], s.workspace)
            photos = _photos(inputs)
            require(list(map(str, photos)) == plan['inventory'], '拖入目录内容已变化，请重新拖入')
            root = Path(plan['root'])
            if kind == 'append' or plan.get('new_copies'):
                if state:
                    require(state['revision'] == plan['revision'], '排图已变化，请重新拖入')
                    require(not self.pending_job(sid), '请先恢复或完成旧批次，再补入图片')
                    s.require_color_editable(state)
                    _check_recorded(state, s)
                state = self._commit(plan, state)
            else:
                state = s.open_root(root, paths=photos if kind == 'select' else None, session_id=sid)
            return dict(session=s.present_product(state), added_count=plan['added_count'], duplicates=plan['duplicates'])

    def _commit(self, plan, state):
        s, sid = self.sessions, plan['session_id']
        rows = plan['rows']
        if not rows:
            return state
        root = Path(plan['root'])
        allowed = [Path(p) if Path(p).is_dir() else Path(p).parent for p in plan['paths']]
        for row in rows:
            check_file(row, allowed)
        pending = s.file(sid).parent / 'drop-pending.json'
        copied = plan['copy_count'] > 0
        if copied:
            stage, final = _paths_for_copy(s, plan)
            final.parent.mkdir(parents=True, exist_ok=True)
            require(not stage.exists() and not final.exists(), '本批补图目录已被占用，请重新拖入')
            pending.parent.mkdir(parents=True, exist_ok=True)
            journal = {'preview_id': plan['preview_id'], 'stage_file_id': None}
            durable_json(pending, journal)
        try:
            if copied:
                stage.mkdir()
                # The directory keeps its identity after publication via rename.
                journal['stage_file_id'] = identity(stage)
                durable_json(pending, journal)
                for row in rows:
                    if row['copy']:
                        copy_verified(row['source_path'], stage / Path(row['destination']).name, row)
                stage.rename(final)
            added = []
            for source_row in rows:
                row = dict(source_row)
                destination, was_copied = Path(row.pop('destination')), row.pop('copy')
                if was_copied:
                    row['drop_origin'] = {k: row[k] for k in ('source_path', 'size', 'sha256', 'file_id')}
                    row.update(source_path=str(destination), file_id=identity(destination),
                               origin_relative=destination.relative_to(root).as_posix())
                added.append(row)
            if not state:
                # Attach provenance on the first durable state write, also on an abrupt process exit.
                initial_rows = {path_key(row['source_path']): row for row in added}
                state = s.open_root(root, session_id=sid, initial_rows=initial_rows, receipt=plan['preview_id'])
            else:
                state['files'].extend(added)
                state['revision'] += 1
                state.setdefault('drop_receipts', []).append(plan['preview_id'])
                s.persist(state)
        finally:
            if copied:
                saved = load_json(s.file(sid)) if s.file(sid).exists() else {'session_id': sid, 'root': str(root)}
                recover_pending(s, saved)
        return state
