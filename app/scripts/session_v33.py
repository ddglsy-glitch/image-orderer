"""3.3 sessions: retain legacy layouts and recover tool-recorded color provenance."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re

import catalog_data
import scope_v32
import task_journal
from image_zip import InputError, PHOTO_EXT, color_key, load_json, require
from image_validation import LEGACY_ERROR, inspect_image
from path_identity import in_named_tree, named_path, same_named_location
from session_v3 import (CatalogUnavailable, DraftUnavailable, assign_opening_slots, check_file, empty_catalog, infer_product, is_drop_import_root, now, path_key, photo_inventory,
                        read_draft_record)
from rename_files import durable_json
from session_v3 import Sessions as LegacySessions
from session_v32 import Sessions as BaseSessions
from source_scan import recursive_files

VERSION = "3.3.1"
SKU_CONFIRMATION_REQUIRED = '图片来源已变化或无法验证，请先明确款号或 seller SKU'
SKU_SUPERSEDED = '同一目录的其他草稿选择不同款号或图片证据已变化，请先明确款号或 seller SKU'
MERGE_DIRECTORY = re.compile(r'-合并-\d{8}-\d{6}-([a-f0-9]{6})$')
LEGACY_FILE_ERROR = '原图片缺失或已改动，也可能暂时无法读取。恢复原文件后可重新打开任务。'
RECHECK_LEGACY_ERRORS = (LEGACY_ERROR, LEGACY_FILE_ERROR)
PRODUCT_EVIDENCE = ContextVar('product_evidence', default=None)


def merge_product_candidates(plan):
    if plan.get('merge_unresolved_sources'):
        return []
    products = set(plan.get('merge_product_candidates', []))
    # 3.4.4 discarded inferred SKUs from other folders when any source had a draft.
    # Old row labels can reveal a conflict, but cannot establish a SKU on their own.
    if products and plan.get('version') == '3.4.4':
        for row in plan['rows']:
            if row.get('product'):
                products.add(row['product'])
    return sorted(products, key=lambda product: (product.casefold(), product))


def resolve_merge_product(catalog, candidates, source_catalog=None):
    if len(candidates) == 1:
        try:
            return catalog_data.product_for_catalog_switch(source_catalog or {}, catalog, candidates[0])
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
            if in_named_tree(path.resolve(), root):
                inside.add(key)
        if not current.keys() <= expected:
            return False
        if proof['full_root']:
            actual = [path_key(path) for path in recursive_files(root, PHOTO_EXT)]
            return len(actual) == len(inside) and set(actual) == inside
    except (OSError, InputError):
        return False
    return True


class Sessions(BaseSessions):
    records_product_proof = True
    version = VERSION

    def product_evidence_paths(self):
        # Older engines can verify a selected photo's proof without opening
        # or editing newer selected-file drafts.
        yield from super().session_paths()
        yield from (self.workspace / 'sessions-selected-v34').glob('*/session.json')

    @contextmanager
    def use_product_evidence(self, drafts):
        """Share one read within a single decision, never across preview and delivery."""
        token = PRODUCT_EVIDENCE.set((self, tuple(drafts)))
        try:
            yield
        finally:
            PRODUCT_EVIDENCE.reset(token)

    def product_evidence_records(self, *, ignore_unavailable=False):
        selected = PRODUCT_EVIDENCE.get()
        if selected is not None and selected[0] is self:
            yield from selected[1]
            return
        for path in self.product_evidence_paths():
            try:
                yield read_draft_record(path)
            except DraftUnavailable:
                if not ignore_unavailable:
                    raise

    def _read_saved_draft(self, session_id):
        return super().load(session_id)

    def load(self, session_id):
        with self.lock:
            state = self._read_saved_draft(session_id)
            if not any(row.get('preview_error') in RECHECK_LEGACY_ERRORS for row in state['files']):
                return state
            with self.lock_root(state['root'], required=False) as owned:
                if not owned:
                    return state
                return self._repair_legacy_previews(self._read_saved_draft(session_id))

    def _repair_legacy_previews(self, state):
        # The caller holds the source lock. Preserve the exact saved layout.
        pending = [row for row in state['files'] if row.get('preview_error') in RECHECK_LEGACY_ERRORS]
        if not pending or self.has_unfinished_batch(state['session_id']):
            return state
        allowed = self.allowed(state)
        try:
            self.require_recovered_sources(allowed)
        except InputError:
            # The recorded path can be temporarily absent during an interrupted original-file move.
            return state
        changed = False
        for row in pending:
            try:
                path = check_file(row, allowed)
            except (InputError, OSError):
                supported, error = False, LEGACY_FILE_ERROR
            else:
                result = inspect_image(path)
                supported, error = result['supported'], result['preview_error']
            if (row['supported'], row['preview_error']) != (supported, error):
                row.update(supported=supported, preview_error=error)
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
        with task_journal.transaction(self.hints_file):
            hints = self.hints()
            for row in rows:
                color, candidates = row.get('color'), row.get('color_candidates', [])
                if not color and not candidates:
                    continue
                key = self.hint_key(Path(row['destination']).name, row['sha256'])
                entry = hints.setdefault(key, {'colors': [], 'batches': []})
                batch = entry.setdefault('color_batches', {}).setdefault(batch_id, {'colors': [], 'candidates': []})
                if color:
                    batch['colors'] = list(dict.fromkeys([*batch['colors'], color]))
                else:
                    batch['candidates'] = list(dict.fromkeys([*batch['candidates'], *candidates]))
            durable_json(self.hints_file, hints)

    def forget_colors(self, rows, batch_id):
        # Rollback can remove only the failed batch's own contributions.
        with task_journal.transaction(self.hints_file):
            hints = self.hints()
            changed = False
            for row in rows:
                key = self.hint_key(Path(row['destination']).name, row['sha256'])
                entry = hints.get(key, {})
                batches = entry.get('color_batches', {})
                if batch_id not in batches:
                    continue
                batches.pop(batch_id)
                if not batches:
                    entry.pop('color_batches')
                if not entry or entry == {'colors': [], 'batches': []}:
                    hints.pop(key)
                changed = True
            if changed:
                durable_json(self.hints_file, hints)

    def color_hint(self, path, digest, hints=None, *, batches_cache=None):
        entry = (self.hints() if hints is None else hints).get(self.hint_key(Path(path).name, digest))
        if not entry:
            return None
        colors, candidates = {}, {}
        batches_cache = {} if batches_cache is None else batches_cache

        def unknown_or_suffix(batch_id):
            if batch_id not in batches_cache:
                batches_cache[batch_id] = self._suffix_color_batch(batch_id)
            # A merge's colors come from its exact output receipt.
            return batches_cache[batch_id] is not False

        batches = [batch for batch_id, batch in entry.get('color_batches', {}).items() if unknown_or_suffix(batch_id)]
        legacy = entry.get('colors', [])
        if legacy and entry.get('batches') and not any(map(unknown_or_suffix, entry['batches'])):
            legacy = []
        labels = [*legacy, *(label for batch in batches for label in batch['colors'])]
        for label in labels:
            if color_key(label):
                colors.setdefault(catalog_data.color_spelling(label), label)
        color = next(iter(colors.values())) if len(colors) == 1 else None
        if color is None:
            candidates = dict(colors)
            for batch in batches:
                for label in batch['candidates']:
                    candidates.setdefault(catalog_data.color_spelling(label), label)
        return {'color': color,
                'ambiguous': bool(candidates), 'color_candidates': list(candidates.values()),
                'products': entry.get('products', [])}

    def _merge_record(self, root):
        # The suffix limits the search. The plan and task must both own the exact destination.
        match = MERGE_DIRECTORY.search(root.name)
        if not match:
            return None
        for path in (self.workspace / 'prep-tasks-v33').glob('prep-*' + match[1] + '/task.json'):
            try:
                task = load_json(path)
                if task['mode'] != 'merge' or path_key(task['destination']) != path_key(root):
                    continue
                if task['status'] == 'merge-ready' and task['task_id'] == path.parent.name:
                    plan = load_json(path.with_name('plan.json'))
                    if plan['task_id'] == task['task_id'] and path_key(plan['destination']) == path_key(root):
                        return plan, self._merge_inventory(Path(plan['destination']), plan, task)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return None

    def _merge_origin(self, root):
        root = Path(root).resolve()
        if is_drop_import_root(root, self.workspace):
            return [], [], None
        if not MERGE_DIRECTORY.search(root.name):
            return None
        record = self._merge_record(root)
        if not record:
            return [], [], None
        plan, files = record
        version = plan.get('merge_exact_catalog_version') or plan.get('merge_catalog_version')
        return merge_product_candidates(plan), files, version

    def _merged_originals(self, root):
        record = self._merge_record(root)
        if not record:
            return {}
        plan, files = record
        destination = Path(plan['destination'])
        sources = [Path(source) for source in plan['sources']]
        by_destination = {path_key(row['destination']): row for row in plan['rows']}
        originals = {}
        approved_at = plan.get('created_at')
        if not isinstance(approved_at, str) or not approved_at:
            return originals
        for copied in files:
            path = Path(copied['source_path'])
            row = by_destination[path_key(path)]
            source = Path(row['source'])
            file_id = row.get('file_id')
            container = next((folder for folder in sources if source.is_relative_to(folder)), None)
            if (path.parent == destination and source.is_absolute() and container is not None
                    and isinstance(file_id, list) and len(file_id) == 2 and all(type(value) is int for value in file_id)):
                context = container, plan.get('merge_catalog_version')
                originals[self._source_identity(path, copied)] = source, _fingerprint(row), approved_at, context
        return originals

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
            products, files, version = origin
            inventory = photo_inventory(files)
            if len(rows) == len(files) and photo_inventory(rows, 'source') == inventory:
                return [(product, version) for product in products]
            return []
        return None

    def _root_drafts(self, root, *, include_selections=False, ignore_unavailable=False):
        for state in self.product_evidence_records(ignore_unavailable=ignore_unavailable):
            if same_named_location(state['root'], root) and (include_selections or state.get('input_mode') != 'selected-files'):
                yield state

    def _manual_root_drafts(self, root):
        for state in self._root_drafts(root):
            proof = state.get('product_proof')
            if proof and proof.get('kind') == 'manual' and proof.get('full_root'):
                yield state

    def _latest_manual_draft(self, root):
        return max(self._manual_root_drafts(root),
                   key=lambda state: state['product_proof']['confirmed_at'], default=None)

    def _confirmed_whole_product(self, state):
        if self.has_unfinished_batch(state['session_id']):
            return ''
        return self._verified_product(state, state['product_proof'])

    def _confirmed_origin(self, root, inherited_products=(), *, inherited_version=None, automatic_state=None):
        latest = None
        ambiguous_legacy = False
        for state in self._root_drafts(root):
            proof = state.get('product_proof')
            if not proof:
                if automatic_state is None and state['product']:
                    inferred = self._resolve_inherited_product(self.catalog(state['catalog_version']),
                                                               inherited_products, inherited_version)
                    ambiguous_legacy |= state['product'] != inferred
                continue
            if proof['kind'] != 'manual' or not proof['full_root']:
                continue
            if latest is None or proof['confirmed_at'] > latest['product_proof']['confirmed_at']:
                latest = state
        if latest is None:
            return ([], [], None) if ambiguous_legacy else None
        product = self._confirmed_whole_product(latest)
        if not product:
            return [], [], None
        product, version = self.product_evidence(latest, product)
        if automatic_state is not None:
            return None if self.same_product(automatic_state, product, version) else ([], [], None)
        root = Path(root).resolve()
        files = [row for row in latest['files'] if in_named_tree(Path(row['source_path']).resolve(), root)]
        return [product], _evidence_rows(files), version

    def _resolved_merge_origin(self, root):
        origin = self._merge_origin(root)
        if origin is None:
            return None
        confirmed = self._confirmed_origin(root, origin[0], inherited_version=origin[2])
        return confirmed if confirmed is not None else origin

    def _product_proof(self, state):
        if 'product_proof' in state:
            return state['product_proof']
        origin = self._merge_origin(state['root'])
        if origin is not None:
            products, files, version = origin
            product = self._resolve_inherited_product(self.catalog(state['catalog_version']), products, version)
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

    def _supplement_warning(self, state, proof, selected_ids=None, *, merge_only=False, nested_ids=None):
        if not state['product']:
            return None
        rows = [row for row in state['files'] if selected_ids is None or row['id'] in selected_ids]
        selected = {_fingerprint(row): row.get('drop_origin') for row in rows}
        target = Path(state['root']).resolve()
        target_key = path_key(state['root'])
        links_by_source = {}
        for row in rows:
            relative = row.get('origin_relative')
            discovered = (target / relative if relative else Path(row['source_path'])).resolve()
            image = _fingerprint(row)
            if discovered.is_relative_to(target) and (nested_ids is None or row['id'] in nested_ids):
                links_by_source.setdefault(target_key, []).append((image, image, 'selected', ''))
            for parent in discovered.parents:
                if parent == target or not parent.is_relative_to(target):
                    break
                links_by_source.setdefault(path_key(parent), []).append((image, image, 'nested', ''))
        destination_proof = proof if proof and proof['kind'] == 'manual' else None
        destination_evidence = self.product_evidence(state, state['product'])
        source_proofs = []
        drafts = []
        for draft in self.product_evidence_records():
            drafts.append(draft)
            candidate = draft.get('product_proof')
            key = path_key(draft['root'])
            if key == target_key:
                if draft['session_id'] != state['session_id']:
                    for row in draft['files']:
                        if row.get('drop_origin'):
                            fingerprint = _fingerprint(row)
                            if fingerprint in selected and not selected[fingerprint]:
                                selected[fingerprint] = row['drop_origin']
                    if (candidate and candidate['kind'] == 'manual'
                            and (not candidate['full_root'] or proof and proof['kind'] == 'manual')):
                        source_proofs.append((key, candidate, self.product_evidence(draft, candidate['product'])))
                if (not proof or proof['kind'] != 'manual') and candidate and candidate['kind'] == 'manual' and candidate['full_root']:
                    if (not destination_proof or candidate['confirmed_at'] > destination_proof['confirmed_at']):
                        destination_proof = candidate
                        destination_evidence = self.product_evidence(draft, candidate['product'])
            elif candidate and candidate['kind'] == 'manual':
                source_proofs.append((key, candidate, self.product_evidence(draft, candidate['product'])))
        if destination_proof and not self.same_product(state, *destination_evidence):
            destination_proof = None
        accepted = {_fingerprint(row) for row in destination_proof['files']} if destination_proof else set()
        original_kind = 'merge' if MERGE_DIRECTORY.search(target.name) else 'archive'
        sources = [(self._source_identity(row['source_path'], row), None, _fingerprint(row),
                    'supplement' if selected[_fingerprint(row)] else original_kind) for row in rows]
        for copied, origin in selected.items():
            if origin:
                path = Path(origin['source_path'])
                sources.append((self._source_identity(path, origin), path, copied, 'supplement'))
        lineage = self._registered_source_lineage(drafts, {source for source, *_ in sources})
        for source, origin, copied, kind in sources:
            if merge_only and kind != 'merge':
                continue
            origins = list(lineage.get(source, ()))
            if origin is not None:
                origins.append((origin, source[1], '', None))
            for path, fingerprint, after, _ in origins:
                for parent in path.parents:
                    links_by_source.setdefault(path_key(parent), []).append((fingerprint, copied, kind, after))
        claims, before_merge = {}, {}
        for key, candidate, evidence in source_proofs:
            links = links_by_source.get(key)
            if not links:
                continue
            originals = {_fingerprint(row) for row in candidate['files']}
            product, version = evidence
            different_case_product = (product and product != state['product']
                                      and product.casefold() == state['product'].casefold()
                                      and not self.same_product(state, product, version))
            for original, image, kind, after in links:
                if merge_only and kind != 'merge':
                    continue
                if original not in originals:
                    continue
                if candidate['confirmed_at'] <= after and not different_case_product:
                    previous = before_merge.get(image)
                    if previous is None or candidate['confirmed_at'] > previous[0]:
                        before_merge[image] = candidate['confirmed_at'], evidence
                    continue
                previous = claims.get(image)
                if previous is None or candidate['confirmed_at'] > previous[0]['confirmed_at']:
                    source_kind = 'whole' if kind == 'selected' and candidate['full_root'] else kind
                    claims[image] = candidate, source_kind, evidence
        conflicts = set()
        kinds = set()
        for image, (candidate, kind, evidence) in claims.items():
            product, version = evidence
            if not product or self.same_product(state, product, version):
                continue
            if destination_proof and image in accepted and destination_proof['confirmed_at'] > candidate['confirmed_at']:
                continue
            conflicts.add(product)
            kinds.add(kind)
        if conflicts:
            products = '、'.join(sorted(conflicts, key=str.casefold))
            if 'nested' in kinds:
                source = '子目录中有图片已确认属于'
            elif 'whole' in kinds:
                source = '同目录整夹草稿中有图片已确认属于'
            elif 'selected' in kinds:
                source = '同目录选图中有图片已确认属于'
            elif 'merge' in kinds:
                source = '合并原图已确认属于'
            elif 'archive' in kinds:
                source = '备用图片的原件已确认属于'
            else:
                source = '补图来源已经确认'
            return f'{source}其他款号（{products}），请核对并重新确认款号'
        inferred_ids = selected_ids if nested_ids is None else nested_ids
        if inferred_ids is not None and not merge_only:
            covered = accepted | claims.keys() | {image for image, (_, evidence) in before_merge.items()
                                                  if self.same_product(state, *evidence)}
            unclaimed = [row for row in rows if row['id'] in inferred_ids and _fingerprint(row) not in covered]
            nested = self._nested_inferred_conflicts(state, unclaimed, drafts, lineage)
            if nested:
                products = '、'.join(sorted(nested, key=str.casefold))
                return f'子目录中有本次出包图片属于其他款号（{products}），请核对并重新确认款号'
        return None

    def _nested_inferred_conflicts(self, state, rows, drafts, lineage):
        target = Path(state['root']).resolve()
        current_version = state['catalog_version']
        sources = {}
        for row in rows:
            relative = row.get('origin_relative')
            path = (target / relative if relative else Path(row['source_path'])).resolve()
            if path.parent != target and path.is_relative_to(target):
                sources.setdefault((target, current_version), {})[self._source_identity(path, row)] = path
            for original, fingerprint, _, context in lineage.get(self._source_identity(row['source_path'], row), ()):
                if context:
                    locations = sources.setdefault(context, {})
                    locations[(path_key(original), fingerprint)] = original

        conflicts = set()
        for (root, version), locations in sources.items():
            try:
                catalog = self.catalog(version or current_version)
            except InputError:
                catalog = self.catalog(current_version)
            for product, witness in self.nested_source_products(root, locations, drafts, catalog).values():
                if not self.same_product(state, product, witness):
                    conflicts.add(product)
        return conflicts

    def nested_source_products(self, root, locations, drafts, catalog):
        """Find the closest catalog-backed subdirectory for each exact source photo."""
        if not locations:
            return {}
        root = named_path(Path(root).resolve())

        # A verified spelling from an already opened, genuine source folder can
        # survive switching the parent to a report that no longer lists it.
        preserved = {}
        for draft in sorted(drafts, key=lambda record: record.get('created_at', ''), reverse=True):
            child = named_path(Path(draft['root']).resolve())
            if (child == root or not child.is_relative_to(root) or not draft['product']
                    or draft.get('input_mode') == 'selected-files' or draft.get('product_proof')):
                continue
            matches = {self._source_identity(row['source_path'], row) for row in draft['files']} & locations.keys()
            if not matches:
                continue
            try:
                previous = self.catalog(draft['catalog_version'])
                if infer_product(previous, child.name) != draft['product']:
                    continue
                evidence = self.product_evidence(draft, draft['product'])
            except InputError:
                continue
            for location in matches:
                preserved.setdefault((child, location), evidence)

        found = {}
        folder_products = {}
        for key, path in locations.items():
            path = named_path(path)
            if not path.is_relative_to(root):
                continue
            for parent in path.parents:
                if parent == root:
                    break
                evidence = preserved.get((parent, key))
                if evidence is None:
                    if parent not in folder_products:
                        folder_products[parent] = infer_product(catalog, parent.name), catalog['version']
                    evidence = folder_products[parent]
                if evidence[0]:
                    found[key] = evidence
                    break
        return found

    @staticmethod
    def _source_identity(path, row):
        return path_key(path), _fingerprint(row)

    def _recorded_source_links(self, registered, allowed_by_draft):
        archived, copied = set(), set()
        for draft, row in registered:
            current = Path(row['source_path'])
            if not current.is_absolute() or current.resolve() != current:
                continue
            key = id(draft)
            if key not in allowed_by_draft:
                root, *archives = self.allowed(draft)
                allowed_by_draft[key] = root, archives
            root, archives = allowed_by_draft[key]
            fingerprint = _fingerprint(row)
            if not current.is_relative_to(root):
                relative = Path(row.get('origin_relative') or '')
                if relative.anchor or not relative.parts or '..' in relative.parts:
                    continue
                origin = root / relative
                matching = [archive for archive in archives if current.parent == archive / relative.parent]
                if len(matching) != 1 or origin.resolve() != origin:
                    continue
                archived.add((origin, fingerprint))
            origin = row.get('drop_origin')
            if origin:
                path = Path(origin.get('source_path') or '')
                file_id = origin.get('file_id')
                if (path.is_absolute() and path.resolve() == path and isinstance(file_id, list) and len(file_id) == 2
                        and all(type(value) is int for value in file_id)
                        and origin.get('size') == row['size'] and origin.get('sha256') == row['sha256']):
                    copied.add((path, _fingerprint(origin)))
        require(len(archived) <= 1 and len(copied) <= 1, '图片来源记录不一致，请重新确认款号')
        return archived | copied

    def _registered_source_lineage(self, drafts, sources):
        """Follow only recorded moves and copies with bound paths and fingerprints."""
        records = {}
        for draft in drafts:
            merged = MERGE_DIRECTORY.search(Path(draft['root']).name)
            for row in draft['files']:
                if merged or draft.get('archive_roots') or row.get('drop_origin'):
                    key = self._source_identity(row['source_path'], row)
                    records.setdefault(key, []).append((draft, row))

        merge_cache = {}

        def merged_originals(key, registered):
            # A committed rename inside a merged folder keeps origin_relative
            # and the copied inode. Match that registered destination as well.
            candidates = {key}
            for draft, row in registered:
                root = Path(draft['root'])
                relative = Path(row.get('origin_relative') or '')
                if (MERGE_DIRECTORY.search(root.name) and Path(row['source_path']).parent == root
                        and not relative.anchor and len(relative.parts) == 1 and relative.name not in {'.', '..'}):
                    candidates.add(self._source_identity(root / relative, row))
            found = set()
            for candidate in candidates:
                root = Path(candidate[0]).parent
                if MERGE_DIRECTORY.search(root.name):
                    root_key = path_key(root)
                    if root_key not in merge_cache:
                        merge_cache[root_key] = self._merged_originals(root)
                    if origin := merge_cache[root_key].get(candidate):
                        found.add(origin)
            require(len(found) <= 1, '合并图片来源记录不一致，请重新确认款号')
            return found

        edges, origins, allowed_by_draft = {}, {}, {}
        for source in sources:
            pending = [(source, '')]
            earliest = {source: ''}
            found = {}
            while pending:
                current, after = pending.pop()
                if earliest[current] != after:
                    continue
                if current not in edges:
                    registered = records.get(current, ())
                    moves_and_drops = {(*origin, '', None) for origin in self._recorded_source_links(registered, allowed_by_draft)}
                    edges[current] = moves_and_drops | merged_originals(current, registered)
                for path, fingerprint, merged_at, context in edges[current]:
                    # The closest merge to the original already accounted for earlier evidence.
                    required_after = merged_at or after
                    entry = path_key(path), fingerprint
                    if entry in earliest and earliest[entry] <= required_after:
                        continue
                    earliest[entry] = required_after
                    pending.append((entry, required_after))
                    found[entry] = path, fingerprint, required_after, context
            if found:
                origins[source] = list(found.values())
        return origins

    def manual_source_claims(self, rows, *, include_full=True, include_catalog_version=False, include_pre_merge=False):
        """Find the latest manual claim for each exact original in the source rows."""
        sources = {self._source_identity(row['source'], row): Path(row['source']).resolve() for row in rows}
        drafts = list(self.product_evidence_records())
        lineage = self._registered_source_lineage(drafts, sources)
        by_fingerprint = {}
        for source, path in sources.items():
            for origin, fingerprint, after, _ in [(path, source[1], '', None), *lineage.get(source, ())]:
                by_fingerprint.setdefault(fingerprint, []).append((source[0], origin, after))
        claims = {}
        for draft in drafts:
            proof = draft.get('product_proof')
            if not proof or proof['kind'] != 'manual' or (proof['full_root'] and not include_full):
                continue
            root = Path(draft['root']).resolve()
            evidence = self.product_evidence(draft, proof['product'])
            for row in proof['files']:
                matches = by_fingerprint.get(_fingerprint(row))
                if not matches or not in_named_tree(Path(row['source_path']).resolve(), root):
                    continue
                for key, source, after in matches:
                    if not in_named_tree(source, root):
                        continue
                    if proof['confirmed_at'] <= after and not include_pre_merge and not (
                            include_catalog_version and self._distinct_source_spelling(*evidence)):
                        continue
                    previous = claims.get(key)
                    if previous is None or proof['confirmed_at'] > previous[0]['confirmed_at']:
                        claims[key] = proof, root, evidence
        result = {}
        for key, (proof, root, (product, version)) in claims.items():
            if not product:
                continue
            value = {'product': proof['product'], 'root': str(root), 'full_root': proof['full_root']}
            if include_catalog_version:
                value.update(product=product, catalog_version=version)
            result[key] = value
        return result

    def check_legacy_package_sources(self, product, version, rows):
        try:
            catalog = self.catalog(version)
        except InputError:
            catalog = {}  # Temporary mappings can outlive the original report.
        if product not in catalog.get('products', {}):
            product = catalog.get('sku_lookup', {}).get(product, {}).get('spu') or product
        state = {'product': product, 'catalog_version': version}
        # An offline order does not carry the product decisions already made by a merge.
        claims = self.manual_source_claims(rows, include_catalog_version=True, include_pre_merge=True)
        conflicts = {claim['product'] for claim in claims.values()
                     if not self.same_product(state, claim['product'], claim['catalog_version'])}
        if conflicts:
            names = '、'.join(sorted(conflicts, key=str.casefold))
            raise InputError(f'旧清单的入包图片已确认属于其他款号（{names}），请在当前图序草稿核对款号后重新预览')

    def _product_warning(self, state, proof, *, selected_ids=None):
        conflicts = state.get('drop_product_conflicts') or (proof or {}).get('drop_product_conflicts')
        if conflicts:
            products = sorted({row['product'] for row in conflicts}, key=str.casefold)
            return '补图来源款号与当前款号不同（' + '、'.join(products) + '），请核对并重新确认款号'
        product = self._verified_product(state, proof)
        derived = proof and proof['kind'] in {'merge', 'inherited'}
        if not product and (state['product'] or derived):
            return SKU_CONFIRMATION_REQUIRED
        if not product or (proof and not derived):
            return self._supplement_warning(state, proof, nested_ids=selected_ids)

        # Both the latest whole-folder SKU and file provenance depend on the
        # same drafts. Re-read on the next check, including the final one.
        with self.use_product_evidence(self.product_evidence_records()):
            if proof and proof['kind'] == 'merge':
                if self._confirmed_origin(state['root'], automatic_state=state) is not None:
                    return SKU_SUPERSEDED
            else:
                manual = self._latest_manual_draft(state['root'])
                if manual is not None and not self.same_product(
                        state, *self.product_evidence(manual, self._confirmed_whole_product(manual))):
                    return SKU_SUPERSEDED
            return self._supplement_warning(state, proof, nested_ids=selected_ids)

    def excel_mapping_product(self, state, catalog):
        product = state['product']
        exact = bool(self._exact_product_catalog_version(state, catalog))
        if exact:
            require(product in catalog['products'], f'商品报告缺少已确认的精确款号 {product}，请重新确认款号')
            return product, True
        return catalog_data.resolve_product(catalog, product), False

    def draft_mapping_product(self, state, catalog, requested=None, *,
                              mismatch='指定款号与当前草稿不同，请核对 --sku 或先确认草稿款号'):
        product, exact = self.excel_mapping_product(state, catalog)
        if requested is None:
            return product, exact
        requested = requested.strip()
        require(requested, '请输入款号或 seller SKU')
        if requested != product:
            if exact:
                require(requested.casefold() != product.casefold(), mismatch)
                witness = self._exact_product_catalog_version(state, catalog)
                if witness != catalog['version']:
                    historical = self.catalog(witness)
                    if requested in historical['sku_lookup']:
                        require(catalog_data.resolve_product(historical, requested) == product, mismatch)
            require(catalog_data.resolve_product(catalog, requested) == product, mismatch)
        return product, exact

    def _resolve_inherited_product(self, catalog, products, source_version):
        try:
            previous = self.catalog(source_version) if source_version and products else None
            return resolve_merge_product(catalog, products, previous)
        except InputError:
            return ''

    def same_product(self, state, candidate, source_version=None):
        product = state['product']
        if not candidate or not product:
            return False
        if candidate == product:
            return True
        try:
            catalog = self.catalog(state['catalog_version'])
            if candidate.casefold() == product.casefold() and self._exact_product_catalog_version(state, catalog):
                return False
            return self.resolve_source_product(catalog, candidate, source_version) == product
        except InputError:
            return False

    def check_retry_product(self, state, approved_at, *, selected_ids=None):
        # Preserve the frozen batch when an unrelated photo was added. Only a
        # newer, verified whole-folder choice can supersede an automatic SKU.
        proof = self._product_proof(state)
        warning = self._supplement_warning(state, proof, selected_ids)
        require(not warning, warning)
        if not approved_at or not state['product'] or proof and proof['kind'] == 'manual':
            return
        ordered = sorted(self._manual_root_drafts(state['root']),
                         key=lambda draft: draft['product_proof']['confirmed_at'], reverse=True)
        for draft in ordered:
            if draft['product_proof']['confirmed_at'] <= approved_at:
                break
            product = self._confirmed_whole_product(draft)
            if product:
                require(self.same_product(state, *self.product_evidence(draft, product)),
                        SKU_SUPERSEDED + '，再按新款号重新预览')
                break

    def check_mapping_colors(self, state, mapping, colors, source):
        if not isinstance(mapping, dict):
            return
        names = [row['color'] for row in state['files'] if row['color']] + state['extra_colors']
        if state['catalog_version']:
            products = self.catalog(state['catalog_version'])['products']
            names.extend(products.get(state['product'], {}).get('colors', {}))
        variants = {}
        for name in names:
            variants.setdefault(color_key(name), set()).add(catalog_data.color_spelling(name))
        exact = {catalog_data.color_spelling(name) for name in mapping if isinstance(name, str)}
        for color in colors:
            if len(variants.get(color_key(color), ())) > 1:
                require(catalog_data.color_spelling(color) in exact,
                        source + '的颜色存在标点冲突，请按实际名称填写：' + color)

    def supplement_source_product(self, root, catalog):
        manual = self._latest_manual_draft(root)
        if manual is not None:
            return self.product_evidence(manual, self._confirmed_whole_product(manual))
        origin = self._resolved_merge_origin(root)
        if origin is None:
            return infer_product(catalog, root.name), catalog['version']
        products, files, version = origin
        proof = {'files': files, 'full_root': True}
        if len(products) == 1 and files and _proof_covers({'files': files}, proof, [root]):
            return products[0], version
        return '', version

    def registered_supplement_sources(self, rows):
        # A child-only drop can use a registered whole-folder draft, but a
        # product-looking name on an unregistered ancestor proves nothing.
        pending = {path_key(row['source_path']): _fingerprint(row) for row in rows}
        ancestors = {path_key(parent) for row in rows for parent in Path(row['source_path']).parents}
        drafts_by_root = {}
        for draft in self.product_evidence_records():
            if path_key(draft['root']) in ancestors and draft.get('input_mode') != 'selected-files':
                drafts_by_root.setdefault(Path(draft['root']), []).append(draft)
        sources = {}
        for root in sorted(drafts_by_root, key=lambda candidate: -len(candidate.parts)):
            drafts = drafts_by_root[root]
            manual = [draft for draft in drafts if (draft.get('product_proof') or {}).get('kind') == 'manual']
            candidates = [max(manual, key=lambda draft: draft['product_proof']['confirmed_at'])] if manual else drafts
            for draft in candidates:
                matched = {path_key(row['source_path']) for row in draft['files']
                           if pending.get(path_key(row['source_path'])) == _fingerprint(row)
                           and in_named_tree(row['source_path'], root)}
                if not matched or self.has_unfinished_batch(draft['session_id']):
                    continue
                try:
                    product = self.merge_source_product(draft, root)
                    if not product:
                        continue
                    proof = self._product_proof(draft)
                    if proof is not None and not proof['full_root']:
                        continue
                    if proof is None:
                        inferred = infer_product(self.catalog(draft['catalog_version']), root.name)
                        if not self.same_product(draft, inferred):
                            continue
                        self.verify(draft)
                except (OSError, InputError):
                    continue
                sources[root] = self.product_evidence(draft, product)
                for path in matched:
                    pending.pop(path)
                break
            if not pending:
                break
        return sources

    def check_product(self, state, *, selected_ids=None):
        warning = self._product_warning(state, self._product_proof(state), selected_ids=selected_ids)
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
        if (not state['product'] and state.get('product_warning')
                and (state.get('product_proof') or {}).get('kind') == 'merge'):
            return state
        try:
            warning = self._product_warning(state, self._product_proof(state))
        except (CatalogUnavailable, DraftUnavailable) as exc:
            warning = f'款号依据暂时无法核对。{exc}'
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
            self.record_manual_product(state, product, version)
        return product

    def record_manual_product(self, state, product, version):
        require(not self.has_unfinished_batch(state['session_id']),
                '请先恢复或完成旧批次，再重新确认款号')
        self.verify(state)
        witness = None
        if product and product == state['product']:
            old = self.catalog(state['catalog_version']) if state['catalog_version'] else {}
            witness = self._exact_product_catalog_version(state, old)
        state['product_proof'] = {
            'kind': 'manual', 'product': product, 'files': _evidence_rows(state['files']),
            'confirmed_at': now(), 'confirmed_product': product, 'confirmed_catalog_version': version,
            'full_root': state.get('input_mode') != 'selected-files',
        }
        if witness:
            state['exact_product_catalog_version'] = witness
        else:
            state.pop('exact_product_catalog_version', None)
        if product:
            state.pop('drop_product_conflicts', None)

    def confirm_product(self, session_id, product, revision=None):
        with self.lock, self.lock_session(session_id):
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

    def _opening_drop_conflicts(self, root, *, ignore_unavailable=False):
        conflicts = next((state['drop_product_conflicts'] for state in self._root_drafts(
            root, include_selections=True, ignore_unavailable=ignore_unavailable) if state.get('drop_product_conflicts')), None)
        if conflicts:
            return {'kind': 'inherited', 'files': [], 'full_root': True, 'drop_product_conflicts': conflicts}
        return None

    def preparation_catalog(self, version=None):
        """File preparation may continue with verified file evidence when a report is unreadable."""
        try:
            return self.catalog(version), None
        except CatalogUnavailable as exc:
            return empty_catalog(), str(exc)

    def _opening_product(self, root, merge_products, merge_catalog_version, merge_output_files, catalog_version,
                         merge_exact_catalog_version=None):
        files = [] if merge_output_files is None else _evidence_rows(merge_output_files)
        origin = self._resolved_merge_origin(root) if merge_products is None else None
        source_version = merge_exact_catalog_version or merge_catalog_version
        if origin is not None:
            merge_products, files, source_version = origin
        if merge_products is not None:
            catalog, error = self.preparation_catalog(merge_catalog_version)
            if error and merge_catalog_version:
                # Preserve the frozen report reference even if recovery happens during an outage.
                catalog = {**catalog, 'version': merge_catalog_version}
            product = self._resolve_inherited_product(catalog, merge_products, source_version) if not error else ''
            return dict(product_override=product, opening_catalog=catalog,
                        catalog_version=catalog['version'], product_inventory=photo_inventory(files),
                        product_proof={'kind': 'merge', 'files': files, 'full_root': True,
                                       'confirmed_product': merge_products[0] if len(merge_products) == 1 else '',
                                       'confirmed_catalog_version': source_version})
        manual = self._latest_manual_draft(root)
        if manual is not None:
            product = self._confirmed_whole_product(manual)
            root_path = Path(root).resolve()
            files = _evidence_rows(row for row in manual['files']
                                   if in_named_tree(Path(row['source_path']).resolve(), root_path))
            catalog = self.catalog(catalog_version)
            product, source_version = self.product_evidence(manual, product)
            return dict(product_override=self._resolve_inherited_product(catalog, [product], source_version) if product else '',
                        catalog_version=catalog['version'], product_inventory=photo_inventory(files),
                        product_proof={'kind': 'inherited', 'files': files, 'full_root': True,
                                       'confirmed_product': product, 'confirmed_catalog_version': source_version})
        conflict_proof = self._opening_drop_conflicts(root)
        return dict(product_override='', product_proof=conflict_proof) if conflict_proof else {}

    def _saved_manual_colors(self, rows, *, path_field):
        wanted = {self._source_identity(row[path_field], row) for row in rows}
        if not wanted:
            return {}
        colors = {}
        for path in self.session_paths():
            try:
                draft = read_draft_record(path)
            except DraftUnavailable:
                continue
            for row in draft['files']:
                selected_at = row.get('color_selected_at')
                if not selected_at:
                    continue
                key = self._source_identity(row['source_path'], row)
                if key in wanted and (key not in colors or selected_at > colors[key][0]):
                    colors[key] = selected_at, row['color']
        return colors

    def _suffix_color_batch(self, batch_id):
        if not re.fullmatch(r'prep-[0-9a-f]{24}', batch_id):
            return None
        job = self.workspace / 'prep-tasks-v33' / batch_id
        try:
            task = load_json(job / 'task.json')
            if task['task_id'] == batch_id and task['mode'] == 'merge':
                return False
            if (task['task_id'] != batch_id or task['mode'] != 'suffix'
                    or task['status'] not in {'renamed', 'running', 'prepare-failed'}):
                return None
            plan = load_json(job / 'plan.json')
            record = load_json(job / 'rename-record.json')
            if (plan['task_id'] != batch_id or plan['mode'] != 'suffix'
                    or plan['destination'] != task['destination']
                    or not plan['sources'] == record['allowed_roots'] == [task['destination']]
                    or record['format'] != 'glassbox-suffix-record' or record['format_version'] != 3
                    or record['status'] != 'applied'):
                return None
            moves = {(entry['id'], entry['old'], entry['new'], _fingerprint(entry)) for entry in record['entries']}
            root = Path(task['destination'])
            rows = {}
            for row in plan['rows']:
                source, destination = Path(row['source']), Path(row['destination'])
                if (root.is_absolute() and destination.is_relative_to(root) and source.parent == destination.parent
                        and (row['id'], row['source'], row['destination'], _fingerprint(row)) in moves):
                    rows[self._source_identity(destination, row)] = row
            return plan['created_at'], rows
        except (OSError, KeyError, TypeError, ValueError):
            return None

    def _verified_suffix_color(self, key, hints, cache):
        path, (_, _, digest) = key
        entry = hints.get(self.hint_key(Path(path).name, digest), {})
        indexed = entry.get('color_batches', {})
        batches = dict.fromkeys([*entry.get('batches', []), *indexed])
        labels, candidates, dates = {}, {}, []
        for batch_id in batches:
            if batch_id not in cache:
                cache[batch_id] = self._suffix_color_batch(batch_id)
            batch = cache[batch_id]
            if not batch or key not in batch[1]:
                continue
            date, row = batch[0], batch[1][key]
            if label := row.get('color'):
                labels.setdefault(catalog_data.color_spelling(label), label)
                candidates.setdefault(catalog_data.color_spelling(label), label)
                dates.append(date)
            elif row.get('color_candidates'):
                for label in row['color_candidates']:
                    candidates.setdefault(catalog_data.color_spelling(label), label)
                dates.append(date)
        if dates:
            if labels and len(candidates) == 1:
                return max(dates), next(iter(labels.values())), []
            return max(dates), None, list(candidates.values())
        return None

    def _merge_color_batch(self, root):
        record = self._merge_record(root)
        if record is None:
            return {}
        plan, files = record
        try:
            date = plan.get('created_at', '')
            if not isinstance(date, str):
                return {}
            planned = {path_key(row['destination']): row for row in plan['rows']}
            result = {}
            for photo in files:
                key = self._source_identity(photo['source_path'], photo)
                row = planned[key[0]]
                if 'color' in row:
                    result[key] = date, row['color'], row.get('color_candidates', [])
            return result
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def restore_source_colors(self, rows, *, path_field='source_path', restore_evidence=True):
        hints = self.hints()
        recorded_colors, suffix_batches, merge_batches = {}, {}, {}
        if restore_evidence:
            for row in rows:
                key = self._source_identity(row[path_field], row)
                root = Path(row[path_field]).parent
                if root not in merge_batches:
                    merge_batches[root] = self._merge_color_batch(root)
                known = merge_batches[root].get(key)
                suffix = self._verified_suffix_color(key, hints, suffix_batches) if hints else None
                if suffix and (known is None or suffix[0] >= known[0]):
                    known = suffix
                if known is not None:
                    recorded_colors[key] = known
        manual_colors = (self._saved_manual_colors(rows, path_field=path_field)
                         if restore_evidence else {})
        changed = False
        for row in rows:
            key = self._source_identity(row[path_field], row)
            chosen = manual_colors.get(key)
            recorded = recorded_colors.get(key)
            if chosen is not None and (recorded is None or chosen[0] > recorded[0]):
                row['color_selected_at'], label = chosen
                candidates = []
            elif recorded:
                _, label, candidates = recorded
            else:
                hint = self.color_hint(row[path_field], row['sha256'], hints, batches_cache=suffix_batches)
                if row['color']:
                    label = hint and hint['color']
                    if label and catalog_data.color_spelling(row['color']) == catalog_data.color_spelling(label):
                        changed = changed or row['color'] != label
                        row['color'] = label
                    continue
                if not restore_evidence:
                    continue
                if hint:
                    label = None
                    candidates = hint['color_candidates'] or ([hint['color']] if hint['color'] else [])
                    if not candidates:
                        continue
                else:
                    continue
            changed = changed or row['color'] != label or row.get('color_candidates', []) != candidates
            row['color'] = label
            row.pop('color_candidates', None)
            if candidates:
                row['color_candidates'] = candidates
        return changed

    def open_root(self, root, *, merge_products=None, merge_catalog_version=None, merge_output_files=None,
                  merge_colors=None, merge_exact_catalog_version=None, **selection):
        root = self.source_directory(root)
        with self.lock, self.lock_root(root):
            warning = None
            try:
                selection.update(self._opening_product(root, merge_products, merge_catalog_version, merge_output_files,
                                                       selection.get('catalog_version'), merge_exact_catalog_version))
            except DraftUnavailable as exc:
                # Continue layout editing while no automatic product claim can be verified.
                warning = f'款号依据暂时无法核对。{exc}'
                selection.update(product_override='', product_inventory=None,
                                 product_proof=self._opening_drop_conflicts(root, ignore_unavailable=True))
            restoring = merge_colors is None and selection.get('initial_rows') is None
            def restore_colors(state):
                changed = False
                remaining = []
                verified_copies = {self._source_identity(row['source_path'], row) for row in merge_output_files or ()}
                approved_colors = {path_key(row['destination']): row for row in merge_colors or ()}
                for row in state['files']:
                    key = self._source_identity(row['source_path'], row)
                    if key in verified_copies and key[0] in approved_colors:
                        # The preparation plan settled this exact copy's color, including an unassigned color.
                        approved = approved_colors[key[0]]
                        label, candidates = approved['color'], approved.get('color_candidates', [])
                        if row['color'] != label or row.get('color_candidates', []) != candidates:
                            row['color'] = label
                            row.pop('color_candidates', None)
                            if candidates:
                                row['color_candidates'] = candidates
                            changed = True
                    else:
                        remaining.append(row)
                restored = self.restore_source_colors(remaining, restore_evidence=restoring)
                warnings = [Path(row['source_path']).name for row in state['files'] if not row['color'] and row.get('color_candidates')]
                if changed or restored or warnings:
                    assign_opening_slots(state['files'])
                    state['color_hint_warnings'] = warnings
                    state['active_color'] = next((f['color'] for f in state['files'] if f['color']), None)

            state = super().open_root(root, finalize=restore_colors, **selection)
            proof = state.get('product_proof')
            if not warning and merge_products is None and proof and proof['kind'] == 'merge':
                warning = self._supplement_warning(state, proof, merge_only=True)
            return {**state, 'product': '', 'product_warning': warning} if warning else state

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value['tool_version'] = VERSION
        return value
