"""3.3 sessions: retain legacy layouts and recover tool-recorded color provenance."""
from __future__ import annotations

from pathlib import Path
import re

import catalog_data
import scope_v32
import task_journal
from image_zip import InputError, PHOTO_EXT, color_key, load_json, require
from image_validation import LEGACY_ERROR, inspect_image
from session_v3 import DraftUnavailable, check_file, infer_product, now, path_key, photo_inventory, read_draft_record
from rename_files import durable_json
from session_v3 import Sessions as LegacySessions
from session_v32 import Sessions as BaseSessions
from source_scan import recursive_files

VERSION = "3.3.1"
SKU_CONFIRMATION_REQUIRED = '图片来源已变化或无法验证，请先明确款号或 seller SKU'
SKU_SUPERSEDED = '同一目录的其他草稿选择不同款号或图片证据已变化，请先明确款号或 seller SKU'
MERGE_DIRECTORY = re.compile(r'-合并-\d{8}-\d{6}-([a-f0-9]{6})$')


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
            actual = [path_key(path) for path in recursive_files(root, PHOTO_EXT)]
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
            if not any(row.get('preview_error') == LEGACY_ERROR for row in state['files']):
                return state
            with self.lock_root(state['root'], required=False) as owned:
                if not owned:
                    return state
                state = super().load(session_id)
                pending = [row for row in state['files'] if row.get('preview_error') == LEGACY_ERROR]
                if not pending or self.has_unfinished_batch(session_id):
                    return state
                allowed = self.allowed(state)
                try:
                    self.require_recovered_sources(allowed)
                except InputError:
                    # The recorded path can be temporarily absent during an interrupted original-file move.
                    return state
                for row in pending:
                    path = check_file(row, allowed)
                    result = inspect_image(path)
                    row.update(supported=result['supported'], preview_error=result['preview_error'])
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

    def color_hint(self, path, digest, hints=None):
        entry = (self.hints() if hints is None else hints).get(self.hint_key(Path(path).name, digest))
        if not entry:
            return None
        colors, candidates = {}, {}
        batches = entry.get('color_batches', {}).values()
        labels = [*entry.get('colors', []), *(label for batch in batches for label in batch['colors'])]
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
        if not MERGE_DIRECTORY.search(root.name):
            return None
        record = self._merge_record(root)
        if not record:
            return [], []
        plan, files = record
        return merge_product_candidates(plan), files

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
            if (path.parent == destination and source.is_absolute()
                    and any(source.is_relative_to(folder) for folder in sources)
                    and isinstance(file_id, list) and len(file_id) == 2 and all(type(value) is int for value in file_id)):
                originals[self._source_identity(path, copied)] = source, _fingerprint(row), approved_at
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
            products, files = origin
            inventory = photo_inventory(files)
            if len(rows) == len(files) and photo_inventory(rows, 'source') == inventory:
                return products
            return []
        return None

    def _root_drafts(self, root, *, include_selections=False, ignore_unavailable=False):
        key = path_key(root)
        for path in self.session_paths():
            try:
                state = read_draft_record(path)
            except DraftUnavailable:
                if not ignore_unavailable:
                    raise
                continue
            if path_key(state['root']) == key and (include_selections or state.get('input_mode') != 'selected-files'):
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

    def _confirmed_origin(self, root, inherited_products=(), *, automatic_state=None):
        latest = None
        ambiguous_legacy = False
        for state in self._root_drafts(root):
            proof = state.get('product_proof')
            if not proof:
                if automatic_state is None and state['product']:
                    inferred = resolve_merge_product(self.catalog(state['catalog_version']), inherited_products)
                    ambiguous_legacy |= state['product'] != inferred
                continue
            if proof['kind'] != 'manual' or not proof['full_root']:
                continue
            if latest is None or proof['confirmed_at'] > latest['product_proof']['confirmed_at']:
                latest = state
        if latest is None:
            return ([], []) if ambiguous_legacy else None
        product = self._confirmed_whole_product(latest)
        if not product:
            return [], []
        if automatic_state is not None:
            return None if self.same_product(automatic_state, product) else ([], [])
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

    def _supplement_warning(self, state, proof, selected_ids=None, *, merge_only=False):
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
            if discovered.is_relative_to(target):
                links_by_source.setdefault(target_key, []).append((image, image, 'selected', ''))
            for parent in discovered.parents:
                if parent == target or not parent.is_relative_to(target):
                    break
                links_by_source.setdefault(path_key(parent), []).append((image, image, 'nested', ''))
        destination_proof = proof if proof and proof['kind'] == 'manual' else None
        source_proofs = []
        drafts = []
        for path in self.session_paths():
            draft = read_draft_record(path)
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
                    if candidate and candidate['kind'] == 'manual' and not candidate['full_root']:
                        source_proofs.append((key, candidate))
                if (not proof or proof['kind'] != 'manual') and candidate and candidate['kind'] == 'manual' and candidate['full_root']:
                    if (not destination_proof or candidate['confirmed_at'] > destination_proof['confirmed_at']):
                        destination_proof = candidate
            elif candidate and candidate['kind'] == 'manual':
                source_proofs.append((key, candidate))
        if destination_proof and not self.same_product(state, destination_proof['product']):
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
                origins.append((origin, source[1], ''))
            for path, fingerprint, after in origins:
                for parent in path.parents:
                    links_by_source.setdefault(path_key(parent), []).append((fingerprint, copied, kind, after))
        claims = {}
        for key, candidate in source_proofs:
            links = links_by_source.get(key)
            if not links:
                continue
            originals = {_fingerprint(row) for row in candidate['files']}
            for original, image, kind, after in links:
                if (merge_only and kind != 'merge') or candidate['confirmed_at'] <= after:
                    continue
                previous = claims.get(image)
                if original in originals and (previous is None or candidate['confirmed_at'] > previous[0]['confirmed_at']):
                    claims[image] = (candidate, kind)
        conflicts = set()
        kinds = set()
        for image, (candidate, kind) in claims.items():
            product = candidate['product']
            if not product or self.same_product(state, product):
                continue
            if destination_proof and image in accepted and destination_proof['confirmed_at'] > candidate['confirmed_at']:
                continue
            conflicts.add(product)
            kinds.add(kind)
        if conflicts:
            products = '、'.join(sorted(conflicts, key=str.casefold))
            if 'nested' in kinds:
                source = '子目录中有图片已确认属于'
            elif 'selected' in kinds:
                source = '同目录选图中有图片已确认属于'
            elif 'merge' in kinds:
                source = '合并原图已确认属于'
            elif 'archive' in kinds:
                source = '备用图片的原件已确认属于'
            else:
                source = '补图来源已经确认'
            return f'{source}其他款号（{products}），请核对并重新确认款号'
        return None

    @staticmethod
    def _source_identity(path, row):
        return path_key(path), _fingerprint(row)

    def _recorded_source_links(self, registered):
        archived, copied = set(), set()
        for draft, row in registered:
            current = Path(row['source_path'])
            if not current.is_absolute() or current.resolve() != current:
                continue
            root, *archives = self.allowed(draft)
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

        edges, origins = {}, {}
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
                    moves_and_drops = {(*origin, '') for origin in self._recorded_source_links(registered)}
                    edges[current] = moves_and_drops | merged_originals(current, registered)
                for path, fingerprint, merged_at in edges[current]:
                    # The closest merge to the original already accounted for earlier evidence.
                    required_after = merged_at or after
                    entry = path_key(path), fingerprint
                    if entry in earliest and earliest[entry] <= required_after:
                        continue
                    earliest[entry] = required_after
                    pending.append((entry, required_after))
                    found[entry] = path, fingerprint, required_after
            if found:
                origins[source] = list(found.values())
        return origins

    def manual_source_claims(self, rows, *, include_full=True):
        """Find the latest manual claim for each exact original in the source rows."""
        sources = {self._source_identity(row['source'], row): Path(row['source']).resolve() for row in rows}
        drafts = [read_draft_record(path) for path in self.session_paths()]
        lineage = self._registered_source_lineage(drafts, sources)
        by_fingerprint = {}
        for source, path in sources.items():
            for origin, fingerprint, after in [(path, source[1], ''), *lineage.get(source, ())]:
                by_fingerprint.setdefault(fingerprint, []).append((source[0], origin, after))
        claims = {}
        for draft in drafts:
            proof = draft.get('product_proof')
            if not proof or proof['kind'] != 'manual' or (proof['full_root'] and not include_full):
                continue
            root = Path(draft['root']).resolve()
            for row in proof['files']:
                matches = by_fingerprint.get(_fingerprint(row))
                if not matches or not Path(row['source_path']).resolve().is_relative_to(root):
                    continue
                for key, source, after in matches:
                    if not source.is_relative_to(root) or proof['confirmed_at'] <= after:
                        continue
                    previous = claims.get(key)
                    if previous is None or proof['confirmed_at'] > previous[0]['confirmed_at']:
                        claims[key] = proof, root
        return {key: {'product': proof['product'], 'root': str(root), 'full_root': proof['full_root']}
                for key, (proof, root) in claims.items() if proof['product']}

    def _product_warning(self, state, proof):
        conflicts = state.get('drop_product_conflicts') or (proof or {}).get('drop_product_conflicts')
        if conflicts:
            products = sorted({row['product'] for row in conflicts}, key=str.casefold)
            return '补图来源款号与当前款号不同（' + '、'.join(products) + '），请核对并重新确认款号'
        product = self._verified_product(state, proof)
        derived = proof and proof['kind'] in {'merge', 'inherited'}
        if not product and (state['product'] or derived):
            return SKU_CONFIRMATION_REQUIRED
        if product and (not proof or derived):
            if proof and proof['kind'] == 'merge':
                if self._confirmed_origin(state['root'], automatic_state=state) is not None:
                    return SKU_SUPERSEDED
            else:
                manual = self._latest_manual_draft(state['root'])
                if manual is not None and not self.same_product(state, self._confirmed_whole_product(manual)):
                    return SKU_SUPERSEDED
        return self._supplement_warning(state, proof)

    def same_product(self, state, candidate):
        if not candidate:
            return False
        if candidate == state['product']:
            return True
        try:
            return catalog_data.resolve_product(self.catalog(state['catalog_version']), candidate) == state['product']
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
                require(self.same_product(state, product), SKU_SUPERSEDED + '，再按新款号重新预览')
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
            return self._confirmed_whole_product(manual)
        origin = self._resolved_merge_origin(root)
        if origin is None:
            return infer_product(catalog, root.name)
        products, files = origin
        proof = {'files': files, 'full_root': True}
        if len(products) == 1 and files and _proof_covers({'files': files}, proof, [root]):
            return products[0]
        return ''

    def registered_supplement_sources(self, rows):
        # A child-only drop can use a registered whole-folder draft, but a
        # product-looking name on an unregistered ancestor proves nothing.
        pending = {path_key(row['source_path']): _fingerprint(row) for row in rows}
        ancestors = {path_key(parent) for row in rows for parent in Path(row['source_path']).parents}
        drafts_by_root = {}
        for file in self.session_paths():
            draft = read_draft_record(file)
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
                           and Path(row['source_path']).is_relative_to(root)}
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
                sources[root] = product
                for path in matched:
                    pending.pop(path)
                break
            if not pending:
                break
        return sources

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
        if (not state['product'] and state.get('product_warning')
                and (state.get('product_proof') or {}).get('kind') == 'merge'):
            return state
        try:
            warning = self._product_warning(state, self._product_proof(state))
        except DraftUnavailable as exc:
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
            require(not self.has_unfinished_batch(state['session_id']),
                    '请先恢复或完成旧批次，再重新确认款号')
            self.verify(state)
            state['product_proof'] = {
                'kind': 'manual', 'product': product, 'files': _evidence_rows(state['files']),
                'confirmed_at': now(),
                'full_root': state.get('input_mode') != 'selected-files',
            }
            if product:
                state.pop('drop_product_conflicts', None)
        elif product != previous:
            # A catalog switch can change canonical spelling while leaving
            # the claimed product and its previously accepted files intact.
            proof = self._product_proof(state)
            if proof and proof['product'] == previous:
                state['product_proof'] = {**proof, 'product': product}
        return product

    def version_for_update(self, state, payload):
        version = super().version_for_update(state, payload)
        requested = payload.get('confirm_product')
        selection = payload.get('product')
        if not version and selection and (requested is True or requested is not False and selection != state['product']):
            version = self.catalog()['version']
            require(version, '请先导入商品报告，再确认款号')
        return version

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

    def _opening_product(self, root, merge_products, merge_catalog_version, merge_output_files, catalog_version):
        files = [] if merge_output_files is None else _evidence_rows(merge_output_files)
        origin = self._resolved_merge_origin(root) if merge_products is None else None
        if origin is not None:
            merge_products, files = origin
        if merge_products is not None:
            catalog = self.catalog(merge_catalog_version)
            return dict(product_override=resolve_merge_product(catalog, merge_products),
                        catalog_version=catalog['version'], product_inventory=photo_inventory(files),
                        product_proof={'kind': 'merge', 'files': files, 'full_root': True})
        manual = self._latest_manual_draft(root)
        if manual is not None:
            product = self._confirmed_whole_product(manual)
            root_path = Path(root).resolve()
            files = _evidence_rows(row for row in manual['files']
                                   if Path(row['source_path']).resolve().is_relative_to(root_path))
            catalog = self.catalog(catalog_version)
            return dict(product_override=resolve_merge_product(catalog, [product]) if product else '',
                        catalog_version=catalog['version'], product_inventory=photo_inventory(files),
                        product_proof={'kind': 'inherited', 'files': files, 'full_root': True})
        conflict_proof = self._opening_drop_conflicts(root)
        return dict(product_override='', product_proof=conflict_proof) if conflict_proof else {}

    def _saved_manual_colors(self, rows):
        wanted = {self._source_identity(row['source_path'], row) for row in rows if not row['color']}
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

    def open_root(self, root, *, merge_products=None, merge_catalog_version=None, merge_output_files=None,
                  merge_colors=None, **selection):
        with self.lock, self.lock_root(root):
            warning = None
            try:
                selection.update(self._opening_product(root, merge_products, merge_catalog_version, merge_output_files,
                                                       selection.get('catalog_version')))
            except DraftUnavailable as exc:
                # Continue layout editing while no automatic product claim can be verified.
                warning = f'款号依据暂时无法核对。{exc}'
                selection.update(product_override='', product_inventory=None,
                                 product_proof=self._opening_drop_conflicts(root, ignore_unavailable=True))
            state = super().open_root(root, **selection)
            changed, warnings = False, []
            hints = self.hints()
            initial_rows = selection.get('initial_rows') is not None
            restoring = merge_colors is None and not initial_rows
            manual_colors = self._saved_manual_colors(state['files']) if restoring else {}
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
                    if not label and candidates:
                        warnings.append(Path(row['source_path']).name)
                    continue
                hint = self.color_hint(row['source_path'], row['sha256'], hints)
                if row['color']:
                    label = hint and hint['color']
                    if label and catalog_data.color_spelling(row['color']) == catalog_data.color_spelling(label):
                        if row['color'] != label:
                            row['color'] = label
                            changed = True
                    continue
                if not restoring:
                    if row.get('color_candidates'):
                        warnings.append(Path(row['source_path']).name)
                    continue
                chosen = manual_colors.get(key)
                if chosen is not None:
                    row['color_selected_at'], row['color'] = chosen
                    row.pop('color_candidates', None)
                    changed = True
                    continue
                if hint:
                    if hint['ambiguous']:
                        row['color'] = None
                        row['color_candidates'] = hint['color_candidates']
                        warnings.append(Path(row['source_path']).name)
                    elif hint['color']:
                        row['color'] = hint['color']
                    changed = True
            if changed or warnings:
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
            proof = state.get('product_proof')
            if not warning and merge_products is None and proof and proof['kind'] == 'merge':
                warning = self._supplement_warning(state, proof, merge_only=True)
            return {**state, 'product': '', 'product_warning': warning} if warning else state

    def export(self, state, *, confirmed=False):
        value = super().export(state, confirmed=confirmed)
        value['tool_version'] = VERSION
        return value
