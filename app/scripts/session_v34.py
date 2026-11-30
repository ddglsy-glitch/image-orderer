"""Selected-file sessions have their own namespace and explicit membership."""
from itertools import chain
from pathlib import Path
import re

from catalog_data import color_spelling
from draft_moves import rebind_shared_paths
from image_zip import load_json, require
from pipeline_v3 import batch_blocks_edits, undo_blocks_edits
from session_v3 import DraftUnavailable, now, path_key, read_draft_record
from session_v33 import Sessions as PreviousSessions
from task_journal import planned_session, rename_roots_overlap

VERSION = '3.4.9'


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


class Sessions(PreviousSessions):
    version = VERSION
    selected_file_orders = True

    def file(self, session_id):
        if isinstance(session_id, str) and re.fullmatch(r'sel-[0-9a-f]{32}', session_id):
            return self.workspace / 'sessions-selected-v34' / session_id / 'session.json'
        return super().file(session_id)

    def session_paths(self):
        return chain(super().session_paths(), (self.workspace / 'sessions-selected-v34').glob('*/session.json'))

    def find_folder(self, root):
        key = path_key(root)
        # A subset and a whole-folder task in the same location are different inputs.
        for path in sorted(self.directory.glob('*/session.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True):
            try:
                state = read_draft_record(path)
            except DraftUnavailable:
                continue
            if path_key(state['root']) == key:
                return {k: state[k] for k in ('session_id', 'product', 'updated_at')}
        return None

    def _merge_origin(self, root):
        if Path(root).resolve().parent == self.workspace / 'drop-imports-v34':
            return [], []
        return super()._merge_origin(root)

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

    def require_recovered_sources(self, roots, *, excluding=None):
        from drops_v34 import recover_pending
        roots = {Path(root).resolve() for root in roots}
        super().require_recovered_sources(roots, excluding=excluding)
        for path in self.session_paths():
            if not path.with_name('drop-pending.json').exists():
                continue
            saved = read_draft_record(path)
            root = Path(saved['root']).resolve()
            if rename_roots_overlap(roots, [root]):
                with self.lock_root(root):
                    recover_pending(self, read_draft_record(path))

    def load(self, session_id, *, reconcile_paths=True):
        with self.lock:
            state = super().load(session_id)
            with self.lock_root(state['root'], required=False) as owned:
                if not owned:
                    return state  # Status readers can still read during a file transaction.
                state = super().load(session_id)
                from drops_v34 import recover_pending
                drop_warning = recover_pending(self, state, reopen_draft=True)
                if drop_warning:
                    state['drop_recovery_warning'] = drop_warning
                    return state
                if reconcile_paths and rebind_shared_paths(self, state):
                    state['revision'] += 1
                    super().persist(state)
                names = self._mixed_color_names(state)
                if names and self._can_normalize(session_id):
                    changed_layout = any(_label(row['color'], names) != row['color'] for row in state['files'])
                    original_scope = state.get('scope')
                    self._apply_color_names(state, names)
                    if changed_layout or state.get('scope') != original_scope:
                        state['revision'] += 1
                    super().persist(state)
                return state

    def load_for_image(self, session_id):
        return self.load(session_id, reconcile_paths=False)

    def has_unfinished_batch(self, session_id, *, undo_only=False):
        # Keep an unfinished batch's recorded layout usable for recovery.
        blocked = undo_blocks_edits if undo_only else batch_blocks_edits
        known = None
        for path in (self.workspace / 'tasks').glob('v3-*/task.json'):
            try:
                job = load_json(path)
                require(isinstance(job, dict) and isinstance(job.get('session_id'), str), '任务日志缺少草稿标识')
                if job['session_id'] == session_id and blocked(job):
                    return True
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
        catalog = self._catalog_color_names(state) if any(len(files.get(key, [])) > 1 for key in mixed) else {}
        return {key: files[key][0] if len(files.get(key, [])) == 1 else catalog.get(key, values[0])
                for key, values in mixed.items()}

    @staticmethod
    def _apply_color_names(state, names):
        for row in state['files']:
            row['color'] = _label(row['color'], names)
        _set_preferences(state, names)

    def persist(self, state):
        names = self._mixed_color_names(state)
        if names and self._can_normalize(state['session_id']):
            self._apply_color_names(state, names)
        warning = state.pop('drop_recovery_warning', None)
        try:
            super().persist(state)
        finally:
            if warning:
                state['drop_recovery_warning'] = warning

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
        payload = {**payload, 'layout': [{**row, 'color': _label(row.get('color'), names)} for row in rows]}
        original = {row['id']: row for row in state['files']}
        selected_at = now()
        for row in payload['layout']:
            saved = original.get(row.get('id'))
            color = row['color']
            if saved and (color is None or isinstance(color, str)):
                before = saved['color']
                if color_spelling(before or '') != color_spelling(color or ''):
                    saved['color_selected_at'] = selected_at
        _set_preferences(payload, names)
        return payload

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value['tool_version'] = VERSION
        if state.get('input_mode') == 'selected-files':
            value.update(format_version=6, input_mode='selected-files')
        return value

    def import_order(self, session_id, data, *, preserve_scope=False, save=True):
        if data.get('format_version') == 6:
            sid = data.get('task_id')
            require(isinstance(sid, str) and sid.startswith('sel-') and self.file(sid).is_file()
                    and data.get('input_mode') == 'selected-files', '需要本机已登记的选图任务')
            selected = self.load(sid)
            require(selected.get('input_mode') == 'selected-files' and
                    path_key(selected['root']) == path_key(self.load(session_id)['root']), '选图任务或目录不匹配')
            data = dict(data, format_version=4 if data.get('scope', {}).get('mode') == 'colors' else 3)
            return super().import_order(sid, data, preserve_scope=preserve_scope, save=save)
        return super().import_order(session_id, data, preserve_scope=preserve_scope, save=save)
