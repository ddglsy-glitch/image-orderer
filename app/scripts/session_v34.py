"""Selected-file sessions have their own namespace and explicit membership."""
from collections import OrderedDict
from pathlib import Path
import re

from scope_v32 import manifest_scope
from catalog_data import color_spelling
from draft_moves import rebind_shared_paths, shared_archive_files
from image_zip import InputError, load_json, require
from pipeline_v3 import batch_blocks_edits, undo_blocks_edits
from root_journal import require_no_registered_drops
from reorder_review import require_review
from path_identity import same_named_location
from session_v3 import CatalogUnavailable, DraftUnavailable, path_key, read_draft_record, slot
from session_v33 import Sessions as PreviousSessions
from task_journal import PENDING_RENAME_STATES, planned_session, require_task_identity

VERSION = '3.6.0'
IMAGE_DRAFT_CACHE_SIZE = 4


def _groups(labels):
    groups = {}
    for label in labels:
        if isinstance(label, str) and label.strip():
            choices = groups.setdefault(color_spelling(label), [])
            if label not in choices:
                choices.append(label)
    return groups


def _labels(state):
    return [r.get('color') for r in state['files']] + state.get('extra_colors', [])


def _label(value, names):
    if isinstance(value, str):
        return names.get(color_spelling(value), value)
    return value


def _set_preferences(data, names):
    if isinstance(data.get('extra_colors'), list):
        data['extra_colors'] = list(dict.fromkeys(_label(c, names) for c in data['extra_colors']))
    if 'active_color' in data:
        data['active_color'] = _label(data['active_color'], names)
    scope = data.get('scope')
    if isinstance(scope, dict) and isinstance(scope.get('colors'), list):
        data['scope'] = {**scope, 'colors': [_label(c, names) for c in scope['colors']]}


def _layout_slots(rows):
    occupied = {}
    for row in rows:
        color, position = row.get('color'), row.get('position')
        if (not isinstance(color, str) or type(position) is not int or not 1 <= position <= 9):
            continue
        key = color_spelling(color), position
        occupied.setdefault(key, []).append(row)
    return occupied


def _color_layout_warning(state):
    conflicts = [(position, rows) for (_, position), rows in _layout_slots(state['files']).items() if len(rows) > 1]
    if not conflicts:
        return None
    position, rows = conflicts[0]
    labels = '、'.join(f'「{name}」' for name in dict.fromkeys(row['color'] for row in rows))
    return (f'旧草稿还有 {len(conflicts)} 处重复槽位。{labels} 有图片占用同一个 {slot(position)} 槽。'
            '请在全量排图中分别调整位置或颜色，再保存。')


