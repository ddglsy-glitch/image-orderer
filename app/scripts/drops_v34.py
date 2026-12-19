"""Explorer drop previews. Only confirmed external additions create working copies."""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
import hashlib
from os import fstat, name as os_name
from pathlib import Path
import re
from stat import S_ISDIR, S_ISREG
from time import sleep
import uuid

from archive_stage import partial_file_identity
from image_zip import InputError, PHOTO_EXT, confirmed_preview, load_json, require, sha256
from path_identity import in_named_tree, inside_any, local_input_path, location_key, named_path, same_named_location
from picture_move import hold_directory, open_stable_reader, remove_empty_directory_verified, remove_file_verified
from pipeline_v32 import copy_temporary_name, copy_verified
from rename_files import durable_json
from root_journal import track_drop
from session_v3 import (BASIC_COLORS, available_copy_name, check_file, draft_root_id, generated_component,
                        hold_draft_root, identity, natural, path_key, read_draft_record, scan_photo)
from source_scan import recursive_files
from task_journal import rename_roots_overlap


def _add_path(found, path):
    previous = found.setdefault(path_key(path), path)
    require(str(previous) == str(path) or same_named_location(previous, path), f'无法区分两个拖入路径，请修改名称后重新拖入：{previous}、{path}')


def _inputs(values, workspace):
    require(isinstance(values, list) and values, '请拖入本地图片文件夹或图片')
    result = {}
    for value in values:
        require(isinstance(value, str) and Path(value).is_absolute(), '请提供本地完整路径')
        supplied = Path(value)
        path = local_input_path(supplied, strict=True)
        if path.is_file():
            # Keep the Explorer entry as the working file, including its link name.
            # Following a leaf link here can register its target for a later rename.
            selected = local_input_path(supplied.parent, strict=True) / supplied.name
            require(in_named_tree(path, selected.parent), '图片链接指向所选图片目录之外：' + str(selected))
            path = selected
        require(not path.is_dir() or not inside_any(workspace, [path]), '请选择商品图片目录，不能包含工作流自身')
        require(path.is_dir() or path.is_file() and path.suffix.lower() in PHOTO_EXT, '不支持此拖入项目：' + path.name)
        _add_path(result, path)
    return list(result.values())


def _photos(inputs):
    found = {}
    for item in inputs:
        if item.is_dir():
            for path in recursive_files(item, PHOTO_EXT):
                require(local_input_path(path).is_relative_to(item), '图片链接指向所拖目录之外：' + str(path))
                _add_path(found, path)
        else:
            _add_path(found, item)
    return sorted(found.values(), key=lambda p: natural(str(p)))


def _check_recorded(state, sessions):
    allowed = sessions.allowed(state)
    for row in state['files']:
        check_file(row, allowed)


def _registered_sources(state):
    root = Path(state['root'])
    files = state['files']
    # A copied external original still counts as a source. A local origin
    # that has been renamed or archived is only provenance; its old name
    # is available for a different image.
    external = [origin for row in files if (origin := row.get('drop_origin'))
                and not in_named_tree(origin['source_path'], root)]
    return external + files


def _deferred_count(photos, state):
    recorded = _registered_sources(state)
    paths = {path_key(row['source_path']) for row in recorded}
    identities = {tuple(row['file_id']) for row in recorded}
    # Recovery may have moved a registered image without updating the draft path.
    return sum(path_key(path) not in paths and tuple(identity(path)) not in identities for path in photos)


def _source_snapshot(path, source):
    return dict(source_path=str(path), file_id=source['file_id'], size=source['size'], sha256=source['sha256'])


def _missing_path(path):
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def _opening_snapshot(photos):
    files = []
    for path in photos:
        before = path.stat()
        digest = sha256(path)
        after = path.stat()
        require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
                '图片在读取期间变化，请重新拖入：' + path.name)
        files.append(dict(source_path=str(path), file_id=[after.st_dev, after.st_ino],
                          size=after.st_size, sha256=digest))
    return files


