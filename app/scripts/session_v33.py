"""3.3 sessions: retain legacy layouts and recover tool-recorded color provenance."""
from __future__ import annotations

from pathlib import Path
import re

import catalog_data
import scope_v32
from image_zip import InputError, color_key, load_json
from image_validation import LEGACY_ERROR, inspect_image
from session_v3 import check_file, path_key, photo_inventory
from rename_files import durable_json
from session_v3 import Sessions as LegacySessions
from session_v32 import Sessions as BaseSessions

VERSION = "3.3.1"


def merge_product_candidates(plan):
    products = {label.casefold(): label for label in plan.get('merge_product_candidates', [])}
    # 3.4.4 discarded inferred SKUs from other folders when any source had a draft.
    # Old row labels can reveal a conflict, but cannot establish a SKU on their own.
    if products and plan.get('version') == '3.4.4':
        for row in plan['rows']:
            if row.get('product'):
                products.setdefault(row['product'].casefold(), row['product'])
    return sorted(products.values(), key=str.casefold)


def resolve_merge_product(catalog, candidates):
    if len(candidates) == 1:
        try:
            return catalog_data.resolve_product(catalog, candidates[0])
        except InputError:
            pass
    return ''


class Sessions(BaseSessions):
    version = VERSION

    def load(self, session_id):
        # Recover old false-negative rows only after verifying their recorded identity.
        # Keep the exact color, slot (including an intentional empty slot), order and scope.
        with self.lock:
            state = super().load(session_id)
            changed = False
            for row in state['files']:
                if row.get('preview_error') == LEGACY_ERROR:
                    path = check_file(row, self.allowed(state))
                    result = inspect_image(path)
                    row.update(supported=result['supported'], preview_error=result['preview_error'])
                    changed = True
            if changed:
                state['revision'] += 1
                self.persist(state)
            return state

    def persist(self, state):
        path = self.file(state['session_id'])
        old = load_json(path) if path.exists() else None
        state['scope'] = scope_v32.normalize(state.get('scope'), state)
        changed = old is None or scope_v32.signature(old) != scope_v32.signature(state)
        state['content_revision'] = (old.get('content_revision', old['revision']) if old else -1) + int(changed)
        state['tool_version'] = self.version
        state.setdefault('drag_behavior', 'insert')
        LegacySessions.persist(self, state)

    @property
    def hints_file(self):
        return self.workspace / 'color-hints-v33.json'

    def hints(self):
        return load_json(self.hints_file) if self.hints_file.exists() else {}

    @staticmethod
    def hint_key(name, digest):
        return str(name).casefold() + '|' + digest

    def remember_colors(self, rows, batch_id):
        hints = self.hints()
        for row in rows:
            key = self.hint_key(Path(row['destination']).name, row['sha256'])
            entry = hints.setdefault(key, {'colors': [], 'products': [], 'batches': []})
            for field, value in [('colors', row.get('color')), ('products', row.get('product')), ('batches', batch_id)]:
                if value and value not in entry[field]:
                    entry[field].append(value)
        durable_json(self.hints_file, hints)

    def color_hint(self, path, digest, hints=None):
        entry = (self.hints() if hints is None else hints).get(self.hint_key(Path(path).name, digest))
        if not entry:
            return None
        colors = {}
        for label in entry['colors']:
            if color_key(label):
                colors.setdefault(catalog_data.color_spelling(label), label)
        return {'color': next(iter(colors.values())) if len(colors) == 1 else None,
                'ambiguous': len(colors) > 1, 'products': entry.get('products', [])}

    def _merge_origin(self, root):
        root = Path(root).resolve()
        # The suffix limits the search. A matching destination is only a lookup key.
        match = re.search(r'-合并-\d{8}-\d{6}-([a-f0-9]{6})$', root.name)
        if match:
            for path in (self.workspace / 'prep-tasks-v33').glob('prep-*' + match[1] + '/task.json'):
                task = load_json(path)
                if (task['mode'] == 'merge' and task['status'] == 'merge-ready'
                        and path_key(task['destination']) == path_key(root)):
                    plan_path = path.with_name('plan.json')
                    if not plan_path.is_file():
                        return [], {}
                    plan = load_json(plan_path)
                    if plan['task_id'] == task['task_id'] and path_key(plan['destination']) == path_key(root):
                        return merge_product_candidates(plan), self._merge_inventory(root, plan, task)
                    return [], {}
        return None

    def _merge_inventory(self, root, plan, task):
        files = task.get('merge_output_files')
        if files is None:
            # Older tasks did not store copied-file identities outside the original draft.
            session_id = task.get('session_id')
            if not session_id or not self.file(session_id).is_file():
                return {}
            original = load_json(self.file(session_id))
            if path_key(original['root']) != path_key(root):
                return {}
            files = original['files']
        inventory = photo_inventory(files)
        planned = {path_key(row['destination']): (row['size'], row['sha256']) for row in plan['rows']}
        return inventory if {key: value[1:] for key, value in inventory.items()} == planned else {}

    def find_merge_products(self, root, rows):
        origin = self._merge_origin(root)
        if origin is not None:
            products, inventory = origin
            if len(rows) == len(inventory) and photo_inventory(rows, 'source') == inventory:
                return products
            return []
        return None

    def open_root(self, root, *, merge_products=None, merge_catalog_version=None, merge_output_files=None, **selection):
        with self.lock:
            inventory = None if merge_output_files is None else photo_inventory(merge_output_files)
            origin = self._merge_origin(root) if merge_products is None else None
            if origin is not None:
                merge_products, inventory = origin
            if merge_products is not None:
                catalog = self.catalog(merge_catalog_version)
                selection.update(product_override=resolve_merge_product(catalog, merge_products),
                                 catalog_version=catalog['version'], product_inventory=inventory)
            state = super().open_root(root, **selection)
            changed, products, warnings = False, set(), []
            hints = self.hints()
            for row in state['files']:
                hint = self.color_hint(row['source_path'], row['sha256'], hints)
                if hint:
                    if hint['ambiguous']:
                        row['color'] = None
                        warnings.append(Path(row['source_path']).name)
                    elif hint['color']:
                        row['color'] = hint['color']
                    products.update(hint['products'])
                    changed = True
            if changed:
                if merge_products is None and len(products) > 1:
                    state['product'] = ''
                elif merge_products is None and products and not state['product']:
                    try:
                        state['product'] = catalog_data.resolve_product(self.catalog(state['catalog_version']), products.pop())
                    except ValueError:
                        pass
                counters = {}
                for row in state['files']:
                    color = row['color']
                    key = catalog_data.color_spelling(color) if color else None
                    n = counters.get(key, 0) + 1 if key and row['supported'] else None
                    if n:
                        counters[key] = n
                    row['position'] = n if n and n <= 9 else None
                state['color_hint_warnings'] = warnings
                state['active_color'] = next((f['color'] for f in state['files'] if f['color']), None)
                self.persist(state)
            return state

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value['tool_version'] = VERSION
        return value