def _draft_stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class Sessions(PreviousSessions):
    version = VERSION
    selected_file_orders = True

    def __init__(self, workspace):
        super().__init__(workspace)
        self._image_drafts = OrderedDict()

    def file(self, session_id):
        if isinstance(session_id, str) and re.fullmatch(r'sel-[0-9a-f]{32}', session_id):
            return self.workspace / 'sessions-selected-v34' / session_id / 'session.json'
        return super().file(session_id)

    def session_paths(self):
        return self.product_evidence_paths()

    def confirm_review_product(self, state, product):
        """A user-supplied mapping can identify a folder missing from the report."""
        with self.lock, self.lock_session(state['session_id']):
            current = self.load(state['session_id'])
            require(not current['product'] and current['revision'] == state['revision'],
                    '当前款号或排图已经更改，请重新核对')
            self.record_manual_product(current, product, current['catalog_version'])
            current.update(product=product, revision=current['revision'] + 1)
            self.persist(current)
            return current

    def _folder_recovery_owner(self, root, drafts):
        """Prefer an actual file transaction over a stale running-task indication."""
        moving, reported, unreadable = set(), set(), set()
        root_key = path_key(root)

        def matches_root(record, default=None):
            path = record.get('root', default)
            return isinstance(path, str) and bool(path) and path_key(path) == root_key

        for sid in drafts:
            pending = self.file(sid).with_name('drop-pending.json')
            if pending.is_file():
                from drops_v34 import _pending_records
                try:
                    journal, plan = _pending_records(self, pending)
                    require(plan['session_id'] == sid and plan['preview_id'] == journal['preview_id']
                            and path_key(plan['root']) == root_key, '补图记录与草稿不一致')
                    if not journal.get('cleanup_complete'):
                        moving.add(sid)
                except (OSError, ValueError, KeyError, TypeError):
                    unreadable.add(sid)
        for job in (self.workspace / 'tasks').glob('v3-*'):
            try:
                task = load_json(job / 'task.json')
                sid = task['session_id']
                require(isinstance(sid, str) and task['task_id'] == job.name and isinstance(task['status'], str),
                        '批次记录不匹配')
            except (OSError, ValueError, KeyError, TypeError):
                sid = planned_session(job)
                unreadable.update(key for key, draft in drafts.items() if key == sid or job.name in
                                  [*(draft.get('history') or []), draft.get('last_job'), draft.get('last_output_job')])
                task = {}
            if task.get('operation') == 'export-only':
                continue
            if task and sid not in drafts and not matches_root(task):
                continue
            if sid in drafts and (task.get('status') != 'undone' and task.get('recovery_status') == 'needs-recovery'
                                  or undo_blocks_edits(task)):
                if not matches_root(task, str(root)) or planned_session(job) not in (None, sid):
                    unreadable.add(sid)
                else:
                    reported.add(sid)
            for name in ('organize-record.json', 'name-undo-v31.json'):
                try:
                    record = load_json(job / name)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    if sid in reported:
                        unreadable.add(sid)
                    continue
                if not isinstance(record, dict) or record.get('status') not in PENDING_RENAME_STATES:
                    continue
                owner = record.get('session_id', sid)
                if (sid not in drafts and not (isinstance(owner, str) and owner in drafts)
                        and not matches_root(record, task.get('root'))):
                    continue
                if not isinstance(owner, str):
                    raise DraftUnavailable(f'改名批次 {job.name} 未能确定草稿，请从最近任务核对')
                if (owner not in drafts or sid not in (None, owner) or record.get('job_id', job.name) != job.name
                        or not matches_root(record, str(root)) or not matches_root(task, str(root))
                        or planned_session(job) not in (None, owner)):
                    raise DraftUnavailable(f'改名批次 {job.name} 的草稿归属无法核对，请从最近任务按编号继续')
                moving.add(owner)
        owners = moving or reported
        if len(owners) > 1 or not owners and unreadable:
            ids = '、'.join(sorted(owners or unreadable))
            raise DraftUnavailable('无法唯一核对该目录的待恢复草稿，请从最近任务按任务编号继续：' + ids)
        return next(iter(owners), None)

    def find_folder(self, root, *, preferred=None):
        def matching_record(path):
            try:
                state = load_json(path)
            except (OSError, ValueError):
                return None
            if not isinstance(state, dict) or not isinstance(state.get('root'), str) or not state['root']:
                return None
            return state if same_named_location(state['root'], root) else None

        # A subset and a whole-folder task in the same location are different inputs.
        dated = []
        for path in self.directory.glob('*/session.json'):
            try:
                dated.append((path.stat().st_mtime_ns, path))
            except OSError as exc:
                if matching_record(path) is not None:
                    raise DraftUnavailable(f'暂时无法核对当前目录的草稿 {path.parent.name}，请重新读取') from exc
        drafts = {}
        for _, path in sorted(dated, key=lambda item: item[0], reverse=True):
            state = matching_record(path)
            if state is not None:
                drafts[path.parent.name] = state
        if not drafts:
            return None
        owner = self._folder_recovery_owner(root, drafts) if len(drafts) > 1 else None
        sid = owner or (preferred if preferred in drafts else next(iter(drafts)))
        state = drafts[sid]
        if (state.get('session_id') != sid or not isinstance(state.get('files'), list)
                or 'product' not in state or 'updated_at' not in state):
            raise DraftUnavailable(f'当前目录的草稿 {sid} 记录不完整，请恢复草稿记录后重试')
        recent = {k: state[k] for k in ('session_id', 'product', 'updated_at')}
        if owner:
            recent['recovery_pending'] = True
        return recent

    def verify_recorded_files(self, state):
        if state.get('input_mode') == 'selected-files':
            require(state['session_id'].startswith('sel-'), '选图任务标识不匹配')
        super().verify_recorded_files(state)

    def verify(self, state):
        require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
        if state.get('input_mode') == 'selected-files':
            self.verify_recorded_files(state)
            return
        super().verify(state)

    def allowed(self, state):
        allowed = super().allowed(state)
        return allowed + shared_archive_files(self, state, allowed)

    def open_user_folder(self, root, *, confirmation=None, previous_id=None, **options):
        """Compare under the same root lock that protects the eventual save."""
        root = self.source_directory(root)
        with self.lock, self.lock_root(root):
            recent = self.find_folder(root)
            if previous_id is not None:
                require(recent and recent['session_id'] == previous_id, '该目录的最新草稿已变化，请重新打开目录')
            if not recent:
                require(confirmation is None, '找不到原草稿，请重新打开目录核对')
                return self.open_root(root, **options)
            saved = read_draft_record(self.file(recent['session_id']))

            def check(proposed):
                require_review(saved, proposed, confirmation)

            return self.open_root(root, before_save=check, **options)

    def open_root(self, root, **options):
        root = self.source_directory(root)
        with self.lock, self.lock_root(root):
            from drops_v34 import recover_pending_for_roots
            # A new imported-copy draft is the operation committing the
            # registered supplement. An unrelated fresh draft must wait.
            completing_import = options.get('initial_rows') is not None and bool(options.get('receipt'))
            if not completing_import:
                recover_pending_for_roots(self, [root], orphans_only=True)
            require_no_registered_drops(self.workspace, [root], allow_own=completing_import)
            return super().open_root(root, **options)

    def require_recovered_sources(self, roots, *, excluding=None):
        from drops_v34 import recover_pending_for_roots
        roots = {Path(root).resolve() for root in roots}
        super().require_recovered_sources(roots, excluding=excluding, allow_own_drops=True)
        recover_pending_for_roots(self, roots)
        require_no_registered_drops(self.workspace, roots)

    def load(self, session_id, *, reconcile_paths=True):
        with self.lock:
            state = self._read_saved_draft(session_id)
            with self.lock_root(state['root'], required=False) as owned:
                if not owned:
                    return state  # Status readers can still read during a file transaction.
                state = self._read_saved_draft(session_id)
                from drops_v34 import recover_pending
                drop_warning = recover_pending(self, state, reopen_draft=True)
                if not drop_warning and reconcile_paths:
                    try:
                        require_no_registered_drops(self.workspace, [Path(state['root'])])
                    except InputError as exc:
                        drop_warning = str(exc)
                if drop_warning:
                    state['drop_recovery_warning'] = drop_warning
                    return state
                if reconcile_paths and rebind_shared_paths(self, state):
                    state['revision'] += 1
                    super().persist(state)
                self._repair_legacy_previews(state)
                warning = _color_layout_warning(state)
                if warning:
                    state['color_layout_warning'] = warning
                    return state
                names = self._mixed_color_names(state)
                if names and self._can_normalize(session_id):
                    changed_layout = any(_label(row['color'], names) != row['color'] for row in state['files'])
                    original_scope = state.get('scope')
                    self._apply_color_names(state, names)
                    if changed_layout or state.get('scope') != original_scope:
                        state['revision'] += 1
                    super().persist(state)
                return state

    def image_source(self, session_id, image_id):
        path = self.file(session_id)
        with self.lock:
            key = _draft_stamp(path)
            cached = self._image_drafts.pop(session_id, None)
            cacheable = True
            if cached is None or cached[0] != key:
                state = self._read_saved_draft(session_id)
                rows = {row['id']: row for row in state['files']}
                state = {'session_id': session_id, 'root': state['root'], 'archive_roots': state.get('archive_roots', [])}
                cached = key, state, rows
                # An independent CLI can replace the record while it is read.
                cacheable = _draft_stamp(path) == key
            _, state, rows = cached
            if cacheable:
                self._image_drafts[session_id] = cached
                if len(self._image_drafts) > IMAGE_DRAFT_CACHE_SIZE:
                    self._image_drafts.popitem(last=False)
            row = rows.get(image_id)
            require(row is not None, '图片不属于该任务')
            return row, self.allowed({**state, 'files': [row]})

    def has_unfinished_batch(self, session_id, *, undo_only=False):
        # Keep an unfinished batch's recorded layout usable for recovery.
        blocked = undo_blocks_edits if undo_only else batch_blocks_edits
        known = None
        for path in (self.workspace / 'tasks').glob('v3-*/task.json'):
            try:
                job = self.batch_summary(path)
                if job['session_id'] == session_id:
                    # An old receipt may veto edits before a batch appears in the draft history.
                    if (job.get('task_id', path.parent.name) != path.parent.name
                            or not isinstance(job.get('status'), str) or blocked(job)):
                        return True
                    if 'task_id' not in job and planned_session(path.parent) not in (None, session_id):
                        return True
                else:
                    # A misplaced receipt can also hide a batch linked by its plan or by the draft.
                    require_task_identity(path, job)
            except (OSError, ValueError, KeyError, TypeError):
                if known is None:
                    file = self.file(session_id)
                    state = load_json(file) if file.is_file() else {}
                    known = {*state.get('history', []), state.get('last_job'), state.get('last_output_job')}
                if path.parent.name in known or planned_session(path.parent) == session_id:
                    return True
        return False

    def _can_normalize(self, session_id):
        return session_id not in self.busy and not self.has_unfinished_batch(session_id)

    def require_color_editable(self, state):
        sid = state.get('session_id')
        if sid and self._mixed_color_names(state):
            require(self._can_normalize(sid), '存在待修复的同色标签，请先完成旧批次或恢复任务，再调整排图')

    def _catalog_color_names(self, state):
        version, product = state.get('catalog_version'), state.get('product')
        if not version or not product:
            return {}
        labels = self.catalog(version)['products'].get(product, {}).get('colors', {})
        return {key: values[0] for key, values in _groups(labels).items() if len(values) == 1}

    def _mixed_color_names(self, state):
        files = _groups(row.get('color') for row in state['files'])
        scope = state.get('scope') or {}
        others = [state.get('active_color'), *scope.get('colors', [])]
        mixed = {key: values for key, values in _groups([*_labels(state), *others]).items() if len(values) > 1}
        if not mixed:
            return {}
        try:
            catalog = self._catalog_color_names(state) if any(len(files.get(key, [])) > 1 for key in mixed) else {}
        except CatalogUnavailable:
            return {}  # Defer spelling changes until the draft's report can be read.
        return {key: files[key][0] if len(files.get(key, [])) == 1 else catalog.get(key, values[0])
                for key, values in mixed.items()}

    @staticmethod
    def _apply_color_names(state, names):
        for row in state['files']:
            row['color'] = _label(row['color'], names)
        _set_preferences(state, names)

    def persist(self, state):
        color_warning = _color_layout_warning(state)
        state.pop('color_layout_warning', None)
        names = self._mixed_color_names(state) if not color_warning else {}
        if names and self._can_normalize(state['session_id']):
            self._apply_color_names(state, names)
        drop_warning = state.pop('drop_recovery_warning', None)
        try:
            super().persist(state)
        finally:
            if drop_warning:
                state['drop_recovery_warning'] = drop_warning
            if color_warning:
                state['color_layout_warning'] = color_warning

    def _incoming_color_names(self, state, labels):
        previous = _groups(_labels(state))
        catalog = self._catalog_color_names(state)
        return {
            key: previous[key][0] if len(previous.get(key, [])) == 1 else catalog.get(key, values[0])
            for key, values in _groups(labels).items()
        }

    def normalize_added_colors(self, state, rows):
        self.require_color_editable(state)
        names = self._incoming_color_names(state, (row.get('color') for row in rows))
        for row in rows:
            row['color'] = _label(row['color'], names)

    def validate_layout_slots(self, previous, occupied, scope, *, save):
        remaining = {key: ids for key, ids in occupied.items() if len(ids) > 1}
        if not remaining:
            return
        baseline = {key: {row['id'] for row in rows}
                    for key, rows in _layout_slots(previous).items() if len(rows) > 1}
        require(save and scope['mode'] == 'all'
                and all(key in baseline and ids <= baseline[key] for key, ids in remaining.items())
                and sum(map(len, remaining.values())) < sum(map(len, baseline.values())),
                '同色同位置有多张图片。请在全量排图中逐步减少原有冲突。')

    def require_unique_layout(self, state):
        require(not _color_layout_warning(state), '同色同位置有多张图片，请先在全量排图中解决剩余冲突。')

    def layout_payload(self, state, payload):
        require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
        require(not self.has_unfinished_batch(state['session_id'], undo_only=True),
                '本次撤销尚未完成，请先恢复撤销再保存排图')
        self.require_color_editable(state)
        rows = payload.get('layout')
        extras = payload.get('extra_colors', [])
        # Let the existing validation report malformed input.
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return payload
        if not isinstance(extras, list) or not all(isinstance(c, str) for c in extras):
            return payload
        labels = _labels(state) + [row.get('color') for row in rows] + extras
        names = self._incoming_color_names(state, labels)
        for (spelling, _), bucket in _layout_slots(rows).items():
            if len(bucket) > 1:
                names.pop(spelling, None)
        payload = {**payload, 'layout': [{**row, 'color': _label(row.get('color'), names)} for row in rows]}
        _set_preferences(payload, names)
        return payload

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value['tool_version'] = VERSION
        if state.get('input_mode') == 'selected-files':
            value.update(format_version=6, input_mode='selected-files')
        return value

    def import_order(self, session_id, data, *, preserve_scope=False, save=True, expected_revision=None):
        if data.get('format_version') == 6:
            sid = data.get('task_id')
            require(isinstance(sid, str) and sid.startswith('sel-') and self.file(sid).is_file()
                    and data.get('input_mode') == 'selected-files', '需要本机已登记的选图任务')
            scope = manifest_scope(data)
            data = dict(data, scope=scope, format_version=4 if scope['mode'] == 'colors' else 3)
            with self.lock, self.lock_session(session_id):
                current = self.load(session_id)
                selected = current if sid == session_id else read_draft_record(self.file(sid))
                require(selected.get('input_mode') == 'selected-files' and
                        path_key(selected['root']) == path_key(current['root']), '选图任务或目录不匹配')
                if expected_revision is not None and sid != session_id:
                    self.check_restore_revision(current, expected_revision)
                    expected_revision = data.get('revision')
                    self.check_restore_revision(self.load(sid), expected_revision, redirected=True)
                return super().import_order(sid, data, preserve_scope=preserve_scope, save=save,
                                            expected_revision=expected_revision)
        return super().import_order(session_id, data, preserve_scope=preserve_scope, save=save,
                                    expected_revision=expected_revision)
