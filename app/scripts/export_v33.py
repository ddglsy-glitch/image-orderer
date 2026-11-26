"""Read-only ASIN output from explicit color/slot selections, including registered backups."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
import uuid
import zipfile
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import image_zip
import task_journal
import scope_v32 as scopes
from image_zip import color_key, load_json, require, sha256
from pipeline_v32 import copy_verified
from preparation_v33 import remove_owned_tree
from rename_files import durable_json, valid_name
from session_v3 import check_file, identity, now, path_key, position, slot
from catalog_data import CATALOG_REQUIRED, color_spelling


STAGE_OWNER = '.owner-v33.json'
STAGE_PAYLOAD = 'delivery'


class SlotExport:
    def __init__(self, pipeline):
        self.pipeline, self.sessions = pipeline, pipeline.sessions
        self.worker_startup = task_journal.WorkerStartup()

    def selection(self, state, colors=None, slots=None):
        known, exact = {}, {}
        for row in state['files']:
            if row['color']:
                known.setdefault(color_key(row['color']), set()).add(row['color'])
                exact.setdefault(color_spelling(row['color']), set()).add(row['color'])
        requested = list(dict.fromkeys(row['color'] for row in state['files'] if row['color'])) if colors is None else colors
        require(isinstance(requested, list) and requested, '请选择至少一个有图片的颜色')
        chosen = []
        for color in requested:
            require(isinstance(color, str), '找不到唯一的有图颜色：' + str(color))
            candidates = exact.get(color_spelling(color)) or known.get(color_key(color), set())
            require(len(candidates) == 1, '找不到唯一的有图颜色：' + color)
            label = next(iter(candidates))
            require(label not in chosen, '所选颜色重复')
            chosen.append(label)
        values = ['MAIN'] if slots is None else slots
        require(isinstance(values, list) and values, '请选择至少一个位置')
        numbers = [position(value) for value in values]
        require(len(set(numbers)) == len(numbers), '位置重复')
        values = [slot(n) for n in sorted(numbers)]
        rows = [row for row in state['files'] if row['color'] in chosen and row['position'] in numbers]
        require(rows, '所选颜色和位置都没有图片，无法生成')
        missing = [{'color': color, 'slots': [value for value in values if not any(
            row['color'] == color and row['position'] == position(value) for row in rows)]} for color in chosen]
        missing = [r for r in missing if r['slots']]
        return chosen, values, rows, missing

    def signature(self, state, colors, slots):
        _, _, rows, missing = self.selection(state, colors, slots)
        value = {'product': state['product'], 'catalog_version': state['catalog_version'], 'colors': colors, 'slots': slots,
                 'files': [{k: row[k] for k in ('id', 'source_path', 'file_id', 'sha256', 'size', 'color', 'position')}
                           for row in sorted(rows, key=lambda f: f['id'])], 'missing': missing}
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def prepare(self, session_id, action='package', *, colors=None, slots=None, output_root=None,
                mapping_override=None, mapping_path=None, expected_mapping_sha256=None):
        require(action in {'images', 'package'}, '按位置生成只支持 ASIN 图片或 ZIP')
        with self.sessions.lock:
            require(session_id not in self.sessions.busy, '任务正在执行')
            state = self.sessions.load(session_id)
            chosen, values, rows, missing = self.selection(state, colors, slots)
            allowed = self.sessions.allowed(state)
            for row in rows:
                check_file(row, allowed)
                require(row['supported'] and Path(row['source_path']).suffix.lower() in image_zip.SUPPORTED,
                        '所选图片格式不能输出：' + Path(row['source_path']).name)
            require(state['product'], '请先明确款号或 seller SKU')
            self.sessions.check_product(state)
            participating = list(dict.fromkeys(r['color'] for r in rows))
            scope = {'mode': 'colors', 'colors': participating}
            if mapping_override is None:
                require(state['catalog_version'], CATALOG_REQUIRED)
                mapping = scopes.mapping_for(self.sessions.catalog(state['catalog_version']), state['product'], scope, participating)
                catalog_file = self.sessions.workspace / 'catalogs' / state['catalog_version'] / 'catalog.json'
            else:
                require(mapping_path, '临时映射需要记录来源文件')
                mapping, catalog_file = mapping_override, Path(mapping_path).resolve()
            self.sessions.check_mapping_colors(state, mapping, participating, '商品报告' if mapping_override is None else '临时映射')
            normalized = scopes.normalize_mapping(mapping, [{'label': c, 'order': [r['id'] for r in rows if r['color'] == c]}
                                                            for c in participating], scope)
            entries, targets = [], set()
            for row in rows:
                for asin in normalized[color_key(row['color'])]:
                    value = slot(row['position'])
                    require((asin, value) not in targets, '重复目标槽位：' + asin + '.' + value)
                    targets.add((asin, value))
                    entries.append({'id': row['id'], 'source': row['source_path'], 'target': asin + '.' + value + Path(row['source_path']).suffix.lower(),
                                    'color': row['color'], 'asin': asin, 'slot': value, 'size': row['size'], 'sha256': row['sha256'],
                                    'file_id': row['file_id']})
            image_zip.split_entries(entries)
            output = Path(str(output_root or self.sessions.settings()['output_root'] or '')).resolve()
            require((output_root or self.sessions.settings()['output_root']) and output.is_dir(), '请先选择已有输出目录')
            require(not any(output.is_relative_to(p.resolve()) for p in allowed), '输出目录须位于原图和备用目录之外')
            valid_name(state['product'])
            job_id = 'v3-' + uuid.uuid4().hex[:24]
            delivery = output / (state['product'] + '_' + job_id)
            require(not delivery.exists(), '输出批次已存在')
            mapping_sha256 = sha256(catalog_file)
            if expected_mapping_sha256:
                require(mapping_sha256 == expected_mapping_sha256, '读取期间临时映射已变化，请重新预览')
            plan = {'kind': 'slot-export', 'operation': 'export-only', 'tool_version': self.pipeline.version, 'preview_id': uuid.uuid4().hex,
                    'job_id': job_id, 'session_id': session_id, 'root': state['root'], 'revision': state['revision'],
                    'product': state['product'], 'catalog_version': state['catalog_version'], 'colors': chosen, 'slots': values,
                    'output_mode': 'images' if action == 'images' else 'zip', 'action': action, 'missing': missing,
                    'source_files': copy.deepcopy(rows), 'entries': entries, 'allowed_roots': [str(p) for p in allowed],
                    'mapping': mapping, 'catalog_file': str(catalog_file), 'mapping_sha256': mapping_sha256,
                    'output_root': str(output), 'delivery_root': str(delivery), 'created_at': now(),
                    'output_count': len(entries), 'asin_count': len({e['asin'] for e in entries}),
                    'signature': self.signature(state, chosen, values)}
            durable_json(self.pipeline.previews / (plan['preview_id'] + '.json'), plan)
            return plan

    def retry_state(self, state, plan):
        return state

    def validate_selection(self, state, plan, *, retry=False):
        if retry:
            self.sessions.check_retry_product(state, plan.get('created_at'),
                                               selected_ids={row['id'] for row in plan['source_files']})
        candidate = self.retry_state(state, plan) if retry else state
        require(self.signature(candidate, plan['colors'], plan['slots']) == plan['signature'], '所选图片、位置或数据版本已变化，请重新预览')

    def validate(self, plan, *, retry=False):
        state = self.sessions.load(plan['session_id'])
        if not retry:
            self.sessions.check_product(state)
        self.validate_selection(state, plan, retry=retry)
        for row in plan['source_files']:
            check_file(row, self.sessions.allowed(state))
        require(sha256(plan['catalog_file']) == plan['mapping_sha256'], '固定映射发生变化，请提供原版本或重新预览')
        return state

    def manifest(self, plan, confirmed=True):
        return {'format': 'glassbox-image-order', 'format_version': 5, 'tool_version': self.pipeline.version,
                'kind': 'confirmed' if confirmed else 'draft', 'operation': 'export-only', 'task_id': plan['session_id'],
                'source_root': plan['root'], 'product': plan['product'], 'catalog_version': plan['catalog_version'],
                'source_preview_id': plan['preview_id'],
                'colors': plan['colors'], 'slots': plan['slots'], 'action': plan['action'], 'output_root': plan['output_root'],
                'files': plan['source_files'], 'selection_signature': plan['signature'], 'missing': plan['missing'], 'exported_at': now()}

    def from_manifest(self, data, *, output_root=None):
        require(data.get('format') == 'glassbox-image-order' and data.get('format_version') == 5
                and data.get('kind') == 'confirmed' and data.get('operation') == 'export-only', '需要第5版已确认的只读输出清单')
        original = self.pipeline.preview(data['source_preview_id'])
        require(original.get('operation') == 'export-only' and original['session_id'] == data['task_id']
                and original['signature'] == data['selection_signature'] and original['colors'] == data['colors']
                and original['slots'] == data['slots'] and original['action'] == data['action']
                and original['output_root'] == data['output_root'], '确认单与本机预览记录不一致，请重新预览')
        require(sha256(original['catalog_file']) == original['mapping_sha256'], '确认单使用的映射已变化')
        older_preview = original.get('tool_version') != self.pipeline.version
        if older_preview:
            pinned = self.sessions.workspace / 'catalogs' / str(original['catalog_version']) / 'catalog.json'
            require(Path(original['catalog_file']).resolve() == pinned.resolve(),
                    '旧版确认单使用临时映射，请用当前版本重新预览并核对 ASIN')
        plan = self.prepare(data['task_id'], data['action'], colors=data['colors'], slots=data['slots'],
                            output_root=output_root or original['output_root'],
                            mapping_override=None if older_preview else original['mapping'],
                            mapping_path=original['catalog_file'], expected_mapping_sha256=original['mapping_sha256'])
        require(plan['signature'] == data['selection_signature'], '确认清单与当前所选图片不一致，请重新预览')
        if older_preview:
            expected = {(row['id'], row['target']) for row in original['entries']}
            actual = {(row['id'], row['target']) for row in plan['entries']}
            require(actual == expected, '旧版确认单的 ASIN 名称与当前校验结果不同，请重新预览并确认')
        return plan

    def start(self, preview_id, *, background=True):
        with self.pipeline.guard, self.sessions.lock:
            return self._start(self.pipeline.preview(preview_id), background=background)

    def retry(self, job_id, *, background=True):
        with self.pipeline.guard, self.sessions.lock:
            task = self.pipeline.task(job_id)
            require(task['status'] == 'package-failed', '本批不需要重试')
            plan = load_json(self.pipeline.task_path(job_id) / 'plan-v33.json')
            require(plan['operation'] == 'export-only' and plan['job_id'] == job_id
                    and plan['session_id'] == task['session_id'], '本批按位置输出记录不匹配')
            return self._start(plan, background=background, observed=task)

    def _start(self, plan, *, background, observed=None):
        retry = observed is not None
        job = self.pipeline.task_path(plan['job_id'])
        journal = job / 'task.json'
        if not retry:
            recovered = self.reconcile_startup(journal)
            if recovered is not None:
                return recovered
            if journal.exists():
                return self.pipeline.task(plan['job_id'])
        require(plan['session_id'] not in self.sessions.busy and path_key(plan['root']) not in self.pipeline.running_roots,
                '相关目录已有任务执行中')
        self.validate(plan, retry=retry)
        task = {'task_id': plan['job_id'], 'version': self.pipeline.version, 'operation': 'export-only', 'status': 'queued',
                'stage': 'exporting', 'session_id': plan['session_id'], 'root': plan['root'], 'product': plan['product'],
                'catalog_version': plan['catalog_version'], 'colors': plan['colors'], 'slots': plan['slots'], 'missing': plan['missing'],
                'scope': {'mode': 'colors', 'colors': plan['colors']}, 'output_mode': plan['output_mode'], 'action': plan['action'],
                'output': str(job), 'output_root': plan['output_root'], 'delivery_root': plan['delivery_root'], 'created_at': plan['created_at'],
                'image_count': plan['output_count'], 'zip_files': [], 'worker_pid': os.getpid(), 'started_at': now()}
        if retry:
            task_journal.claim_transition(journal, observed, task, durable_json)
        else:
            job.mkdir(exist_ok=True)
            with task_journal.transaction(journal):
                if journal.is_file():
                    return load_json(journal)
                durable_json(job / 'plan-v33.json', plan)
                durable_json(job / 'input-order-v5.json', self.manifest(plan))
                durable_json(journal, task)
        self.sessions.busy.add(plan['session_id'])
        self.pipeline.running_roots.add(path_key(plan['root']))
        if background:
            threading.Thread(target=self._execute, args=(plan, task), kwargs={'retry': retry}, daemon=True).start()
            return task
        self._execute(plan, task, retry=retry)
        return self.pipeline.task(plan['job_id'])

    def reconcile_startup(self, journal):
        return self.worker_startup.reconcile(journal, durable_json)

    def _execute(self, plan, queued, *, retry=False):
        job = self.pipeline.task_path(plan['job_id'])
        journal = job / 'task.json'
        task = dict(queued, status='running', stage='exporting')
        parent, final = Path(plan['output_root']), Path(plan['delivery_root'])
        stage = parent / ('.building-' + plan['job_id'])
        payload = stage / STAGE_PAYLOAD
        owner = {'job_id': plan['job_id'], 'signature': plan['signature']}
        published, stage_created = False, False
        try:
            with self.sessions.lock, ExitStack() as leases:
                if not self.worker_startup.begin(journal, queued, task, 'package-failed', '可以按原范围重试。', durable_json):
                    return
                leases.enter_context(self.sessions.lock_root(plan['root']))
                root = Path(plan['root'])
                for folder in {Path(entry['source']).parent for entry in plan['entries']}:
                    if not folder.is_relative_to(root):
                        leases.enter_context(self.sessions.lock_root(folder))
                self.validate(plan, retry=retry)
                require(final.parent == parent and final.resolve() == final, '输出目录超出本批范围')
                if final.exists():
                    self._adopt_completed(plan, task)
                    self._remove_empty_stage(stage, owner)
                    self._finish(plan, task)
                    return
                if self._recover_stage(plan, task, stage, final, owner):
                    published = True
                    self._finish(plan, task)
                    return
                self._create_stage(stage, owner)
                stage_created = True
                payload.mkdir()
                if plan['output_mode'] == 'images':
                    images = payload / 'ASIN图片'
                    images.mkdir()
                    for index, entry in enumerate(plan['entries'], 1):
                        copy_verified(entry['source'], images / entry['target'], entry)
                        task['progress'] = index
                        durable_json(job / 'task.json', task)
                    inventory = self.pipeline._inventory(images, {e['asin'] for e in plan['entries']})
                    durable_json(job / 'images-generated.json', inventory)
                    task.update(images_dir=str(final / 'ASIN图片'), generated_inventory=inventory,
                                allowed_asins=sorted({e['asin'] for e in plan['entries']}), status='images-ready')
                else:
                    packages = image_zip.write_archives(plan['entries'], payload, lambda e: Path(e['source']))
                    for i, package in enumerate(packages, 1):
                        name = plan['product'] + f'_ASIN_{i:02d}.zip'
                        (payload / package['name']).rename(payload / name)
                        package['name'] = name
                    task.update(packages=packages, zip_files=[str(final / p['name']) for p in packages],
                                zip_output=str(final), status='packaged')
                self.validate(plan, retry=retry)
                self._publish(payload, final, owner=owner)
                published = True
                self._remove_empty_stage(stage, owner)
                self._finish(plan, task)
        except Exception as exc:
            error = str(exc)
            if not published and stage_created and stage.exists():
                try:
                    self._discard_stage(plan, stage, owner)
                except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile) as cleanup:
                    error += '；临时目录已保留：' + str(cleanup)
            task.update(status='package-failed', error=error, stage='exporting')
            durable_json(journal, task)
        finally:
            with self.pipeline.guard:
                self.sessions.busy.discard(plan['session_id'])
                self.pipeline.running_roots.discard(path_key(plan['root']))

    @staticmethod
    def _create_stage(stage, owner):
        # The canonical stage is visible only once its owner marker is complete.
        with TemporaryDirectory(prefix=stage.name + '-init-', dir=stage.parent) as base:
            prepared = Path(base) / stage.name
            prepared.mkdir()
            durable_json(prepared / STAGE_OWNER, owner)
            require(not stage.exists(), '临时目录被其他文件占用')
            prepared.rename(stage)

    @staticmethod
    def _direct_children(folder):
        require(folder.is_dir() and folder.resolve() == folder, '目录不是本批的实际目录：' + str(folder))
        children = list(folder.iterdir())
        require(all(path.resolve() == path for path in children), '目录包含外部链接：' + str(folder))
        return children

    @staticmethod
    def _require_owner(stage, owner):
        marker = stage / STAGE_OWNER
        require(marker.is_file() and load_json(marker) == owner, '临时目录被其他文件占用，不能清理：' + str(stage))

    def _publish(self, payload, final, *, owner=None):
        directory_id = identity(payload)
        for attempt in range(8):
            require(payload.is_dir() and payload.resolve() == payload and identity(payload) == directory_id,
                    '临时输出目录已变化，已保留：' + str(payload))
            if owner is not None:
                self._require_owner(payload.parent, owner)
            require(not final.exists() and not final.is_symlink() and final.resolve() == final,
                    '已有输出与本批不一致，不能覆盖')
            try:
                payload.rename(final)
                return
            except PermissionError as exc:
                if os.name != 'nt' or getattr(exc, 'winerror', None) not in {5, 32} or attempt == 7:
                    raise
                # Windows can briefly deny directory rename while handles are being released.
                time.sleep(.025 * (attempt + 1))

    def _discard_stage(self, plan, stage, owner):
        children = self._direct_children(stage)
        self._require_owner(stage, owner)
        payload = stage / STAGE_PAYLOAD
        if payload.exists():
            require({p.name for p in children} == {STAGE_OWNER, STAGE_PAYLOAD}, '临时目录包含其他文件：' + str(stage))
            children = self._direct_children(payload)
        else:
            children = [p for p in children if p.name != STAGE_OWNER]
        if plan['output_mode'] == 'images':
            require(all(p.name == 'ASIN图片' for p in children), '临时目录包含其他文件：' + str(stage))
            expected = {e['target']: e for e in plan['entries']}
            for folder in children:
                for photo in self._direct_children(folder):
                    name = photo.name.removesuffix('.partial')
                    require(photo.is_file() and name in expected,
                            '临时目录包含其他文件：' + str(photo))
                    entry = expected[name]
                    if name == photo.name:
                        require(photo.stat().st_size == entry['size'] and sha256(photo) == entry['sha256'],
                                '临时图片已变化：' + str(photo))
                    else:
                        require(photo.stat().st_size <= entry['size'], '临时图片超出预期大小：' + str(photo))
        else:
            batches = image_zip.split_entries(plan['entries'])
            scratch = {f'images-{i:03d}.zip': batch for i, batch in enumerate(batches, 1)}
            expected = scratch | dict(zip(self._package_names(plan, batches), batches))
            for path in children:
                require(path.is_file(), '临时目录包含其他文件：' + str(path))
                if path.name in expected:
                    self._verify_zip(path, expected[path.name])
                else:
                    name = path.name.removesuffix('.partial')
                    require(name != path.name and name in scratch, '临时目录包含其他文件：' + str(path))
        # Once verified, move the entire tree out of the retry path before deleting it.
        # An interrupted deletion can then leave debris without blocking a retry.
        retired = stage.with_name(f'{stage.name}-cleanup-{uuid.uuid4().hex}')
        require(retired.resolve() == retired and not retired.exists(),
                '清理目录已被占用：' + str(retired))
        stage.rename(retired)
        remove_owned_tree(retired, stage.parent, retired.name)

    def _remove_empty_stage(self, stage, owner):
        try:
            if not stage.is_dir() or stage.resolve() != stage:
                return
            marker = stage / STAGE_OWNER
            if marker.resolve() == marker and marker.is_file() and list(stage.iterdir()) == [marker]:
                if load_json(marker) == owner:
                    marker.unlink()
                    stage.rmdir()
        except (OSError, ValueError):
            # Publication is already complete; a leftover marker cannot change the result.
            pass

    def _recover_stage(self, plan, task, stage, final, owner):
        if not stage.exists():
            return False
        children = self._direct_children(stage)
        if STAGE_OWNER in {path.name for path in children}:
            self._discard_stage(plan, stage, owner)
            return False
        # Older versions removed ownership immediately before publication. The
        # exact finished payload can be adopted, but an unknown stage stays intact.
        try:
            self._adopt_completed(plan, task, folder=stage)
        except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile) as exc:
            raise image_zip.InputError('无法确认临时目录属于本批，已保留：' + str(stage)) from exc
        self._publish(stage, final)
        return True

    @staticmethod
    def _package_names(plan, batches):
        return [f"{plan['product']}_ASIN_{i:02d}.zip" for i in range(1, len(batches) + 1)]

    @staticmethod
    def _verify_zip(path, batch):
        require(path.is_file() and path.stat().st_size < image_zip.MAX_BYTES, '已有 ZIP 不存在或超出大小限制')
        with zipfile.ZipFile(path) as archive:
            require(archive.namelist() == [e['target'] for e in batch], '已有 ZIP 位置与本批不同')
            for entry in batch:
                require(archive.getinfo(entry['target']).file_size == entry['size'], '已有 ZIP 图片大小已变化')
                with archive.open(entry['target']) as stream:
                    require(hashlib.file_digest(stream, 'sha256').hexdigest() == entry['sha256'], '已有 ZIP 图片已变化')

    def _finish(self, plan, task):
        task['stage'] = 'done'
        journal = self.pipeline.task_path(plan['job_id']) / 'task.json'
        durable_json(journal, task)
        try:
            state = self.sessions.load(plan['session_id'])
            state['last_output_job'] = plan['job_id']
            self.sessions.persist(state)
        except (OSError, ValueError) as exc:
            with task_journal.transaction(journal):
                latest = load_json(journal)
                if latest == task:
                    latest['warning'] = '输出已完成，最近成果入口保存失败：' + str(exc)
                    durable_json(journal, latest)

    def _adopt_completed(self, plan, task, *, folder=None):
        """Recover publication-before-journal crashes by verifying, never overwriting."""
        final = Path(plan['delivery_root'])
        candidate = folder if folder is not None else final
        names_on_disk = {p.name for p in self._direct_children(candidate)}
        if plan['output_mode'] == 'images':
            require(names_on_disk == {'ASIN图片'}, '已有输出与本批不一致，不能覆盖')
            images = candidate / 'ASIN图片'
            require({p.name for p in self._direct_children(images)} == {e['target'] for e in plan['entries']},
                    '已有 ASIN 图片清单与本批不同')
            inventory = self.pipeline._inventory(images, {e['asin'] for e in plan['entries']})
            require({n:(v['size'],v['sha256']) for n,v in inventory.items()} ==
                    {e['target']:(e['size'],e['sha256']) for e in plan['entries']}, '已有 ASIN 图片与本批不同')
            task.update(status='images-ready', images_dir=str(final / 'ASIN图片'), generated_inventory=inventory,
                        allowed_asins=sorted({e['asin'] for e in plan['entries']}))
        else:
            batches = image_zip.split_entries(plan['entries'])
            names = self._package_names(plan, batches)
            require(names_on_disk == set(names), '已有 ZIP 清单与本批不同')
            packages = []
            for name,batch in zip(names,batches):
                path = candidate / name
                self._verify_zip(path, batch)
                packages.append({'name':name,'images':len(batch),'bytes':path.stat().st_size,'sha256':sha256(path)})
            task.update(status='packaged', zip_output=str(final), zip_files=[str(final/n) for n in names], packages=packages)