def _skipped_external_sources(plan, photos, state):
    if 'skipped_sources' in plan:
        return plan['skipped_sources']
    if not plan['duplicates']:
        return []
    # Older previews recorded every scanned path and verified duplicates against
    # their registered source. Recover the omitted records from the same draft revision.
    added = {path_key(row['source_path']) for row in plan['rows']}
    skipped = [path for path in photos if path_key(path) not in added]
    recorded = {path_key(row['source_path']): row for row in _registered_sources(state)} if state else {}
    require(len(skipped) == plan['duplicates'] and all(path_key(path) in recorded for path in skipped),
            '旧拖入预览的重复图片无法核验，请重新拖入')
    root = Path(plan['root'])
    return [_source_snapshot(path, recorded[path_key(path)]) for path in skipped if not in_named_tree(path, root)]


def _verify_skipped_sources(rows, allowed):
    for row in rows:
        try:
            check_file(row, allowed)
            if previous := row.get('previous_path'):
                require(_missing_path(Path(previous)), '原路径已重新出现')
        except (InputError, OSError) as exc:
            raise InputError('已跳过的外部原图缺失或已改动，请重新拖入：' + row['source_path']) from exc


def _additions(paths, state, sessions, copy_to, *, new_copies=False):
    root = Path(state['root'])
    recorded = _registered_sources(state)
    by_path = {path_key(row['source_path']): row for row in recorded}
    by_identity = {tuple(row['file_id']): row for row in recorded}
    reserved = {p.name.casefold() for p in root.iterdir()} if root.exists() else set()
    reserved.update(p.name.casefold() for p in paths if in_named_tree(p, root))
    reserved.update(Path(row['source_path']).name.casefold() for row in state['files'])
    data = sessions.catalog(state.get('catalog_version'))
    product_colors = list(data['products'].get(state.get('product', ''), {}).get('colors', {}))
    known = list(dict.fromkeys(product_colors + state.get('extra_colors', []) + [f['color'] for f in state['files'] if f['color']]
                                + [c for c, _ in BASIC_COLORS] + data['all_colors']))
    result, duplicates, conflicts, skipped_sources = [], 0, [], []
    seen = set()
    for path in paths:
        uid = tuple(identity(path))
        collision = '多条路径指向同一文件：' + str(path)
        require(uid not in seen, collision)
        seen.add(uid)
        external = not in_named_tree(path, root)
        old = by_path.get(path_key(path))
        previous = None
        if old is None and uid in by_identity:
            old = by_identity[uid]
            previous = Path(old['source_path'])
            # A moved external original is still a duplicate of its working copy.
            # A live alias or a second path to a local working copy is ambiguous.
            require(external and not in_named_tree(previous, root) and _missing_path(previous), collision)
        if old:
            require(uid == tuple(old['file_id']) and path.stat().st_size == old['size'] and sha256(path) == old['sha256'],
                    '原图片缺失或已被替换：' + str(path))
            duplicates += 1
            if external:
                snapshot = _source_snapshot(path, old)
                if previous is not None:
                    snapshot['previous_path'] = str(previous)
                skipped_sources.append(snapshot)
            continue
        local = not new_copies and not external
        if local:
            path = root / named_path(path).relative_to(named_path(root))
        row = scan_photo(path, root if local else path.parent, known)
        destination = path
        if not local:
            name = available_copy_name(path, reserved)
            reserved.add(name.casefold())
            destination = copy_to / name
            if name != path.name:
                conflicts.append({'source': str(path), 'name': name})
        result.append(dict(row, destination=str(destination), copy=not local))

    sessions.restore_source_colors(result)
    sessions.normalize_added_colors(state, result)
    return result, duplicates, conflicts, skipped_sources


def _product_conflicts(inputs, rows, state, sessions):
    if not state or not state['product']:
        return []
    if not rows:
        return []
    source_paths = [(item, item if item.is_dir() else item.parent) for item in inputs]
    roots = set()
    for row in rows:
        path = Path(row['source_path'])
        # A recursive drop can contain a different, independently
        # confirmed product inside the directory the user dropped.
        for item, root in source_paths:
            if in_named_tree(path, item):
                roots.update(parent for parent in path.parents if in_named_tree(parent, root))
    catalog = sessions.catalog(state['catalog_version'])
    products = {root: sessions.supplement_source_product(root, catalog) for root in roots}
    products.update(sessions.registered_supplement_sources(rows))
    claims = sessions.manual_source_claims(
        ({**row, 'source': row['source_path']} for row in rows), include_catalog_version=True)
    photos = [Path(row['source_path']) for row in rows]
    unconfirmed = [photo for photo in photos if path_key(photo) not in claims]
    evidence = {(root, product, version) for root, (product, version) in products.items()
                if product and any(in_named_tree(photo, root) for photo in unconfirmed)}
    for photo in photos:
        claim = claims.get(path_key(photo))
        if claim and claim['product']:
            root = Path(claim['root']) if claim['full_root'] else photo
            evidence.add((root, claim['product'], claim['catalog_version']))
    conflicts = {(root, product) for root, product, version in evidence
                 if not sessions.same_product(state, product, version)}
    return [{'source': str(root), 'product': product}
            for root, product in sorted(conflicts, key=lambda pair: (path_key(pair[0]), pair[1].casefold(), pair[1]))]


