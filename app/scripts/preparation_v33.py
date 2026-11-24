"""Previewed folder copies and reversible suffix naming, with no ASIN dependency."""
from __future__ import annotations

import copy
import os
import re
import shutil
import threading
import uuid
from datetime import datetime
from pathlib import Path

import image_zip
from image_zip import InputError, load_json, require, sha256
from pipeline_v3 import transition, process_alive
from pipeline_v32 import copy_verified
from rename_files import durable_json, valid_name
from session_v3 import BASIC_COLORS, identity, infer_color, infer_product, natural, now, path_key, photo_inventory
from session_v33 import merge_product_candidates, resolve_merge_product


def remove_owned_tree(path, parent, expected_name):
    path, parent = Path(path), Path(parent).resolve()
    require(path.resolve().parent == parent and path.name == expected_name and not path.is_symlink(),
            '临时目录超出本批范围，停止清理')
    if path.exists():
        shutil.rmtree(path)


class Preparation:
    def __init__(self, sessions, pipeline):
        self.sessions, self.pipeline = sessions, pipeline
        self.plans = sessions.workspace / 'prep-previews-v33'
        self.tasks = sessions.workspace / 'prep-tasks-v33'
        self.plans.mkdir(parents=True, exist_ok=True)
        self.tasks.mkdir(parents=True, exist_ok=True)

    def task_dir(self, job_id):
        require(isinstance(job_id, str) and re.fullmatch(r'prep-[0-9a-f]{24}', job_id), '无效的准备批次')
        return self.tasks / job_id

    def task(self, job_id):
        path = self.task_dir(job_id) / 'task.json'
        require(path.is_file(), '找不到文件夹准备批次')
        task = load_json(path)
        if task['status'] in {'queued', 'running'} and not process_alive(task.get('worker_pid')):
            record = path.parent / 'rename-record.json'
            status = load_json(record)['status'] if record.exists() else None
            task.update(status='prepare-failed', error='上次执行中断，请按本批记录恢复或重新预览')
            if status in {'moving', 'needs-recovery', 'applied'}:
                task['recovery_status'] = 'needs-recovery'
            durable_json(path, task)
        return task

    def preview(self, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '无效准备预览')
        path = self.plans / (preview_id + '.json')
        require(path.is_file(), '准备预览不存在，请重新预览')
        return load_json(path)

    def _states(self, paths):
        keys = {path_key(p) for p in paths}
        states = []
        for file in self.sessions.session_paths():
            state = load_json(file)
            if any(path_key(f['source_path']) in keys for f in state['files']):
                states.append(self.sessions.load(file.parent.name))
        return sorted(states, key=lambda s: s.get('updated_at', ''), reverse=True)

    def _scan(self, root, active_session=None):
        root = Path(str(root).strip().strip('"')).resolve()
        require(root.is_dir() and not self.sessions.workspace.is_relative_to(root), '请选择有效的图片目录')
        paths = sorted((p for p in root.rglob('*') if p.is_file()), key=lambda p: natural(p.relative_to(root).as_posix()))
        photos = [p for p in paths if p.suffix.lower() in image_zip.PHOTO_EXT]
        states = self._states(photos)
        active = next((s for s in states if s['session_id'] == active_session), states[0] if states else None)
        by_path = {path_key(f['source_path']): f for f in active['files']} if active else {}
        data = self.sessions.catalog()
        product = (active['product'] if active else '') or infer_product(data, root.name)
        colors = list(data['products'].get(product, {}).get('colors', {}))
        known = colors or list(dict.fromkeys([c[0] for c in BASIC_COLORS] + data['all_colors']))
        hints, rows = self.sessions.hints(), []
        for path in photos:
            require(path.resolve().is_relative_to(root), '源目录包含外部图片链接，请选择实际目录')
            digest, file_id = sha256(path), identity(path)
            old = by_path.get(path_key(path))
            color = infer_color(path.name, known)
            if old and old['file_id'] == file_id and old['sha256'] == digest:
                color = old['color']
            else:
                hint = self.sessions.color_hint(path, digest, hints)
                if hint:
                    color = hint['color']
            rows.append({'id': uuid.uuid4().hex, 'source': str(path), 'size': path.stat().st_size,
                         'sha256': digest, 'file_id': file_id, 'color': color, 'product': product})
        return root, rows, len(paths) - len(photos), states

    def _merge_products(self, scans, active_session, catalog):
        candidates = {}
        unresolved = []
        source_product = getattr(self.sessions, 'merge_source_product', None)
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
            proofs = [source_product(state, root) if source_product else state['product'] or None
                      for state in considered]
            root_products = {product for product in proofs if product}
            if root_products:
                candidates.update((product.casefold(), product) for product in sorted(root_products))
            elif '' in proofs:
                unresolved.append(str(root))
            else:
                prepared = self.sessions.find_merge_products(root, rows)
                if prepared == []:
                    unresolved.append(str(root))
                if prepared is not None:
                    candidates.update((product.casefold(), product) for product in prepared)
                else:
                    product = infer_product(catalog, root.name)
                    if product:
                        candidates[product.casefold()] = product
        return sorted(candidates.values(), key=str.casefold), unresolved

    def prepare(self, mode, *, sources=None, root=None, output_root=None, suffix='-', session_id=None):
        require(mode in {'merge', 'suffix'}, '未知文件夹准备方式')
        with self.sessions.lock:
            require(not self.sessions.busy, '请等待当前任务完成')
            if mode == 'merge':
                require(isinstance(sources, list) and len(sources) >= 2, '请添加至少两个源文件夹')
                scans = [self._scan(p, session_id) for p in sources]
                roots = [p for p, *_ in scans]
                require(len({path_key(p) for p in roots}) == len(roots), '源目录重复')
                require(not any(a != b and (a.is_relative_to(b) or b.is_relative_to(a)) for a in roots for b in roots),
                        '源目录互相包含，请移除重复范围')
                output = Path(str(output_root or '').strip().strip('"')).resolve()
                require(output_root and output.is_dir() and not any(output.is_relative_to(p) for p in roots),
                        '请选择源目录之外的已有保存位置')
            else:
                require(isinstance(suffix, str) and suffix, '后缀不能为空')
                scans = [self._scan(root, session_id)]
                roots = [scans[0][0]]
                output = None
            rows = [r for _, items, _, _ in scans for r in items]
            require(rows, '源目录没有图片')
            job_id = 'prep-' + uuid.uuid4().hex[:24]
            final = output / (roots[0].name + '-合并-' + datetime.now().strftime('%Y%m%d-%H%M%S-') + job_id[-6:]) if output else None
            used = set()
            for row in rows:
                source = Path(row['source'])
                if mode == 'merge':
                    name, number = source.name, 2
                    while name.casefold() in used:
                        name = source.stem + '-' + str(number) + source.suffix
                        number += 1
                    used.add(name.casefold())
                    row['destination'] = str(final / name)
                else:
                    name = source.stem + suffix + source.suffix
                    valid_name(name)
                    target = source.with_name(name)
                    require(path_key(target) not in used, '多张图片将同名：' + name)
                    used.add(path_key(target))
                    row['destination'] = str(target)
            if mode == 'suffix':
                require(len({tuple(r['file_id']) for r in rows}) == len(rows), '多张图片指向同一文件，无法安全改名')
                for row in rows:
                    require(not Path(row['destination']).exists(),
                            '目标名称已被其他文件占用：' + row['destination'])
            states = {s['session_id']: s for _, _, _, values in scans for s in values}
            plan = {'preview_id': uuid.uuid4().hex, 'task_id': job_id, 'mode': mode, 'version': self.pipeline.version,
                    'sources': [str(p) for p in roots], 'rows': rows, 'skipped_non_images': sum(n for _, _, n, _ in scans),
                    'output_root': str(output) if output else None, 'destination': str(final) if final else str(roots[0]),
                    'suffix': suffix if mode == 'suffix' else None, 'session_id': session_id,
                    'session_revisions': {sid: s['revision'] for sid, s in states.items()}, 'created_at': now()}
            if mode == 'merge':
                catalog = self.sessions.catalog()
                candidates, unresolved = self._merge_products(scans, session_id, catalog)
                plan.update(merge_product_candidates=candidates, merge_catalog_version=catalog['version'],
                            merge_unresolved_sources=unresolved,
                            merge_product='' if unresolved else resolve_merge_product(catalog, candidates))
            durable_json(self.plans / (plan['preview_id'] + '.json'), plan)
            return plan

    def _verify(self, plan):
        roots = [Path(value) for value in plan['sources']]
        if plan['mode'] == 'merge':
            catalog = self.sessions.catalog()
            require(catalog['version'] == plan.get('merge_catalog_version'), '商品报告已变化，请重新预览')
        expected = {path_key(r['source']): r for r in plan['rows']}
        actual = set()
        for root in roots:
            require(root.is_dir(), '源目录不存在')
            actual.update(path_key(p) for p in root.rglob('*') if p.is_file() and p.suffix.lower() in image_zip.PHOTO_EXT)
        require(actual == set(expected), '源目录图片清单已变化，请重新预览')
        for key, row in expected.items():
            path = Path(row['source'])
            require(any(path.resolve().is_relative_to(Path(p).resolve()) for p in plan['sources']), '图片超出本批范围')
            require(path.is_file() and identity(path) == row['file_id'] and path.stat().st_size == row['size'] and sha256(path) == row['sha256'],
                    '源图片缺失或已改动：' + path.name)
        for sid, revision in plan['session_revisions'].items():
            require(self.sessions.load(sid)['revision'] == revision, '相关排图任务已变化，请重新预览')
        if plan['mode'] == 'merge':
            scans = []
            for root in roots:
                rows = [row for row in plan['rows'] if Path(row['source']).is_relative_to(root)]
                scans.append((root, rows, 0, self._states([row['source'] for row in rows])))
            candidates, unresolved = self._merge_products(scans, plan['session_id'], catalog)
            require(candidates == plan['merge_product_candidates'] and unresolved == plan['merge_unresolved_sources'],
                    '合并来源的款号依据已变化，请重新预览')

    def start(self, preview_id, *, background=True):
        with self.pipeline.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            job = self.task_dir(plan['task_id'])
            if (job / 'task.json').exists():
                return self.task(plan['task_id'])
            require(not self.sessions.busy, '请等待当前任务完成')
            require(plan['mode'] != 'merge' or 'merge_unresolved_sources' in plan, '旧合并预览需重新核对款号，请重新预览')
            self._verify(plan)
            require(not any(Path(a).resolve().is_relative_to(Path(b).resolve()) or Path(b).resolve().is_relative_to(Path(a).resolve())
                            for a in plan['sources'] for b in self.pipeline.running_roots), '相关目录已有任务执行中')
            job.mkdir(exist_ok=False)
            task = {'task_id': plan['task_id'], 'mode': plan['mode'], 'version': self.pipeline.version, 'status': 'queued',
                    'output': str(job), 'destination': plan['destination'], 'worker_pid': os.getpid(),
                    'progress': 0, 'total': len(plan['rows']), 'created_at': now()}
            durable_json(job / 'plan.json', plan)
            durable_json(job / 'task.json', task)
            self.sessions.busy.add('prep:' + plan['task_id'])
            self.sessions.busy.update(plan['session_revisions'])
            self.pipeline.running_roots.update(path_key(p) for p in plan['sources'])
            if background:
                threading.Thread(target=self._execute, args=(plan,), daemon=True).start()
            else:
                self._execute(plan)
            return self.task(plan['task_id'])

    def _execute(self, plan):
        job = self.task_dir(plan['task_id'])
        task = self.task(plan['task_id'])
        try:
            with self.sessions.lock:
                task['status'] = 'running'
                durable_json(job / 'task.json', task)
                self._verify(plan)
                if plan['mode'] == 'merge':
                    self._merge(plan, task)
                else:
                    self._suffix(plan, task)
        except Exception as exc:
            task.update(status='prepare-failed', error=str(exc))
            record = job / 'rename-record.json'
            if record.exists() and load_json(record)['status'] in {'moving', 'needs-recovery'}:
                task['recovery_status'] = 'needs-recovery'
            durable_json(job / 'task.json', task)
        finally:
            with self.pipeline.guard:
                self.sessions.busy.discard('prep:' + plan['task_id'])
                for sid in plan['session_revisions']:
                    self.sessions.busy.discard(sid)
                for root in plan['sources']:
                    self.pipeline.running_roots.discard(path_key(root))

    def _merge(self, plan, task):
        parent, final = Path(plan['output_root']), Path(plan['destination'])
        stage = parent / ('.building-' + plan['task_id'])
        require(not stage.exists() and not final.exists(), '本批合并输出已被占用')
        hints_before, published = self.sessions.hints(), False
        merge_output_files = []
        stage.mkdir()
        try:
            for count, row in enumerate(plan['rows'], 1):
                copied = stage / Path(row['destination']).name
                copy_verified(row['source'], copied, row)
                merge_output_files.append({'source_path': row['destination'], 'file_id': identity(copied),
                                           'size': row['size'], 'sha256': row['sha256']})
                task['progress'] = count
                durable_json(self.task_dir(plan['task_id']) / 'task.json', task)
            self._verify(plan)
            stage.rename(final)
            published = True
            self.sessions.remember_colors(plan['rows'], plan['task_id'])
            candidates = merge_product_candidates(plan)
            state = self.sessions.open_root(final, merge_products=[] if plan['merge_unresolved_sources'] else candidates,
                                            merge_catalog_version=plan.get('merge_catalog_version'),
                                            merge_output_files=merge_output_files)
            task.update(status='merge-ready', session_id=state['session_id'], image_count=len(plan['rows']),
                        merge_product=state['product'], merge_product_candidates=candidates,
                        merge_output_files=merge_output_files)
            durable_json(self.task_dir(plan['task_id']) / 'task.json', task)
        except Exception:
            durable_json(self.sessions.hints_file, hints_before)
            remove_owned_tree(final if published else stage, parent, final.name if published else stage.name)
            raise

    def _sync_paths(self, rows, destination):
        lookup = {tuple(r['file_id']): r for r in rows}
        for file in self.sessions.session_paths():
            state = self.sessions.load(file.parent.name)
            changed = False
            for row in state['files']:
                move = lookup.get(tuple(row['file_id']))
                if move and row['sha256'] == move['sha256'] and path_key(row['source_path']) in {path_key(move['source']), path_key(move['destination'])}:
                    row['source_path'] = move[destination]
                    changed = True
            if changed:
                state['revision'] += 1
                self.sessions.persist(state)

    def _suffix(self, plan, task):
        job = self.task_dir(plan['task_id'])
        states_before = {sid: self.sessions.load(sid) for sid in plan['session_revisions']}
        hints_before = self.sessions.hints()
        record = {'format': 'glassbox-suffix-record', 'format_version': 3, 'status': 'prepared',
                  'allowed_roots': plan['sources'], 'entries': [dict(id=r['id'], old=r['source'], new=r['destination'],
                  temporary=None, **{k: r[k] for k in ('size', 'sha256', 'file_id')}) for r in plan['rows']],
                  'states_before': states_before, 'hints_before': hints_before}
        record_file = job / 'rename-record.json'
        durable_json(record_file, record)
        try:
            transition(record, record_file, 'new')
            self._sync_paths(plan['rows'], 'destination')
            self.sessions.remember_colors(plan['rows'], plan['task_id'])
            record['status'] = 'applied'
            durable_json(record_file, record)
            task.update(status='renamed', progress=len(plan['rows']), affected_session_ids=list(states_before),
                        rename_record=str(record_file), image_count=len(plan['rows']))
            durable_json(job / 'task.json', task)
        except Exception as exc:
            record['error'] = str(exc)
            try:
                transition(record, record_file, 'old')
                for state in states_before.values():
                    self.sessions.persist(state)
                durable_json(self.sessions.hints_file, hints_before)
                record['status'] = 'rolled-back'
            except Exception as rollback:
                record.update(status='needs-recovery', recovery_error=str(rollback))
            durable_json(record_file, record)
            raise

    def undo(self, job_id):
        with self.pipeline.guard, self.sessions.lock:
            require(not self.sessions.busy, '请等待当前任务完成')
            job = self.task_dir(job_id)
            task = self.task(job_id)
            require(task['mode'] == 'suffix', '合并只创建副本，无需撤销原件')
            record_file = job / 'rename-record.json'
            record = load_json(record_file)
            require(record['status'] in {'applied', 'moving', 'needs-recovery'}, '本批未改名或已经撤销')
            transition(record, record_file, 'old')
            plan = load_json(job / 'plan.json')
            self._sync_paths(plan['rows'], 'source')
            record['status'] = 'undone'
            durable_json(record_file, record)
            task.update(status='undone', recovery_status=None)
            durable_json(job / 'task.json', task)
            return task
