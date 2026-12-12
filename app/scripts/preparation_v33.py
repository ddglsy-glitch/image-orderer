"""Previewed folder copies and reversible suffix naming, with no ASIN dependency."""
from __future__ import annotations

import copy
import os
import re
import shutil
import threading
import uuid
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import image_zip
import task_journal
from draft_moves import require_latest_rename
from image_zip import InputError, confirmed_preview, load_json, require, sha256
from path_identity import in_namespace_of, inside_any, local_input_path, location_key
from picture_move import hold_directory, remove_empty_directory_verified, remove_file_verified
from pipeline_v3 import legacy_worker_active, transition
from pipeline_v32 import copy_verified
from rename_files import durable_json, require_movable_picture, valid_name
from session_v3 import (BASIC_COLORS, CatalogUnavailable, DraftUnavailable, archive_directory, available_copy_name, existing_directory, generated_component, identity,
                        index_photo_paths, infer_color_match, infer_product, natural, now, path_key, photo_inventory, read_draft_record)
from session_v33 import merge_product_candidates, resolve_merge_product
from source_scan import recursive_files


def require_merge_scope(roots, output):
    output = local_input_path(output)
    require(len({location_key(root) for root in roots}) == len(roots), '源目录重复')
    for index, root in enumerate(roots):
        require(not inside_any(root, roots[:index] + roots[index + 1:]), '源目录互相包含，请移除重复范围')
    require(not inside_any(output, roots), '请选择源目录之外的已有保存位置')


def hold_suffix_root(plan, *, recovering=False):
    require(plan['sources'] == [plan['destination']], '后缀改名源目录与确认清单不一致')
    root = Path(plan['destination'])
    require(root.is_absolute() and local_input_path(root, strict=True) == root, '后缀改名源目录已变化，请核对原目录')
    if recovering and 'suffix_root_id' not in plan:
        # Old applied/interrupted batches can restore their individually identified originals.
        file_id = identity(root)
    else:
        file_id = plan.get('suffix_root_id')
        require(isinstance(file_id, list) and len(file_id) == 2 and all(type(n) is int for n in file_id),
                '后缀改名预览缺少源目录身份，请重新预览')
    return hold_directory(root, file_id, '后缀改名源目录已变化，请核对原目录并重新预览')


def remove_owned_tree(path, parent, expected_name):
    path, parent = Path(path), Path(parent).resolve()
    require(path.resolve().parent == parent and path.name == expected_name and not path.is_symlink(),
            '临时目录超出本批范围，停止清理')
    if path.exists():
        shutil.rmtree(path)


def verify_merge_directory(directory, directory_id, files):
    require(directory.resolve() == directory and directory.is_dir() and identity(directory) == directory_id,
            '合并目录已移动或被替换')
    expected = {Path(row['source_path']).name: row for row in files}
    contents = list(directory.iterdir())
    require(len(expected) == len(files) and {path.name for path in contents} == expected.keys(), '合并目录含有本批以外的内容')
    for path in contents:
        row = expected[path.name]
        require(path.resolve() == path and path.is_file() and identity(path) == row['file_id']
                and path.stat().st_size == row['size'] and sha256(path) == row['sha256'],
                '合并图片已变化：' + path.name)
    return contents


def suffix_draft_warnings(rows, states):
    sources = photo_inventory(rows, 'source')
    warnings = []
    for state in sorted(states, key=lambda state: state['session_id']):
        for row in state['files']:
            source = sources.get(path_key(row['source_path']))
            if source is not None and source != (row['file_id'], row['size'], row['sha256']):
                warnings.append(f"草稿 {state['session_id']} 的同名图片身份或内容已变化：{row['source_path']}。"
                                "本批只给当前图片加后缀，这条草稿记录保留原路径。")
    return warnings


def matching_suffix_moves(files, moves, path_fields):
    for row in files:
        move = moves.get(tuple(row['file_id']))
        if (move and row['size'] == move['size'] and row['sha256'] == move['sha256']
                and any(path_key(row['source_path']) == path_key(move[field]) for field in path_fields)):
            yield row, move