def _plan_file(sessions, preview_id):
    require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '无效拖入预览')
    return sessions.workspace / 'drop-previews-v34' / (preview_id + '.json')


def _read_plan(sessions, preview_id):
    return confirmed_preview(load_json(_plan_file(sessions, preview_id)), preview_id)


def _paths_for_copy(sessions, plan, *, legacy=False):
    root, token = Path(plan['root']), plan['preview_id']
    final = Path(plan['copy_to'])
    if plan.get('new_copies'):
        require(final == root and same_named_location(final.parent, sessions.workspace / 'drop-imports-v34') and final.name.endswith(token[:10]),
                '副本目录记录不匹配')
    else:
        require(final == root / ('补图-' + token[:10]), '补图目录记录不匹配')
    require(final.resolve() == final and root.resolve() == root, '补图目录指向其他位置')
    parent = root.parent if legacy and not plan.get('new_copies') else final.parent
    stage = parent / ('.glassbox-drop-' + token)
    require(stage.resolve() == stage, '临时补图目录指向其他位置')
    return stage, final


def _clear_empty_stage(stage):
    try:
        stat = stage.lstat()
    except FileNotFoundError:
        return True
    if not S_ISDIR(stat.st_mode) or stage.resolve() != stage or any(stage.iterdir()):
        return False
    remove_empty_directory_verified(stage, [stat.st_dev, stat.st_ino])
    return True


def _verify_partial_source(path, receipt, row, inputs, handles):
    source = Path(row['source_path'])
    error = f'补图半成品与登记原图无法核对，已保留：{path}（原图：{source}）'
    # External additions are admitted by scan_photo within the leaf's source folder.
    require(any(in_named_tree(source, item) for item in inputs), error)
    target = local_input_path(source, strict=True)
    require(in_named_tree(target, source.parent), error)
    stream = handles.enter_context(open_stable_reader(target))
    info = fstat(stream.fileno())
    remaining = receipt['size']
    require(S_ISREG(info.st_mode) and [info.st_dev, info.st_ino] == row['file_id']
            and info.st_size == row['size'] and remaining <= info.st_size, error)
    whole, prefix = hashlib.sha256(), hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        whole.update(chunk)
        if remaining:
            length = min(remaining, len(chunk))
            prefix.update(memoryview(chunk)[:length])
            remaining -= length
    require(local_input_path(source, strict=True) == target, error)
    current = target.lstat()
    require(S_ISREG(current.st_mode) and [current.st_dev, current.st_ino] == row['file_id'] and current.st_mtime_ns == info.st_mtime_ns
            and current.st_size == info.st_size and remaining == 0 and whole.hexdigest() == row['sha256']
            and prefix.hexdigest() == receipt['sha256'], error)


