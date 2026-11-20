"""Selected-file sessions have their own namespace and explicit membership."""
from itertools import chain
from pathlib import Path
import re

from image_zip import load_json, require
from session_v3 import check_file, path_key
from session_v33 import Sessions as PreviousSessions

VERSION = '3.4.0'


class Sessions(PreviousSessions):
    version = VERSION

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
            state = load_json(path)
            if path_key(state['root']) == key:
                return {k: state[k] for k in ('session_id', 'product', 'updated_at')}
        return None

    def verify(self, state):
        if state.get('input_mode') == 'selected-files':
            require(state['session_id'].startswith('sel-'), '选图任务标识不匹配')
            allowed = self.allowed(state)
            for row in state['files']:
                check_file(row, allowed)
            return
        super().verify(state)

    def load(self, session_id):
        with self.lock:
            state = super().load(session_id)
            from drops_v34 import recover_pending
            recover_pending(self, state)
            return state

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value['tool_version'] = VERSION
        if state.get('input_mode') == 'selected-files':
            value.update(format_version=6, input_mode='selected-files')
        return value

    def import_order(self, session_id, data):
        if data.get('format_version') == 6:
            sid = data.get('task_id')
            require(isinstance(sid, str) and sid.startswith('sel-') and self.file(sid).is_file()
                    and data.get('input_mode') == 'selected-files', '需要本机已登记的选图任务')
            selected = self.load(sid)
            require(selected.get('input_mode') == 'selected-files' and
                    path_key(selected['root']) == path_key(self.load(session_id)['root']), '选图任务或目录不匹配')
            data = dict(data, format_version=4 if data.get('scope', {}).get('mode') == 'colors' else 3)
            return super().import_order(sid, data)
        return super().import_order(session_id, data)
