"""3.3 sessions: retain legacy layouts and recover tool-recorded color provenance."""
from __future__ import annotations

from pathlib import Path
import re

import catalog_data
import scope_v32
from image_zip import InputError, PHOTO_EXT, color_key, load_json, require
from image_validation import LEGACY_ERROR, inspect_image
from session_v3 import check_file, infer_product, now, path_key, photo_inventory
from rename_files import durable_json
from session_v3 import Sessions as LegacySessions
from session_v32 import Sessions as BaseSessions

VERSION = "3.3.1"
SKU_CONFIRMATION_REQUIRED = '图片来源已变化或无法验证，请先明确款号或 seller SKU'
SKU_SUPERSEDED = '同一目录的其他草稿选择不同款号或图片证据已变化，请先明确款号或 seller SKU'


def merge_product_candidates(plan):
    if plan.get('merge_unresolved_sources'):
        return []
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


def _evidence_rows(rows):
    return [{key: row[key] for key in ('source_path', 'file_id', 'size', 'sha256')} for row in rows]


def _fingerprint(row):
    return tuple(row['file_id']), row['size'], row['sha256']


def _proof_covers(state, proof, allowed):
    current = {path_key(row['source_path']): row for row in state['files']}
    by_identity = {}
    for row in state['files']:
        by_identity.setdefault(_fingerprint(row), []).append(row)
    expected = set()
    inside = set()
    root = allowed[0]
    try:
        for row in proof['files']:
            key = path_key(row['source_path'])
            recorded = current.get(key)
            if recorded is None or _fingerprint(recorded) != _fingerprint(row):
                # A committed organize, suffix or undo may move an existing
                # image. Only its registered identity can account for the move.
                located = by_identity.get(_fingerprint(row), [])
                recorded = located[0] if len(located) == 1 else row
            path = check_file(recorded, allowed)
            key = path_key(path)
            if key in expected:
                return False
            expected.add(key)
            if path.resolve().is_relative_to(root):
                inside.add(key)
        if not current.keys() <= expected:
            return False
        if proof['full_root']:
            actual = [path_key(path) for path in root.rglob('*') if path.is_file() and path.suffix.lower() in PHOTO_EXT]
            return len(actual) == len(inside) and set(actual) == inside
    except (OSError, InputError):
        return False
    return True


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
            entry = hints.setdefault(key, {'colors': [], 'batches': []})
            for field, value in [('colors', row.get('color')), ('batches', batch_id)]:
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
                try:
                    task = load_json(path)
                    if task['mode'] != 'merge' or path_key(task['destination']) != path_key(root):
                        continue
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if task.get('status') != 'merge-ready':
                    return [], []
                try:
                    plan_path = path.with_name('plan.json')
                    plan = load_json(plan_path)
                    if plan['task_id'] == task['task_id'] and path_key(plan['destination']) == path_key(root):
                        return merge_product_candidates(plan), self._merge_inventory(root, plan, task)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                return [], []
            return [], []
        return None

    def _merge_inventory(self, root, plan, task):
        files = task.get('merge_output_files')
        if files is None:
            # Older tasks did not store copied-file identities outside the original draft.
            session_id = task.get('session_id')
            if not session_id or not self.file(session_id).is_file():
                return []
            original = load_json(self.file(session_id))
            if path_key(original['root']) != path_key(root):
                return []
            files = original['files']
        inventory = photo_inventory(files)
        planned = {path_key(row['destination']): (row['size'], row['sha256']) for row in plan['rows']}
        return _evidence_rows(files) if len(files) == len(planned) and {
            key: value[1:] for key, value in inventory.items()
        } == planned else []

    def find_merge_products(self, root, rows):
        origin = self._resolved_merge_origin(root)
        if origin is not None:
            products, files = origin
            inventory = photo_inventory(files)
            if len(rows) == len(files) and photo_inventory(rows, 'source') == inventory:
                return products
            return []
        return None

    def _confirmed_origin(self, root, inherited_products=(), *, automatic_product=None):
        key = path_key(root)
        latest = None
        ambiguous_legacy = False
        for path in self.session_paths():
            state = load_json(path)
            if path_key(state['root']) != key or state.get('input_mode') == 'selected-files':
                continue
            proof = state.get('product_proof')
            if not proof:
                if automatic_product is None and state['product']:
                    inferred = resolve_merge_product(self.catalog(state['catalog_version']), inherited_products)
                    ambiguous_legacy |= state['product'] != inferred
                continue
            if proof['kind'] != 'manual' or not proof['full_root']:
                continue
            if latest is None or proof['confirmed_at'] > latest['product_proof']['confirmed_at']:
                latest = state
        if latest is None:
            return ([], []) if ambiguous_legacy else None
        if self.has_unfinished_batch(latest['session_id']):
            return [], []
        product = self._verified_product(latest, latest['product_proof'])
        if not product:
            return [], []
        if automatic_product is not None:
            return None if product.casefold() == automatic_product.casefold() else ([], [])
        root = Path(root).resolve()
        files = [row for row in latest['files'] if Path(row['source_path']).resolve().is_relative_to(root)]
        return [product], _evidence_rows(files)

    def _resolved_merge_origin(self, root):
        origin = self._merge_origin(root)
        if origin is None:
            return None
        confirmed = self._confirmed_origin(root, origin[0])
        return confirmed if confirmed is not None else origin

    def _product_proof(self, state):
        if 'product_proof' in state:
            return state['product_proof']
        origin = self._merge_origin(state['root'])
        if origin is not None:
            products, files = origin
            product = resolve_merge_product(self.catalog(state['catalog_version']), products)
            return {'kind': 'merge', 'product': product, 'files': files, 'full_root': True}
        # Older drafts could inherit a whole-folder SKU from a single shared
        # photo. The hint is not evidence of confirmation for that draft.
        product = state['product']
        if product and product != infer_product(self.catalog(state['catalog_version']), Path(state['root']).name):
            hints = self.hints()
            for row in state['files']:
                basenames = {Path(row['source_path']).name, Path(row.get('origin_relative') or '').name}
                legacy_products = [name for basename in basenames
                                   for name in hints.get(self.hint_key(basename, row['sha256']), {}).get('products', [])]
                if any(product.casefold() == name.casefold() for name in legacy_products):
                    return {'kind': 'hint', 'product': '', 'files': [], 'full_root': False}
        return None

    def _verified_product(self, state, proof):
        product = state['product']
        if product and proof and (
                product != proof['product'] or not _proof_covers(state, proof, self.allowed(state))):
            return ''
        return product

    def _product_warning(self, state, proof):
        product = self._verified_product(state, proof)
        automatic = proof and proof['kind'] == 'merge'
        if not product and (state['product'] or automatic):
            return SKU_CONFIRMATION_REQUIRED
        if product and automatic and self._confirmed_origin(state['root'], automatic_product=product) is not None:
            return SKU_SUPERSEDED
        return None

    def check_product(self, state):
        warning = self._product_warning(state, self._product_proof(state))
        require(state['product'] and not warning, warning or '请先明确款号或 seller SKU')
        return state['product']

    def require_replacement_product(self, state, claimed):
        """Require a current, explicitly confirmed whole-folder SKU for a replacement draft."""
        proof = state.get('product_proof')
        require(proof and proof['kind'] == 'manual' and proof['full_root']
                and state.get('input_mode') != 'selected-files' and self._verified_product(state, proof),
                '补用草稿请先明确款号，运行 confirm-product --session <任务ID> --sku <款号>')
        require(not claimed or claimed == state['product'], '补用草稿的已确认款号与清单不同')

    def present_product(self, state):
        warning = self._product_warning(state, self._product_proof(state))
        if warning:
            return {**state, 'product': '', 'product_warning': warning}
        return state

    def merge_source_product(self, state, root):
        if path_key(state['root']) != path_key(root) or state.get('input_mode') == 'selected-files':
            return None
        proof = self._product_proof(state)
        if state['product'] and not self._product_warning(state, proof):
            return state['product']
        return '' if state['product'] or proof and proof['kind'] == 'manual' else None

    def update_product(self, state, payload, version):
        requested = payload.get('confirm_product')
        choice = {} if requested is False else payload
        product = super().update_product(state, choice, version)
        previous = state['product']
        if requested is True or choice.get('product', previous) != previous:
            require(isinstance(product, str), '请输入款号或 seller SKU')
            if product:
                product = catalog_data.resolve_product(self.catalog(version), product)
            require(not self.has_unfinished_batch(state['session_id']),
                    '请先恢复或完成旧批次，再重新确认款号')
            self.verify(state)
            state['product_proof'] = {
                'kind': 'manual', 'product': product, 'files': _evidence_rows(state['files']),
                'confirmed_at': now(),
                'full_root': state.get('input_mode') != 'selected-files',
            }
        elif product != previous:
            # A catalog switch can change canonical spelling while leaving
            # the claimed product and its previously accepted files intact.
            proof = self._product_proof(state)
            if proof and proof['product'] == previous:
                state['product_proof'] = {**proof, 'product': product}
        return product

    def confirm_product(self, session_id, product, revision=None):
        with self.lock:
            require(isinstance(product, str) and product.strip(), '请输入款号或 seller SKU')
            state = self.load(session_id)
            return self.update(session_id, {**state, 'revision': state['revision'] if revision is None else revision,
                                            'layout': state['files'], 'product': product.strip(), 'confirm_product': True})

    def has_unfinished_batch(self, session_id):
        return False

    def import_product(self, state, data):
        claimed = data.get('product')
        organize_only = data.get('action') == 'organize' or data.get('operation') == 'rename-only'
        if data.get('kind') == 'confirmed' and claimed and not organize_only:
            require(claimed == self.check_product(state), '清单款号与已确认款号不同，请按当前款号重新预览')
        return state['product']

    def open_root(self, root, *, merge_products=None, merge_catalog_version=None, merge_output_files=None, **selection):
        with self.lock:
            files = [] if merge_output_files is None else _evidence_rows(merge_output_files)
            origin = self._resolved_merge_origin(root) if merge_products is None else None
            if origin is not None:
                merge_products, files = origin
            if merge_products is not None:
                catalog = self.catalog(merge_catalog_version)
                selection.update(product_override=resolve_merge_product(catalog, merge_products),
                                 catalog_version=catalog['version'], product_inventory=photo_inventory(files),
                                 product_proof={'kind': 'merge', 'files': files, 'full_root': True})
            state = super().open_root(root, **selection)
            changed, warnings = False, []
            hints = self.hints()
            for row in state['files']:
                hint = self.color_hint(row['source_path'], row['sha256'], hints)
                if hint:
                    if hint['ambiguous']:
                        row['color'] = None
                        warnings.append(Path(row['source_path']).name)
                    elif hint['color']:
                        row['color'] = hint['color']
                    changed = True
            if changed:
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