def _verify_copy_members(directory, plan, copy_file_ids, *, marker=None, complete=False, publication=None):
    allowed = {Path(row['destination']).name: row for row in plan['rows'] if row['copy']}
    partial_names = {name + '.partial': name for name in allowed}
    partial_names.update({copy_temporary_name(name): name for name in allowed})
    copied, unrecorded = {}, []
    for path in directory.iterdir():
        if path == marker:
            continue
        partial = path.name not in allowed and path.name in partial_names
        name = partial_names[path.name] if partial else path.name
        try:
            stat = path.lstat()
            if os_name == 'nt' and name not in allowed:
                # A brief Windows rename trace can outlive enumeration. Only
                # disregard it after the path actually disappears.
                for delay in (.025, .05, .075):
                    sleep(delay)
                    stat = path.lstat()
        except FileNotFoundError:
            continue  # A directory listing can include an entry already being retired.
        error = '补图临时内容归属无法确认，已保留，请检查：' + str(path)
        require(name in allowed and S_ISREG(stat.st_mode), error)
        actual = partial_file_identity(stat)
        if partial and marker is None and name not in (copy_file_ids or {}):
            unrecorded.append(str(path))
            continue
        if partial or copy_file_ids is not None:
            recorded = (copy_file_ids or {}).get(name)
            # Older drop receipts predate the creation-time check.
            require(recorded in (actual, actual[:2]), error)
        if publication is None:
            digest = sha256(path)
        else:
            # Keep the verified copy readable and prevent replacement until its draft is saved.
            stream = publication.enter_context(open_stable_reader(path))
            held = fstat(stream.fileno())
            require(S_ISREG(held.st_mode) and partial_file_identity(held) == actual and held.st_size == stat.st_size, error)
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if not partial:
            require(stat.st_size == allowed[name]['size'] and digest == allowed[name]['sha256'],
                    '补图临时内容已改变，请检查：' + str(path))
        copied[path] = {'file_id': actual[:2], 'birthtime_ns': actual[2], 'size': stat.st_size, 'sha256': digest}
        if partial:
            copied[path]['partial_source'] = allowed[name]
    if unrecorded:
        raise InputError('补图临时内容归属无法确认，已保留：' + '、'.join(unrecorded))
    if complete:
        require({path.name for path in copied} == allowed.keys(), '补图临时目录与确认清单不一致：' + str(directory))
    return copied


def _clean_copy(directory, plan, *, keep=False, stage_file_id=None, copy_file_ids=None):
    if not directory.exists():
        return
    error = '补图目录归属无法确认：' + str(directory)
    require(directory.is_dir() and not directory.is_symlink(), error)
    directory_id = identity(directory)
    marker = None
    if stage_file_id is None:
        marker = directory / '.glassbox-drop'
        require(marker.is_file() and not marker.is_symlink(), error)
        marker_stat = marker.lstat()
        content = plan['preview_id'].encode('ascii')
        require(S_ISREG(marker_stat.st_mode) and marker.read_bytes() == content, error)
        marker_id = partial_file_identity(marker_stat)
        marker_receipt = {'file_id': marker_id[:2], 'birthtime_ns': marker_id[2], 'size': len(content),
                          'sha256': hashlib.sha256(content).hexdigest()}
    else:
        require(directory_id == stage_file_id, error)
    if not keep:
        receipts = _verify_copy_members(directory, plan, copy_file_ids, marker=marker)
        with ExitStack() as sources:
            for path, receipt in receipts.items():
                if 'partial_source' in receipt:
                    _verify_partial_source(path, receipt, receipt['partial_source'], plan['paths'], sources)
            for path, receipt in receipts.items():
                require(directory.resolve() == directory and identity(directory) == directory_id, error)
                remove_file_verified(path, receipt)
    if marker is not None:
        remove_file_verified(marker, marker_receipt)
    if not keep:
        # Windows can defer unlinking an entry until its last open handle closes.
        for attempt in range(4):
            require(directory.resolve() == directory and identity(directory) == directory_id, error)
            try:
                remove_empty_directory_verified(directory, directory_id)
                break
            except OSError as exc:
                if getattr(exc, 'winerror', None) not in (32, 145) or attempt == 3:
                    raise
                sleep(.025 * (attempt + 1))


def recover_pending(sessions, state, *, reopen_draft=False):
    pending = sessions.file(state['session_id']).parent / 'drop-pending.json'
    if not pending.exists():
        return
    try:
        _recover_pending(sessions, state, pending)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if not reopen_draft:
            raise
        return f'已打开上次保存的排图。{exc}。请核对补图恢复记录 {pending} 和临时目录，移走无法核验的内容后再继续。'


def _pending_records(sessions, pending):
    journal = load_json(pending)
    require(isinstance(journal, dict), '补图恢复记录不完整：' + str(pending))
    plan = _read_plan(sessions, journal['preview_id'])
    return journal, plan