class Preparation:
    def __init__(self, sessions, pipeline):
        self.sessions, self.pipeline = sessions, pipeline
        self.worker_startup = task_journal.WorkerStartup()
        self.plans = sessions.workspace / 'prep-previews-v33'
        self.tasks = sessions.workspace / 'prep-tasks-v33'
        self.plans.mkdir(parents=True, exist_ok=True)
        self.tasks.mkdir(parents=True, exist_ok=True)

    def task_dir(self, job_id):
        require(isinstance(job_id, str) and re.fullmatch(r'prep-[0-9a-f]{24}', job_id), '无效的准备批次')
        return self.tasks / job_id

    def task(self, job_id):
        path = self.task_dir(job_id) / 'task.json'
        recovered = self.worker_startup.reconcile(path, durable_json)
        if recovered is not None:
            return recovered
        require(path.is_file(), '找不到文件夹准备批次')
        task = task_journal.read_task(path)
        record = path.parent / 'rename-record.json'
        if task['mode'] == 'suffix' and task['status'] in {'renamed', 'prepare-failed'} and record.is_file():
            return self._reconcile_suffix(path, task, record)
        if task['mode'] == 'merge' and task['status'] == 'prepare-failed':
            destination = Path(task['destination'])
            if (destination.exists() or destination.is_symlink()) and path.with_name('merge-publication.json').is_file():
                return self._recover_merge(path, task)
        if task['status'] in {'queued', 'running'}:
            if task.get('preparation_worker_claim') == 1:
                with task_journal.worker_claim(path, 'preparation') as claimed:
                    if claimed:
                        return self._recover_execution(path, task, record)
            elif not legacy_worker_active(path, task):
                return self._recover_execution(path, task, record)
        return task

    def _reconcile_suffix(self, path, task, record):
        relevant = {'moving', 'needs-recovery', 'undone'}
        if task['status'] != 'renamed':
            relevant.add('applied')
        try:
            saved = load_json(record)
        except (OSError, ValueError):
            return task
        if not isinstance(saved, dict) or saved.get('status') not in relevant:
            return task
        # Undo already holds the source locks across moving the originals
        # and persisting the affected drafts, including in earlier versions.
        plan = load_json(path.with_name('plan.json'))
        with ExitStack() as leases:
            for root in sorted(plan['sources'], key=path_key):
                if not leases.enter_context(self.sessions.lock_root(root, required=False)):
                    latest = load_json(path)
                    return dict(latest, status='running') if latest == task else latest
            latest = load_json(path)
            if latest != task:
                return latest
            saved = load_json(record)
            self._validate_suffix_record(path, task, plan, saved)
            if saved['status'] == 'undone':
                recovered = self._undone_task(task, saved)
            elif saved['status'] == 'applied' and 'applied' in relevant:
                recovered = self._renamed_suffix_task(task, plan, record, saved)
            elif saved['status'] in relevant and task.get('recovery_status') != 'needs-recovery':
                recovered = dict(task, status='prepare-failed', recovery_status='needs-recovery',
                                 error='上次后缀改名或撤销中断，请恢复本批改名')
            else:
                return task
            return task_journal.compare_and_write(path, task, recovered, durable_json)[1]

    def _recover_execution(self, path, task, record):
        if task['mode'] == 'merge':
            return self._recover_merge(path, task)
        status = None
        if record.exists():
            saved = load_json(record)
            self._validate_suffix_record(path, task, load_json(path.with_name('plan.json')), saved)
            status = saved['status']
        if status in {'applied', 'undone'}:
            return self._reconcile_suffix(path, task, record)
        failed = dict(task, status='prepare-failed', error='上次执行中断，请按本批记录恢复或重新预览')
        if status in {'moving', 'needs-recovery'}:
            failed['recovery_status'] = 'needs-recovery'
        return task_journal.compare_and_write(path, task, failed, durable_json)[1]

    @staticmethod
    def _validate_suffix_record(path, task, plan, record):
        require(plan['mode'] == task['mode'] == 'suffix' and plan['task_id'] == task['task_id'] == path.parent.name
                and plan['destination'] == task['destination'] and plan['sources'] == record['allowed_roots'] == [task['destination']]
                and record.get('task_id', task['task_id']) == task['task_id']
                and plan.get('suffix_root_id') == record.get('suffix_root_id')
                and record['format'] == 'glassbox-suffix-record' and record['format_version'] == 3,
                '后缀改名记录与确认清单不一致')
        fields = ('id', 'sha256', 'size', 'file_id')
        entries = [dict(old=row['source'], new=row['destination'], **{key: row[key] for key in fields})
                   for row in plan['rows']]
        require(entries == [{key: row[key] for key in ('old', 'new', *fields)} for row in record['entries']]
                and plan['session_revisions'].keys() == record['states_before'].keys(),
                '后缀改名记录与确认清单不一致')

    def _recover_merge(self, path, task):
        final = Path(task['destination'])
        with self.sessions.lock, self.sessions.lock_root(final, required=False) as claimed:
            current = load_json(path)
            if not claimed or current != task:
                return current
            try:
                if final.exists() or final.is_symlink():
                    plan = load_json(path.with_name('plan.json'))
                    require(plan['task_id'] == task['task_id'] and plan['destination'] == str(final), '合并确认单与批次不符')
                    checkpoint = load_json(path.with_name('merge-publication.json'))
                    result = self._finish_merge(plan, task, checkpoint)
                else:
                    stage = final.with_name('.building-' + task['task_id'])
                    if stage.exists() or stage.is_symlink():
                        message = f'合并中断，未完成的副本已保留在 {stage}，请核对后重新预览'
                    else:
                        message = '合并在发布副本前中断，请重新预览'
                    result = dict(task, status='prepare-failed', error=message)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result = dict(task, status='prepare-failed',
                              error=f'合并任务中断，已有目录已保留在 {final}，请打开核对后继续。{exc}')
            return task_journal.compare_and_write(path, task, result, durable_json)[1]

    def preview(self, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '无效准备预览')
        path = self.plans / (preview_id + '.json')
        require(path.is_file(), '准备预览不存在，请重新预览')
        return confirmed_preview(load_json(path), preview_id)

    @staticmethod
    def _read_draft(file):
        state = read_draft_record(file)
        if any(not isinstance(row, dict) or not isinstance(row.get('source_path'), str) or not row['source_path']
               for row in state['files']):
            raise DraftUnavailable(f'暂时无法读取草稿 {file.parent.name}，请恢复草稿记录后重试')
        return state

    def _states(self, paths, *, required=(), skip_unavailable=False, unavailable=None):
        keys = {path_key(p) for p in paths}
        required = set(required)
        states = []
        for file in self.sessions.session_paths():
            session_id = file.parent.name
            try:
                state = self._read_draft(file)
            except DraftUnavailable:
                if session_id in required or not skip_unavailable:
                    raise
                if unavailable is not None:
                    unavailable.add(file)
                # Unknown drafts stay untouched. Once readable, the committed
                # move record lets them reconnect to the exact file.
                continue
            required.discard(session_id)
            if any(path_key(f['source_path']) in keys for f in state['files']):
                try:
                    states.append(self.sessions.load(session_id))
                except (OSError, ValueError):
                    if unavailable is None:
                        raise
                    unavailable.add(file)
        if required:
            raise DraftUnavailable(f'暂时无法读取草稿 {min(required)}，请恢复草稿记录后重试')
        return sorted(states, key=lambda s: s.get('updated_at', ''), reverse=True)

    def _source_root(self, root):
        root = existing_directory(root, '请选择有效的图片目录')
        require(not inside_any(self.sessions.workspace, [root]), '请选择有效的图片目录')
        return root

    def _scan(self, root, data, active_session=None, *, suffix=False, unavailable=None):
        paths = sorted(recursive_files(root, image_zip.PHOTO_EXT, include_other=True),
                       key=lambda p: natural(p.relative_to(root).as_posix()))
        photos = [p for p in paths if p.suffix.lower() in image_zip.PHOTO_EXT]
        index_photo_paths(photos, path_field=None)
        states = self._states(photos, required=[active_session] if suffix and active_session else (),
                              skip_unavailable=True, unavailable=unavailable)
        active = next((s for s in states if s['session_id'] == active_session), states[0] if states else None)
        by_path = {path_key(f['source_path']): f for f in active['files']} if active else {}
        product = (active['product'] if active else '') or infer_product(data, root.name)
        colors = list(data['products'].get(product, {}).get('colors', {}))
        known = colors or list(dict.fromkeys([c[0] for c in BASIC_COLORS] + data['all_colors']))
        rows, inferred = [], []
        for path in photos:
            require(path.resolve().is_relative_to(root), '源目录包含外部图片链接，请选择实际目录')
            digest, file_id, size = sha256(path), identity(path), path.stat().st_size
            old = by_path.get(path_key(path))
            color, candidates = infer_color_match(path.name, known)
            reuse = old and old['file_id'] == file_id and old['size'] == size and old['sha256'] == digest
            if reuse:
                color, candidates = old['color'], old.get('color_candidates', candidates)
            row = {'id': uuid.uuid4().hex, 'source': str(path), 'size': size,
                   'sha256': digest, 'file_id': file_id, 'color': color, 'product': product}
            if not color and candidates:
                row['color_candidates'] = candidates
            rows.append(row)
            if not reuse:
                inferred.append(row)
        self.sessions.restore_source_colors(inferred, path_field='source')
        return root, rows, len(paths) - len(photos), states

    @staticmethod
    def _draft_routes(file):
        try:
            data = load_json(file)
            require(data['session_id'] == file.parent.name and isinstance(data['archive_roots'], list),
                    '草稿路由不完整')
            root = Path(data['root'])
            archives = [Path(value) for value in data['archive_roots']]
            require(all(path.is_absolute() for path in [root, *archives]), '草稿路由不完整')
            return [path.resolve() for path in [root, archive_directory(root), *archives]]
        except (OSError, ValueError, KeyError, TypeError):
            return ()

    def _merge_product_preview(self, scans, active_session, catalog, unavailable, catalog_error):
        if catalog_error:
            roots = [str(root) for root, rows, _, _ in scans if rows]
            return [], roots, None, '商品报告暂时无法读取。合并副本后，请恢复报告并确认款号，再生成图片或 ZIP。'
        paths = set(self.sessions.product_evidence_paths())
        if active_session:
            paths.add(self.sessions.file(active_session))
        drafts = []
        for path in sorted(paths - unavailable):
            try:
                drafts.append(self._read_draft(path))
            except DraftUnavailable:
                unavailable.add(path)

        roots = [root for root, rows, _, _ in scans if rows]
        message = '草稿款号依据暂时无法核对，仍可合并副本。合并后请核对款号，再生成图片或 ZIP。'
        if unavailable:
            sources = {self.sessions._source_identity(row['source'], row)
                       for _, rows, _, _ in scans for row in rows}
            try:
                lineage = self.sessions._registered_source_lineage(drafts, sources)
            except (OSError, ValueError, KeyError, TypeError):
                return [], list(map(str, roots)), None, message
            boundaries = [*roots, *(original for entries in lineage.values() for original, _, _, _ in entries)]
            uncertain = []
            for path in sorted(unavailable):
                routes = self._draft_routes(path)
                if (path.parent.name == active_session or not routes
                        or any(route.is_relative_to(source) or source.is_relative_to(route)
                               for route in routes for source in boundaries)):
                    uncertain.append(path.parent.name)
            if uncertain:
                return [], list(map(str, roots)), None, '草稿 ' + '、'.join(uncertain) + ' 无法读取。' + message
        try:
            with self.sessions.use_merge_product_evidence(drafts):
                return (*self._merge_products(scans, active_session, catalog), None)
        except (CatalogUnavailable, DraftUnavailable, OSError, KeyError, TypeError):
            return [], list(map(str, roots)), None, message

    def _merge_products(self, scans, active_session, catalog):
        candidates = set()
        unresolved = []
        source_product = getattr(self.sessions, 'merge_source_product', None)
        evidence_by_root = []
        manual_claims = self.sessions.manual_source_claims(
            (row for _, rows, _, _ in scans for row in rows), include_catalog_version=True)

        for root, rows, _, states in scans:
            if not rows:
                continue
            sources = photo_inventory(rows, 'source')
            verified = []
            for state in states:
                # A draft establishes a SKU only for the directory it opened.
                if state.get('input_mode') == 'selected-files' or path_key(state['root']) != path_key(root):
                    continue
                source_files = [row for row in state['files'] if Path(row['source_path']).is_relative_to(root)]
                if len(rows) == len(source_files) and photo_inventory(source_files) == sources:
                    verified.append(state)
            selected = next((state for state in verified if state['session_id'] == active_session), None)
            considered = [selected] if selected else verified
            # A parent inferred from its directory name cannot replace a real
            # manual confirmation for a nested source included by the scan.
            # A verified manual choice over the entire selected root can.
            proofs = [source_product(state, root) if source_product else state['product'] or None
                      for state in considered]
            explicit_root = any(product and (state.get('product_proof') or {}).get('kind') == 'manual'
                                for state, product in zip(considered, proofs))
            verified_nested = {}
            if not explicit_root and source_product:
                nested = {Path(state['root']) for state in states
                          if (state.get('product_proof') or {}).get('kind') == 'manual'
                          and state.get('input_mode') != 'selected-files' and Path(state['root']) != root
                          and Path(state['root']).is_relative_to(root)}
                verified_nested = {path_key(folder): evidence for folder in sorted(nested, key=path_key)
                                   if (evidence := self.sessions.supplement_source_product(folder, catalog))[0]}
            root_products = {self.sessions.product_evidence(state, product)
                             for state, product in zip(considered, proofs) if product}
            if not root_products and '' in proofs:
                if str(root) not in unresolved:
                    unresolved.append(str(root))
            elif not root_products:
                prepared = self.sessions.find_merge_products(root, rows)
                if prepared == [] and str(root) not in unresolved:
                    unresolved.append(str(root))
                if prepared is not None:
                    root_products.update(prepared)
                else:
                    product = infer_product(catalog, root.name)
                    if product:
                        root_products.add((product, catalog['version']))
            partial = set()
            if not explicit_root:
                # A partial claim can expose a mismatch. Complete nested sources
                # already contribute their product, as before.
                unclaimed = {}
                for row in rows:
                    claim = manual_claims.get(path_key(row['source']))
                    if claim:
                        evidence = claim['product'], claim['catalog_version']
                        if not (claim['full_root'] and verified_nested.get(path_key(claim['root'])) == evidence):
                            partial.add(evidence)
                    else:
                        path = Path(row['source'])
                        unclaimed[self.sessions._source_identity(path, row)] = path
                partial.update(self.sessions.nested_source_products(root, unclaimed, states, catalog).values())
            evidence_by_root.append((root, root_products, set(verified_nested.values()), partial))

        # A proof from any source can establish that spellings from the same
        # case-insensitive family are distinct. Compare raw evidence before aliases.
        spellings = {}
        exact_sources = {}
        for _, whole, nested, partial in evidence_by_root:
            for product, version in whole | nested | partial:
                spellings.setdefault(product.casefold(), set()).add(product)
                if self.sessions._distinct_source_spelling(product, version):
                    exact_sources.setdefault(product, set()).add(version)
        independent = {product.casefold() for product in exact_sources
                       if len(spellings[product.casefold()]) > 1}

        def canonical(products, root):
            result = set()
            for product, version in products:
                try:
                    if product.casefold() in independent:
                        require(product in catalog['products'], '新报告缺少来源的精确款号')
                        result.add(product)
                    else:
                        result.add(self.sessions.resolve_source_product(catalog, product, version))
                except InputError:
                    result.add(product)
                    if version and str(root) not in unresolved:
                        unresolved.append(str(root))
            return result

        for root, whole, nested, partial in evidence_by_root:
            canonical_root = canonical(whole, root)
            candidates.update(canonical_root | canonical(nested, root))
            conflicting = canonical(partial, root) - canonical_root
            if conflicting and str(root) not in unresolved:
                unresolved.append(str(root))
            candidates.update(conflicting)
        choices = sorted(candidates, key=lambda product: (product.casefold(), product))
        unresolved = [str(root) for root, *_ in evidence_by_root if str(root) in unresolved]
        witnesses = exact_sources.get(choices[0], ()) if len(choices) == 1 and not unresolved else ()
        return choices, unresolved, min(witnesses, default=None)

    def prepare(self, mode, *, sources=None, root=None, output_root=None, suffix='-', session_id=None):
        require(mode in {'merge', 'suffix'}, '未知文件夹准备方式')
        with self.sessions.lock, ExitStack() as leases:
            require(not self.sessions.busy, '请等待当前任务完成')
            if mode == 'merge':
                require(isinstance(sources, list) and len(sources) >= 2, '请添加至少两个源文件夹')
                roots = [self._source_root(p) for p in sources]
                output = existing_directory(output_root, '请选择源目录之外的已有保存位置')
                output_id = identity(output)
                require_merge_scope(roots, output)
            else:
                require(isinstance(suffix, str) and suffix, '后缀不能为空')
                roots = [self._source_root(root)]
                output = None
            for source in sorted(roots, key=path_key):
                leases.enter_context(self.sessions.lock_root(source))
            if mode == 'suffix':
                source_id = identity(roots[0])
                leases.enter_context(hold_directory(roots[0], source_id, '后缀改名源目录已变化，请重新预览'))
            self.sessions.require_recovered_sources(roots)
            unavailable = set() if mode == 'merge' else None
            catalog, catalog_error = self.sessions.preparation_catalog()
            scans = [self._scan(source, catalog, session_id, suffix=mode == 'suffix', unavailable=unavailable) for source in roots]
            rows = [r for _, items, _, _ in scans for r in items]
            require(rows, '源目录没有图片')
            job_id = 'prep-' + uuid.uuid4().hex[:24]
            final = None
            if output:
                suffix = '-合并-' + datetime.now().strftime('%Y%m%d-%H%M%S-') + job_id[-6:]
                final = output / generated_component(roots[0].name, suffix)
            used = set()
            for row in rows:
                source = Path(row['source'])
                if mode == 'merge':
                    name = available_copy_name(source, used)
                    used.add(name.casefold())
                    row['destination'] = str(final / name)
                else:
                    require_movable_picture(source)
                    name = source.stem + suffix + source.suffix
                    valid_name(name)
                    target = source.with_name(name)
                    require(path_key(target) not in used, '多张图片将同名：' + name)
                    used.add(path_key(target))
                    row['destination'] = str(target)
            if mode == 'suffix':
                require(len({tuple(r['file_id']) for r in rows}) == len(rows), '多张图片指向同一文件，无法安全改名')
                moving_sources = {path_key(row['source']): row['file_id'] for row in rows}
                for row in rows:
                    target = Path(row['destination'])
                    if target.exists() or target.is_symlink():
                        require(not target.is_symlink() and moving_sources.get(path_key(target)) == identity(target),
                                '目标名称已被其他文件占用：' + str(target))
            states = {s['session_id']: s for _, _, _, values in scans for s in values}
            plan = {'preview_id': uuid.uuid4().hex, 'task_id': job_id, 'mode': mode, 'version': self.pipeline.version,
                    'sources': [str(p) for p in roots], 'rows': rows, 'skipped_non_images': sum(n for _, _, n, _ in scans),
                    'output_root': str(output) if output else None, 'destination': str(final) if final else str(roots[0]),
                    'suffix': suffix if mode == 'suffix' else None, 'session_id': session_id,
                    'session_revisions': {sid: s['revision'] for sid, s in states.items()}, 'created_at': now()}
            if catalog_error:
                plan['catalog_warning'] = '商品报告暂时无法读取，仅使用已核实的颜色和常用颜色名称。'
            if mode == 'suffix':
                plan['suffix_root_id'] = source_id
                warnings = suffix_draft_warnings(rows, states.values())
                if warnings:
                    plan['suffix_draft_warnings'] = warnings
            if mode == 'merge':
                plan['merge_output_root_id'] = output_id
                candidates, unresolved, exact_version, warning = self._merge_product_preview(scans, session_id, catalog, unavailable, catalog_error)
                plan.update(merge_product_candidates=candidates, merge_catalog_version=catalog['version'],
                            merge_exact_catalog_version=exact_version,
                            merge_unresolved_sources=unresolved,
                            merge_product='' if unresolved else resolve_merge_product(catalog, candidates))
                if warning:
                    plan['merge_product_warning'] = warning
            durable_json(self.plans / (plan['preview_id'] + '.json'), plan)
            return plan

    def _verify(self, plan):
        roots = [Path(value) for value in plan['sources']]
        self.sessions.require_recovered_sources(roots, excluding=plan['task_id'])
        if plan['mode'] == 'merge':
            require_merge_scope(roots, plan['output_root'])
            parent = Path(plan['output_root'])
            require(parent == Path(plan['destination']).parent and parent.resolve() == parent and parent.is_dir()
                    and plan.get('merge_output_root_id') == identity(parent),
                    '合并保存位置已变化或旧预览缺少目录身份，请重新预览')
            catalog, catalog_error = self.sessions.preparation_catalog()
            require(catalog['version'] == plan.get('merge_catalog_version') and bool(catalog_error) == bool(plan.get('catalog_warning')), '商品报告已变化，请重新预览')
        expected = index_photo_paths(plan['rows'], path_field='source')
        for root in roots:
            require(root.is_dir(), '源目录不存在')
        actual = index_photo_paths((p for root in roots for p in recursive_files(root, image_zip.PHOTO_EXT)), path_field=None)
        require(actual.keys() == expected.keys(), '源目录图片清单已变化，请重新预览')
        for key, row in expected.items():
            path = actual[key]
            if plan['mode'] == 'suffix':
                require(str(path) == row['source'], '源图片或目录的名称大小写已变化，请重新预览：' + str(path))
            require(any(path.resolve().is_relative_to(Path(p).resolve()) for p in plan['sources']), '图片超出本批范围')
            require(path.is_file() and identity(path) == row['file_id'] and path.stat().st_size == row['size'] and sha256(path) == row['sha256'],
                    '源图片缺失或已改动：' + path.name)
        for sid, revision in plan['session_revisions'].items():
            read_draft_record(self.sessions.file(sid))
            require(self.sessions.load(sid)['revision'] == revision, '相关排图任务已变化，请重新预览')
        if plan['mode'] == 'suffix':
            states = self._states((row['source'] for row in plan['rows']),
                                  required=plan['session_revisions'], skip_unavailable=True)
            affected = {state['session_id'] for state in states}
            require(affected == set(plan['session_revisions']), '相关排图任务已变化，请重新预览')
            require(suffix_draft_warnings(plan['rows'], states) == plan.get('suffix_draft_warnings', []),
                    '同名图片与草稿记录的身份不一致，请重新预览并核对受影响的草稿')
        if plan['mode'] == 'merge':
            scans, unavailable = [], set()
            for root in roots:
                rows = [row for row in plan['rows'] if Path(row['source']).is_relative_to(root)]
                states = self._states([row['source'] for row in rows], skip_unavailable=True, unavailable=unavailable)
                scans.append((root, rows, 0, states))
            candidates, unresolved, exact_version, warning = self._merge_product_preview(
                scans, plan['session_id'], catalog, unavailable, catalog_error)
            require(candidates == plan['merge_product_candidates'] and unresolved == plan['merge_unresolved_sources']
                    and warning == plan.get('merge_product_warning')
                    and plan.setdefault('merge_exact_catalog_version', exact_version) == exact_version,
                    '合并来源的款号依据已变化，请重新预览')

    def start(self, preview_id, *, background=True):
        with self.pipeline.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            job = self.task_dir(plan['task_id'])
            journal = job / 'task.json'
            recovered = self.worker_startup.reconcile(journal, durable_json)
            if recovered is not None:
                return recovered
            if journal.exists():
                return self.task(plan['task_id'])
            require(not self.sessions.busy, '请等待当前任务完成')
            require(plan['mode'] != 'merge' or 'merge_unresolved_sources' in plan, '旧合并预览需重新核对款号，请重新预览')
            with ExitStack() as admission:
                if plan['mode'] == 'suffix':
                    admission.enter_context(hold_suffix_root(plan))
                self._verify(plan)
            require(not any(Path(a).resolve().is_relative_to(Path(b).resolve()) or Path(b).resolve().is_relative_to(Path(a).resolve())
                            for a in plan['sources'] for b in self.pipeline.running_roots), '相关目录已有任务执行中')
            job.mkdir(exist_ok=True)
            task = {'task_id': plan['task_id'], 'mode': plan['mode'], 'version': self.pipeline.version, 'status': 'queued',
                    'output': str(job), 'destination': plan['destination'], 'worker_pid': os.getpid(),
                    'preparation_worker_claim': 1, 'progress': 0, 'total': len(plan['rows']), 'created_at': now()}
            with ExitStack() as pending_worker, task_journal.transaction(journal):
                if journal.is_file():
                    return task_journal.read_task(journal)
                require(pending_worker.enter_context(task_journal.worker_claim(journal, 'preparation')),
                        '本批准备任务正在执行')
                durable_json(job / 'plan.json', plan)
                durable_json(journal, task)
                activity = pending_worker.pop_all()
            self.sessions.busy.add('prep:' + plan['task_id'])
            self.sessions.busy.update(plan['session_revisions'])
            self.pipeline.running_roots.update(path_key(p) for p in plan['sources'])
            if background:
                try:
                    threading.Thread(target=self._execute, args=(plan, task, activity), daemon=True).start()
                except RuntimeError as exc:
                    failed = dict(task, status='prepare-failed', error=f'启动准备线程失败，请重新预览后执行：{exc}')
                    with activity:
                        try:
                            self.worker_startup.record_failure(journal, task, failed, durable_json)
                        finally:
                            self._release(plan)
                    return self.task(plan['task_id'])
                return task
            self._execute(plan, task, activity)
            return self.task(plan['task_id'])

    def _execute(self, plan, queued, activity):
        job = self.task_dir(plan['task_id'])
        journal = job / 'task.json'
        task = dict(queued, status='running')
        try:
            with self.sessions.lock, ExitStack() as leases:
                if not self.worker_startup.begin(journal, queued, task, 'prepare-failed', '请重新预览后执行。', durable_json):
                    return
                self._lock_sources(plan, leases)
                self._verify(plan)
                if plan['mode'] == 'merge':
                    with hold_directory(Path(plan['output_root']), plan['merge_output_root_id']):
                        self._merge(plan, task)
                else:
                    self._suffix(plan, task)
        except Exception as exc:
            task.update(status='prepare-failed', error=str(exc))
            record = job / 'rename-record.json'
            if record.exists() and load_json(record)['status'] in {'moving', 'needs-recovery'}:
                task['recovery_status'] = 'needs-recovery'
            durable_json(journal, task)
        finally:
            with activity:
                self._release(plan)

    def _release(self, plan):
        with self.pipeline.guard:
            self.sessions.busy.discard('prep:' + plan['task_id'])
            for sid in plan['session_revisions']:
                self.sessions.busy.discard(sid)
            for root in plan['sources']:
                self.pipeline.running_roots.discard(path_key(root))

    def _lock_sources(self, plan, leases, *, recovering=False):
        if plan['mode'] == 'suffix':
            leases.enter_context(hold_suffix_root(plan, recovering=recovering))
        roots = set(plan['sources'])
        for session_id in plan['session_revisions']:
            roots.add(read_draft_record(self.sessions.file(session_id))['root'])
        for root in sorted(roots, key=path_key):
            leases.enter_context(self.sessions.lock_root(root))

    def _merge(self, plan, task):
        parent, final = Path(plan['output_root']), Path(plan['destination'])
        stage = parent / ('.building-' + plan['task_id'])
        require(not any(path.exists() or path.is_symlink() for path in (stage, final)), '本批合并输出已被占用')
        published = False
        merge_output_files = []
        stage.mkdir()
        directory_id = identity(stage)
        try:
            with hold_directory(stage, directory_id):
                for count, row in enumerate(plan['rows'], 1):
                    copied = stage / Path(row['destination']).name
                    copied_id = copy_verified(row['source'], copied, row)
                    merge_output_files.append({'source_path': row['destination'], 'file_id': copied_id,
                                               'size': row['size'], 'sha256': row['sha256']})
                    task['progress'] = count
                    durable_json(self.task_dir(plan['task_id']) / 'task.json', task)
                self._verify(plan)
                verify_merge_directory(stage, directory_id, merge_output_files)
            job = self.task_dir(plan['task_id'])
            checkpoint = {'directory_id': directory_id, 'files': merge_output_files, 'session_id': uuid.uuid4().hex}
            durable_json(job / 'merge-publication.json', checkpoint)
            with self.sessions.lock_root(final):
                self.sessions.require_recovered_sources([*plan['sources'], final], excluding=plan['task_id'])
                require(not final.exists() and not final.is_symlink(), '本批合并输出已被占用')
                require(stage.resolve() == stage and identity(stage) == directory_id, '合并临时目录已变化')
                stage.rename(final)
                published = True
                result = self._finish_merge(plan, task, checkpoint)
                durable_json(job / 'task.json', result)
        except Exception as exc:
            if published:
                raise InputError(f'合并副本已保留在 {final}，请打开核对后继续。{exc}') from exc
            try:
                verify_merge_directory(stage, directory_id, merge_output_files)
                for row in merge_output_files:
                    path = stage / Path(row['source_path']).name
                    require(stage.resolve() == stage and identity(stage) == directory_id, '合并临时目录已变化')
                    remove_file_verified(path, row)
                remove_empty_directory_verified(stage, directory_id)
            except (OSError, ValueError) as cleanup:
                raise InputError(f'合并未发布；临时目录已保留在 {stage}，请核对后重新预览。{cleanup}。{exc}') from exc
            raise

    def _finish_merge(self, plan, task, checkpoint):
        final = Path(plan['destination'])
        files = checkpoint['files']
        planned = {path_key(row['destination']): (row['size'], row['sha256']) for row in plan['rows']}
        inventory = photo_inventory(files)
        require(len(files) == len(planned) and {key: value[1:] for key, value in inventory.items()} == planned,
                '合并副本记录与确认清单不一致')
        verify_merge_directory(final, checkpoint['directory_id'], files)
        self.sessions.remember_colors(plan['rows'], plan['task_id'])
        candidates = merge_product_candidates(plan)
        session_id = checkpoint['session_id']
        state = self.sessions.load(session_id) if self.sessions.file(session_id).is_file() else None
        if state is None or state['revision'] == 0 and (state.get('product_proof') or {}).get('kind') != 'merge':
            state = self.sessions.open_root(final, session_id=session_id,
                                            merge_products=[] if plan['merge_unresolved_sources'] else candidates,
                                            merge_catalog_version=plan.get('merge_catalog_version'), merge_output_files=files,
                                            merge_exact_catalog_version=plan.get('merge_exact_catalog_version'),
                                            merge_colors=plan['rows'])
        require(path_key(state['root']) == path_key(final) and photo_inventory(state['files']) == inventory,
                '合并草稿的图片已变化，请打开核对后继续')
        require({path.name for path in final.iterdir()} == {Path(row['source_path']).name for row in files},
                '合并目录含有本批以外的内容')
        result = dict(task, status='merge-ready', session_id=session_id, image_count=len(files), merge_product=state['product'],
                      merge_product_candidates=candidates, merge_output_files=files)
        if warning := plan.get('merge_product_warning'):
            result['merge_product_warning'] = warning
        elif plan.get('merge_product') and not state['product']:
            result['merge_product_warning'] = '已合并副本。预览中的款号暂时无法核实，请恢复报告并确认款号后再出图。'
        result.pop('error', None)
        return result

    def _sync_paths(self, rows, destination, session_ids):
        lookup = {tuple(r['file_id']): r for r in rows}
        path_fields = ('source',) if destination == 'destination' else ('source', 'destination')
        affected = []
        for session_id in session_ids:
            state = self.sessions.load(session_id)
            matched = changed = False
            for row, move in matching_suffix_moves(state['files'], lookup, path_fields):
                matched = True
                target = str(in_namespace_of(move[destination], row['source_path']))
                if row['source_path'] != target:
                    row['source_path'] = target
                    changed = True
            if changed:
                state['revision'] += 1
                self.sessions.persist(state)
            if matched:
                affected.append(state['session_id'])
        return affected

    @staticmethod
    def _renamed_suffix_task(task, plan, record_file, record):
        affected = record.get('affected_session_ids')
        if affected is None:
            # Older applied receipts saved the drafts just before synchronization.
            moves = {tuple(row['file_id']): row for row in plan['rows']}
            affected = [sid for sid, state in record['states_before'].items()
                        if any(matching_suffix_moves(state['files'], moves, ('source', 'destination')))]
        renamed = dict(task, status='renamed', progress=len(plan['rows']), affected_session_ids=affected,
                       rename_record=str(record_file), image_count=len(plan['rows']))
        if plan.get('suffix_draft_warnings'):
            renamed['suffix_draft_warnings'] = plan['suffix_draft_warnings']
        renamed.pop('recovery_status', None)
        renamed.pop('error', None)
        return renamed

    def _suffix(self, plan, task):
        job = self.task_dir(plan['task_id'])
        states_before = {sid: self.sessions.load(sid) for sid in plan['session_revisions']}
        record = {'format': 'glassbox-suffix-record', 'format_version': 3, 'status': 'prepared', 'task_id': plan['task_id'],
                  'allowed_roots': plan['sources'], 'entries': [dict(id=r['id'], old=r['source'], new=r['destination'],
                  temporary=None, **{k: r[k] for k in ('size', 'sha256', 'file_id')}) for r in plan['rows']],
                  'states_before': states_before, 'suffix_root_id': plan['suffix_root_id'], 'created_at': now()}
        record_file = job / 'rename-record.json'
        durable_json(record_file, record)
        transitioned = False
        try:
            transition(record, record_file, 'new')
            transitioned = True
            affected = self._sync_paths(plan['rows'], 'destination', states_before)
            self.sessions.remember_colors(plan['rows'], plan['task_id'])
            record.update(status='applied', affected_session_ids=affected)
            durable_json(record_file, record)
            durable_json(job / 'task.json', self._renamed_suffix_task(task, plan, record_file, record))
        except Exception as exc:
            if not transitioned and record['status'] == 'prepared':
                # The original files and drafts have not been touched.
                raise
            record['error'] = str(exc)
            try:
                transition(record, record_file, 'old')
                for state in states_before.values():
                    self.sessions.persist(state)
                self.sessions.forget_colors(plan['rows'], plan['task_id'])
                record['status'] = 'rolled-back'
            except Exception as rollback:
                record.update(status='needs-recovery', recovery_error=str(rollback))
            durable_json(record_file, record)
            raise

    @staticmethod
    def _undone_task(task, record):
        undone = dict(task, status='undone', recovery_status=None,
                      affected_session_ids=record.get('affected_session_ids', task.get('affected_session_ids', [])))
        undone.pop('error', None)
        return undone

    def undo(self, job_id):
        with self.pipeline.guard, self.sessions.lock, ExitStack() as leases:
            require(not self.sessions.busy, '请等待当前任务完成')
            job = self.task_dir(job_id)
            task = self.task(job_id)
            require(task['mode'] == 'suffix', '合并只创建副本，无需撤销原件')
            require(task['status'] not in {'queued', 'running'}, '本批仍在执行')
            plan = load_json(job / 'plan.json')
            record_file = job / 'rename-record.json'
            # Replaying a completed undo does not require the original drafts.
            if task['status'] == 'undone':
                record = load_json(record_file)
                self._validate_suffix_record(record_file, task, plan, record)
                require(record['status'] == 'undone', '后缀撤销状态与本批记录不一致')
                return task
            self._lock_sources(plan, leases, recovering=True)
            states = self._states((row[key] for row in plan['rows'] for key in ('source', 'destination')),
                                  required=plan['session_revisions'], skip_unavailable=True)
            for state in states:
                leases.enter_context(self.sessions.lock_root(state['root']))
            task = self.task(job_id)
            record = load_json(record_file)
            self._validate_suffix_record(record_file, task, plan, record)
            if task['status'] == 'undone':
                require(record['status'] == 'undone', '后缀撤销状态与本批记录不一致')
                return task
            require(record['status'] in {'applied', 'moving', 'needs-recovery'}, '本批未改名或已经撤销')
            if record['status'] == 'applied':
                self.sessions.require_recovered_sources(record['allowed_roots'], excluding=job_id)
                require_latest_rename(self.sessions.workspace, Path(plan['destination']), job_id,
                                      record.get('created_at') or task.get('created_at'), record['entries'])
            # Older failed preflights attempted a rollback even before the first staging move.
            # Every actual move recorded its temporary path before touching an original.
            never_staged = (record['status'] == 'needs-recovery' and record.get('error') and record.get('recovery_error')
                            and record['entries'] and all('temporary' in row and row['temporary'] is None
                                                         for row in record['entries']))
            if never_staged:
                affected_session_ids = []
            else:
                transition(record, record_file, 'old')
                affected_session_ids = self._sync_paths(plan['rows'], 'source', [state['session_id'] for state in states])
            record.update(status='undone', affected_session_ids=affected_session_ids)
            durable_json(record_file, record)
            task = self._undone_task(task, record)
            durable_json(job / 'task.json', task)
            return task