def recover_pending_for_roots(sessions, roots, *, sources=None, orphans_only=False):
    """Recover local drops, including an import interrupted before its first draft."""
    directories = (sessions.directory, sessions.workspace / 'sessions-selected-v34')
    for directory in directories:
        for pending in directory.glob('*/drop-pending.json'):
            try:
                draft = sessions.file(pending.parent.name)
                if draft.with_name('drop-pending.json') != pending or orphans_only and draft.exists():
                    continue
                _, plan = _pending_records(sessions, pending)
                root = Path(plan['root'])
                if not root.is_absolute():
                    continue
                matches_root = rename_roots_overlap(roots, [root])
                matching_import = (sources is not None and not draft.exists()
                                   and set(map(named_path, plan['paths'])) == set(map(named_path, sources)))
                if not (matches_root or matching_import):
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                # A bad route does not grant access to any files. The global
                # marker still blocks operations in its own recorded root.
                continue
            with sessions.lock_root(root):
                if not pending.is_file():
                    continue
                if draft.is_file():
                    if orphans_only:
                        continue
                    saved = read_draft_record(draft)
                    require(saved['root'] == str(root), '补图恢复记录与草稿目录不匹配')
                else:
                    require(plan['session_id'] == draft.parent.name and plan['kind'] == 'select'
                            and plan.get('new_copies') and plan['copy_count'] == len(plan['rows']) > 0
                            and all(row['copy'] for row in plan['rows']), '无草稿的补图恢复记录不匹配')
                    _paths_for_copy(sessions, plan)
                    saved = {'session_id': draft.parent.name, 'root': str(root)}
                recover_pending(sessions, saved)


def _recover_pending(sessions, state, pending):
    journal, plan = _pending_records(sessions, pending)
    require(isinstance(plan, dict) and plan['preview_id'] == journal['preview_id'] and plan['session_id'] == state['session_id']
            and plan['root'] == state['root'], '补图恢复记录不匹配')
    shared = not plan.get('new_copies')
    if journal.get('cleanup_complete') is True:
        track_drop(pending, plan['root'], plan['preview_id'], finished=True, shared=shared)
        pending.unlink()
        return
    lease = hold_draft_root(state, plan.get('folder_file_id')) if plan['kind'] == 'append' else nullcontext()
    with lease:
        stage, _ = _paths_for_copy(sessions, plan, legacy='stage' not in journal)
        track_drop(pending, plan['root'], plan['preview_id'], shared=shared, stage=stage)
        _recover_copy(sessions, state, journal, plan)
    # Once another workspace can use this directory, never inspect it again
    # as pending output, even if the process stops before removing this file.
    durable_json(pending, dict(journal, cleanup_complete=True))
    track_drop(pending, plan['root'], plan['preview_id'], finished=True, shared=shared)
    pending.unlink()


def _recover_copy(sessions, state, journal, plan):
    stage, final = _paths_for_copy(sessions, plan, legacy='stage' not in journal)
    require(journal.get('stage', str(stage)) == str(stage), '补图暂存路径与本批不一致')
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
        copy_file_ids = journal.get('copy_file_ids')
        _clean_copy(stage, plan, stage_file_id=stage_file_id, copy_file_ids=copy_file_ids)
        _clean_copy(final, plan, keep=committed, stage_file_id=stage_file_id, copy_file_ids=copy_file_ids)


class Drops:
    def __init__(self, sessions, *, pending_job=None):
        self.sessions = sessions
        self.pending_job = pending_job or sessions.has_unfinished_batch

    def preview(self, paths, session_id=None):
        s = self.sessions
        with s.lock, ExitStack() as leases:
            require(not s.busy, '请等待当前任务完成')
            inputs = _inputs(paths, s.workspace)
            token = uuid.uuid4().hex
            plan = dict(preview_id=token, paths=list(map(str, inputs)), input_path_version=2, session_id=session_id, root=None,
                        added_count=0, copy_count=0, duplicates=0, collision_count=0, conflicts=[], copy_to=None)
            if not session_id and len(inputs) >= 2 and all(p.is_dir() for p in inputs):
                return {**plan, 'kind': 'merge'}
            folder = inputs[0] if not session_id and len(inputs) == 1 and inputs[0].is_dir() else None
            recent = s.find_folder(folder) if folder else None
            folder_file_id = identity(folder) if folder else None
            selected_files = not session_id and all(
                p.is_file() and same_named_location(p.parent, inputs[0].parent) for p in inputs)
            if selected_files:
                s.source_directory(inputs[0].parent)
            photos = _photos(inputs)
            require(photos or recent, '拖入范围没有可识别的图片文件')
            if folder:
                require(identity(folder) == folder_file_id, '拖入目录在读取期间已变化，请重新拖入')
                plan.update(kind='resume' if recent else 'open', root=str(folder), recent=recent,
                            session_id=uuid.uuid4().hex, added_count=len(photos), folder_file_id=folder_file_id)
            elif selected_files:
                plan.update(kind='select', root=str(inputs[0].parent), session_id='sel-' + uuid.uuid4().hex,
                            added_count=len(photos))
            else:
                if session_id:
                    state = s.load(session_id)
                    require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
                    require(not self.pending_job(session_id), '请先恢复或完成旧批次，再补入图片')
                    root = Path(state['root'])
                    root_id = draft_root_id(state)
                    leases.enter_context(hold_draft_root(state, root_id))
                    _check_recorded(state, s)
                    copy_to = root / ('补图-' + token[:10])
                    plan.update(kind='append', revision=state['revision'], folder_file_id=root_id)
                    # The generated batch directory must not be included recursively in the dragged source.
                    require(not any(p.is_dir() and location_key(root) != location_key(p) and inside_any(root, [p]) for p in inputs),
                            '拖入范围包含当前原图目录，请只拖需要补充的文件夹')
                else:
                    recover_pending_for_roots(s, (), sources=set(inputs))
                    name = generated_component(photos[0].parent.name, '-' + token[:10])
                    root = s.workspace / 'drop-imports-v34' / name
                    copy_to = root
                    state = {'root': str(root), 'files': [], 'product': ''}
                    plan.update(kind='select', session_id=uuid.uuid4().hex, new_copies=True)
                rows, duplicates, conflicts, skipped_sources = _additions(
                    photos, state, s, copy_to, new_copies=plan.get('new_copies', False))
                ncopy = sum(row['copy'] for row in rows)
                plan.update(root=str(root), rows=rows, added_count=len(rows), copy_count=ncopy,
                            duplicates=duplicates, collision_count=len(conflicts), conflicts=conflicts,
                            copy_to=str(copy_to) if ncopy else None, skipped_sources=skipped_sources,
                            product_conflicts=_product_conflicts(inputs, rows, state, s))
            plan['inventory'] = list(map(str, photos))
            if 'rows' not in plan:
                try:
                    plan['file_snapshot'] = _opening_snapshot(photos)
                except (OSError, InputError):
                    if plan['kind'] != 'resume':
                        raise
                    # Resume can still reopen the saved draft for name recovery.
            file = _plan_file(s, token)
            file.parent.mkdir(parents=True, exist_ok=True)
            durable_json(file, plan)
            public = {k: v for k, v in plan.items()
                      if k not in {'inventory', 'rows', 'revision', 'skipped_sources', 'file_snapshot',
                                   'folder_file_id'}}
            if plan['kind'] == 'append':
                public['base_revision'] = plan['revision']
                public['single_folder'] = (len(inputs) == 1 and inputs[0].is_dir()
                                           and not same_named_location(inputs[0], root))
            return public

    def apply(self, preview_id, choice=None, review_id=None):
        s = self.sessions
        plan = _read_plan(s, preview_id)
        local_input_path(plan['root'])
        with s.lock, s.lock_root(plan['root']), ExitStack() as leases:
            require(not s.busy, '请等待当前任务完成')
            kind, sid = plan['kind'], plan['session_id']
            require(review_id is None or (kind == 'resume' and choice == 'new'), '重排确认只用于重新按文件名排')
            root = Path(plan['root'])
            folder_file_id = plan.get('folder_file_id')
            if kind == 'append':
                saved = read_draft_record(s.file(sid))
                require(named_path(saved['root']) == named_path(root), '补图预览与原草稿目录不一致，请重新拖入')
                if preview_id not in saved.get('drop_receipts', []):
                    require(folder_file_id is not None or saved.get('root_file_id') is not None,
                            '旧补图预览缺少原图目录身份，请重新拖入')
                    leases.enter_context(hold_draft_root(saved, folder_file_id))
            if kind in {'open', 'resume'}:
                try:
                    folders = _inputs(plan['paths'], s.workspace)
                    require(folders == [root] and root.is_dir()
                            and (folder_file_id is None or folder_file_id == identity(root)),
                            '拖入目录已变化，请重新拖入')
                except (FileNotFoundError, NotADirectoryError) as exc:
                    raise InputError('拖入目录已变化，请重新拖入') from exc
            if kind == 'resume':
                require(choice in {'new', 'resume'}, '请选择继续上次排图或重新按文件名排')
                if choice == 'resume':
                    previous_id = plan['recent']['session_id']
                    recent = s.find_folder(root, preferred=previous_id)
                    require(recent and recent['session_id'] == previous_id, '原目录的待恢复草稿已变化，请重新拖入目录')
                    saved = read_draft_record(s.file(previous_id))
                    saved_folder = saved.get('root_file_id')
                    require(named_path(saved['root']) == named_path(root) and (saved_folder is None or saved_folder == identity(root)),
                            '原图目录与草稿记录不一致或已被替换')
                    state = s.load(previous_id)
                    photos = _photos([root])
                    if state.get('drop_recovery_warning') or self.pending_job(state['session_id']) or recent.get('recovery_pending'):
                        return dict(session=state, added_count=0, duplicates=0,
                                    deferred_count=_deferred_count(photos, state))
                    if not photos:
                        require(folder_file_id is not None or saved_folder is not None, '请重新拖入核对原图目录')
                        _check_recorded(state, s)
                        return dict(session=s.present_product(state), added_count=0, duplicates=0)
                    # Resume may be the first visit since new photos were placed in this folder.
                    increment = self.preview(plan['paths'], state['session_id'])
                    return self.apply(increment['preview_id'])
            state = s.load(sid) if kind == 'append' or s.file(sid).exists() else None
            if state and (kind != 'append' or preview_id in state.get('drop_receipts', [])):
                return dict(session=s.present_product(state), added_count=plan['added_count'], duplicates=plan['duplicates'])
            if plan.get('new_copies') and not state:
                recover_pending(s, {'session_id': sid, 'root': plan['root']})
            try:
                inputs = _inputs(plan['paths'], s.workspace)
                # Older direct-file previews discarded the leaf spelling. Do not register
                # those paths as mutable originals without a fresh Explorer selection.
                if kind == 'select' or (kind == 'append' and any(p.is_file() for p in inputs)
                                        and any(not row['copy'] for row in plan['rows'])):
                    require(plan.get('input_path_version') == 2, '旧选图预览未保留原拖入路径，请重新拖入图片')
                photos = _photos(inputs)
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise InputError('拖入原路径已变化，请重新拖入') from exc
            require(sorted(map(str, photos)) == sorted(plan['inventory']), '拖入目录内容已变化，请重新拖入')
            if kind == 'append' or plan.get('new_copies'):
                if kind == 'append':
                    require(all(row['copy'] == (not in_named_tree(row['source_path'], root)) for row in plan['rows']),
                            '补图原目录与旧预览的复制范围不一致，请重新拖入')
                if state:
                    require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
                    require(state['revision'] == plan['revision'], '排图已变化，请重新拖入')
                    require(not self.pending_job(sid), '请先恢复或完成旧批次，再补入图片')
                    s.require_color_editable(state)
                    _check_recorded(state, s)
                skipped_sources = _skipped_external_sources(plan, photos, state)
                state = self._commit(plan, state, inputs, skipped_sources)
            else:
                require('file_snapshot' in plan, '拖入预览缺少图片校验记录，请重新拖入')
                if kind == 'resume':
                    state = s.open_user_folder(root, session_id=sid, file_snapshot=plan['file_snapshot'],
                                               previous_id=plan['recent']['session_id'], confirmation=review_id)
                else:
                    if kind == 'open':
                        require(s.find_folder(root) is None, '另一个窗口已为该目录保存草稿，请重新打开目录核对排图')
                    state = s.open_root(root, paths=photos if kind == 'select' else None, session_id=sid,
                                        file_snapshot=plan['file_snapshot'])
            return dict(session=s.present_product(state), added_count=plan['added_count'], duplicates=plan['duplicates'])

    def _commit(self, plan, state, inputs, skipped_sources):
        s, sid = self.sessions, plan['session_id']
        allowed = [p if p.is_dir() else p.parent for p in inputs]
        _verify_skipped_sources(skipped_sources, allowed)
        rows = plan['rows']
        if not rows:
            return state
        root = Path(plan['root'])
        copied = plan['copy_count'] > 0
        s.require_recovered_sources([root, *inputs])
        if copied:
            for row in rows:
                check_file(row, allowed)
        expected_conflicts = plan.get('product_conflicts', [])
        require(_product_conflicts(inputs, rows, state, s) == expected_conflicts,
                '补图来源款号依据已变化，请重新拖入核对')
        pending = s.file(sid).parent / 'drop-pending.json'
        if copied:
            stage, final = _paths_for_copy(s, plan)
            final.parent.mkdir(parents=True, exist_ok=True)
            require(not stage.exists() and not final.exists(), '本批补图目录已被占用，请重新拖入')
            pending.parent.mkdir(parents=True, exist_ok=True)
            journal = {'preview_id': plan['preview_id'], 'stage': str(stage), 'stage_file_id': None, 'copy_file_ids': {}}
            track_drop(pending, root, plan['preview_id'], shared=not plan.get('new_copies'), stage=stage,
                       initial_record=journal)

            temporary_names = {copy_temporary_name(Path(row['destination']).name): Path(row['destination']).name
                               for row in rows if row['copy']}

            def record_copy(temporary, file_id):
                journal['copy_file_ids'][temporary_names[temporary.name]] = list(file_id)
                durable_json(pending, journal)
        publication = ExitStack()
        published = {}
        try:
            if copied:
                stage.mkdir()
                # The directory keeps its identity after publication via rename.
                journal['stage_file_id'] = identity(stage)
                durable_json(pending, journal)
                for row in rows:
                    if row['copy']:
                        copy_verified(row['source_path'], stage / Path(row['destination']).name, row,
                                      record_temporary=record_copy)
                require(stage.resolve() == stage and stage.is_dir() and identity(stage) == journal['stage_file_id'],
                        '补图目录归属无法确认：' + str(stage))
                _verify_copy_members(stage, plan, journal['copy_file_ids'], complete=True)
                _verify_skipped_sources(skipped_sources, allowed)
                require(not final.exists() and not final.is_symlink(), '本批补图目录已被占用，请重新拖入')
                stage.rename(final)
                publication.enter_context(hold_directory(final, journal['stage_file_id'], '补图目录归属无法确认'))
                published = _verify_copy_members(final, plan, journal['copy_file_ids'],
                                                 complete=True, publication=publication)
            added = []
            for source_row in rows:
                row = dict(source_row)
                destination, was_copied = Path(row.pop('destination')), row.pop('copy')
                if was_copied or state:
                    row['drop_origin'] = {k: row[k] for k in ('source_path', 'size', 'sha256', 'file_id')}
                if was_copied:
                    row.update(source_path=str(destination), file_id=published[destination]['file_id'],
                               origin_relative=destination.relative_to(root).as_posix())
                added.append(row)
            if not state:
                # Attach provenance on the first durable state write, also on an abrupt process exit.
                initial_rows = {path_key(row['source_path']): row for row in added}
                state = s.open_root(root, session_id=sid, initial_rows=initial_rows, receipt=plan['preview_id'])
            else:
                require(_product_conflicts(inputs, rows, state, s) == expected_conflicts,
                        '补图来源款号依据已变化，请重新拖入核对')
                # Local additions stay in place, so the copy step has not
                # verified their identities or bytes again before saving.
                for row in rows:
                    if not row['copy']:
                        check_file(row, allowed)
                if expected_conflicts:
                    pending_conflicts = state.setdefault('drop_product_conflicts', [])
                    pending_conflicts.extend(row for row in expected_conflicts if row not in pending_conflicts)
                state['files'].extend(added)
                if plan.get('folder_file_id') is not None:
                    state['root_file_id'] = plan['folder_file_id']
                state['revision'] += 1
                state.setdefault('drop_receipts', []).append(plan['preview_id'])
                s.persist(state)
        finally:
            publication.close()
            if copied:
                saved = load_json(s.file(sid)) if s.file(sid).exists() else {'session_id': sid, 'root': str(root)}
                recover_pending(s, saved)
        return state
