"""Read-only ASIN output from explicit color/slot selections, including registered backups."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
import zipfile
from contextlib import ExitStack, contextmanager, nullcontext
from path_identity import local_input_path
from pathlib import Path
from tempfile import TemporaryDirectory

import archive_stage
import image_zip
import task_journal
import scope_v32 as scopes
from image_zip import load_json, require, sha256
from image_validation import require_image
from output_mapping import (confirmed_output_id, hold_output_directory, output_directory_id, preview_output_id,
                            selected_asins)
from picture_move import remove_empty_directory_verified, remove_file_verified
from rename_files import durable_json, valid_name
from session_v3 import check_file, existing_directory, identity, now, path_key, position, require_output_outside_sources, slot
from catalog_data import CATALOG_REQUIRED, color_spelling


STAGE_OWNER = '.owner-v33.json'
STAGE_PAYLOAD = 'delivery'
APPEND_ONLY_ZIP = 'append-only'
PARTIAL_RECEIPT = 'slot-partial-v33.json'
PARTIAL_RECEIPT_FORMAT = 1
COMPLETION_RECEIPT = 'slot-publication-v33.json'
COMPLETION_RECEIPT_FORMAT = 1
SLOT_WORKER = 'slot'


def without_unpublished_delivery(task):
    result = dict(task, zip_files=[])
    for key in ('images_dir', 'generated_inventory', 'allowed_asins', 'zip_output', 'packages'):
        result.pop(key, None)
    return result


class SlotExport:
    def __init__(self, pipeline):
        self.pipeline, self.sessions = pipeline, pipeline.sessions
        self.worker_startup = task_journal.WorkerStartup()

    def selection(self, state, colors=None, slots=None):
        exact = {}
        for row in state['files']:
            if row['color']:
                exact.setdefault(color_spelling(row['color']), set()).add(row['color'])
        requested = list(dict.fromkeys(row['color'] for row in state['files'] if row['color'])) if colors is None else colors
        require(isinstance(requested, list) and requested, '请选择至少一个有图片的颜色')
        chosen = []
        for color in requested:
            require(isinstance(color, str), '找不到唯一的有图颜色：' + str(color))
            candidates = exact.get(color_spelling(color), ())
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
                mapping_override=None, mapping_path=None, expected_mapping_sha256=None, mapping_sheet=None,
                expected_output_id=None, approved_plan=None, sku_review=None):
        require(action in {'images', 'package'}, '按位置生成只支持 ASIN 图片或 ZIP')
        with self.sessions.lock:
            require(session_id not in self.sessions.busy, '任务正在执行')
            state = self.sessions.load(session_id)
            require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
            chosen, values, rows, missing = self.selection(state, colors, slots)
            allowed = self.sessions.allowed(state)
            for row in rows:
                path = check_file(row, allowed)
                require(row['supported'] and path.suffix.lower() in image_zip.SUPPORTED,
                        '所选图片格式不能输出：' + path.name)
                require_image(path)
            require(state['product'], '请先明确款号或 seller SKU')
            self.sessions.check_product(state, selected_ids={row['id'] for row in rows})
            participating = list(dict.fromkeys(r['color'] for r in rows))
            scope = {'mode': 'colors', 'colors': participating}
            if mapping_override is None:
                require(state['catalog_version'], CATALOG_REQUIRED)
                mapping = scopes.mapping_for(self.sessions.catalog(state['catalog_version']), state['product'], scope, participating)
                catalog_file = self.sessions.workspace / 'catalogs' / state['catalog_version'] / 'catalog.json'
            else:
                require(mapping_path, '临时映射需要记录来源文件')
                mapping, catalog_file = mapping_override, local_input_path(mapping_path)
            asin_by_color, new_asins = selected_asins(self.sessions, state, mapping, rows, scope,
                                                      temporary=mapping_override is not None)
            entries, targets = [], set()
            for row in rows:
                for asin in asin_by_color[row['color']]:
                    value = slot(row['position'])
                    require((asin, value) not in targets, '重复目标槽位：' + asin + '.' + value)
                    targets.add((asin, value))
                    entries.append({'id': row['id'], 'source': row['source_path'], 'target': asin + '.' + value + Path(row['source_path']).suffix.lower(),
                                    'color': row['color'], 'asin': asin, 'slot': value, 'size': row['size'], 'sha256': row['sha256'],
                                    'file_id': row['file_id']})
            if action == 'package':
                archive_stage.split_entries(entries)
            output = existing_directory(output_root or self.sessions.settings()['output_root'], '请先选择已有输出目录')
            output_id = preview_output_id(output, expected_output_id)
            require_output_outside_sources(output, state['root'], allowed)
            valid_name(state['product'])
            job_id = 'v3-' + uuid.uuid4().hex[:24]
            delivery = output / (state['product'] + '_' + job_id)
            require(not archive_stage.output_entry(delivery).exists(), '输出批次已存在')
            mapping_sha256 = image_zip.local_input_digest(catalog_file)
            if expected_mapping_sha256:
                require(mapping_sha256 == expected_mapping_sha256, '读取期间临时映射已变化，请重新预览')
            plan = {'kind': 'slot-export', 'operation': 'export-only', 'tool_version': self.pipeline.version, 'preview_id': uuid.uuid4().hex,
                    'job_id': job_id, 'session_id': session_id, 'root': state['root'], 'revision': state['revision'],
                    'product': state['product'], 'catalog_version': state['catalog_version'], 'colors': chosen, 'slots': values,
                    'output_mode': 'images' if action == 'images' else 'zip', 'action': action, 'missing': missing,
                    'source_files': copy.deepcopy(rows), 'entries': entries, 'allowed_roots': [str(p) for p in allowed],
                    'mapping': mapping, 'catalog_file': str(catalog_file), 'mapping_sha256': mapping_sha256,
                    'output_root': str(output), 'output_root_id': output_id, 'delivery_root': str(delivery), 'created_at': now(),
                    'output_count': len(entries), 'asin_count': len({e['asin'] for e in entries}),
                    'partial_receipt_format': PARTIAL_RECEIPT_FORMAT,
                    'completion_receipt_format': COMPLETION_RECEIPT_FORMAT,
                    'signature': self.signature(state, chosen, values)}
            if new_asins:
                plan['new_asins'] = new_asins
            if sku_review:
                from sku_review import task_review
                task_review(plan, sku_review, asin_by_color)
            if mapping_sheet is not None:
                plan['mapping_sheet'] = mapping_sheet
            if hasattr(self.pipeline, 'output_preview_revision'):
                plan['output_preview_revision'] = self.pipeline.output_preview_revision
            if action == 'package':
                plan['zip_writer'] = APPEND_ONLY_ZIP
            else:
                fields = ('product_proof', 'exact_product_catalog_version', 'drop_product_conflicts')
                plan['review_product_evidence'] = {key: copy.deepcopy(state[key]) for key in fields if key in state}
            if approved_plan is not None:
                require(plan['signature'] == approved_plan['signature'],
                        '确认清单与当前所选图片不一致，请重新预览')
                expected = {(row['id'], row['target']) for row in approved_plan['entries']}
                actual = {(row['id'], row['target']) for row in plan['entries']}
                require(actual == expected, '确认单的 ASIN 名称与当前校验结果不同，请重新预览并确认')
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
        require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
        if not retry:
            self.sessions.check_product(state, selected_ids={row['id'] for row in plan['source_files']})
        self.validate_selection(state, plan, retry=retry)
        allowed = self.sessions.allowed(state)
        require_output_outside_sources(plan['output_root'], state['root'], allowed)
        for row in plan['source_files']:
            require_image(check_file(row, allowed))
        require(image_zip.local_input_digest(plan['catalog_file']) == plan['mapping_sha256'], '固定映射发生变化，请提供原版本或重新预览')
        if retry:
            self.pipeline.validate_previous_mapping(plan, state)
        else:
            self.pipeline.require_current_output_preview(plan)
        output_directory_id(plan, allow_legacy=retry)
        return state

    def manifest(self, plan, confirmed=True):
        return {'format': 'glassbox-image-order', 'format_version': 5, 'tool_version': self.pipeline.version,
                'kind': 'confirmed' if confirmed else 'draft', 'operation': 'export-only', 'task_id': plan['session_id'],
                'source_root': plan['root'], 'product': plan['product'], 'catalog_version': plan['catalog_version'],
                'source_preview_id': plan['preview_id'],
                'colors': plan['colors'], 'slots': plan['slots'], 'action': plan['action'], 'output_root': plan['output_root'],
                'files': plan['source_files'], 'selection_signature': plan['signature'], 'missing': plan['missing'], 'exported_at': now()}

    def from_manifest(self, data, *, output_root=None):
        image_zip.require_order_operation(data)
        require(data.get('format') == 'glassbox-image-order' and data.get('format_version') == 5
                and data.get('kind') == 'confirmed' and data.get('operation') == 'export-only', '需要第5版已确认的只读输出清单')
        original = self.pipeline.preview(data['source_preview_id'])
        require(original.get('operation') == 'export-only' and original['session_id'] == data['task_id']
                and original['signature'] == data['selection_signature'] and original['colors'] == data['colors']
                and original['slots'] == data['slots'] and original['action'] == data['action']
                and original['output_root'] == data['output_root'] and original['root'] == data.get('source_root')
                and original['product'] == data.get('product') and original['catalog_version'] == data.get('catalog_version')
                and original['source_files'] == data.get('files') and original['missing'] == data.get('missing'),
                '确认单与本机预览记录不一致，请重新预览')
        require(image_zip.local_input_digest(original['catalog_file']) == original['mapping_sha256'], '确认单使用的映射已变化')
        older_preview = (original.get('tool_version') != self.pipeline.version
                         or original.get('output_preview_revision') != getattr(self.pipeline, 'output_preview_revision', None))
        if older_preview:
            pinned = self.sessions.workspace / 'catalogs' / str(original['catalog_version']) / 'catalog.json'
            require(local_input_path(original['catalog_file']) == local_input_path(pinned),
                    '旧版确认单使用临时映射，请用当前版本重新预览并核对 ASIN')
        return self.prepare(data['task_id'], data['action'], colors=data['colors'], slots=data['slots'],
                            output_root=output_root or original['output_root'],
                            mapping_override=None if older_preview else original['mapping'],
                            mapping_path=original['catalog_file'], expected_mapping_sha256=original['mapping_sha256'],
                            mapping_sheet=original.get('mapping_sheet'), sku_review=original.get('sku_review'),
                            expected_output_id=confirmed_output_id(original, output_root), approved_plan=original)

    def start(self, preview_id, *, background=True):
        with self.pipeline.guard, self.sessions.lock:
            return self._start(self.pipeline.preview(preview_id), background=background)

    def retry(self, job_id, *, background=True):
        with self.pipeline.guard, self.sessions.lock:
            task = self.pipeline.task(job_id)
            if task.get('recovered_slot_publication') and task['status'] in {'images-ready', 'packaged'}:
                return task
            require(task['status'] == 'package-failed', '本批不需要重试')
            job = self.pipeline.task_path(job_id)
            observed = load_json(job / 'task.json')
            require(without_unpublished_delivery(observed) == task, '本批状态已变化，请刷新后重试')
            plan = load_json(job / 'plan-v33.json')
            require(plan['operation'] == 'export-only' and plan['job_id'] == job_id
                    and plan['session_id'] == task['session_id'], '本批按位置输出记录不匹配')
            return self._start(plan, background=background, observed=observed)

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
        try:
            self.validate(plan, retry=retry)
        except (OSError, ValueError) as exc:
            stage = Path(plan['output_root']) / ('.building-' + plan['job_id'])
            if retry and (archive_stage.output_entry(stage).exists() or stage.is_symlink()):
                raise image_zip.InputError(f'{exc}。本批临时文件已保留在 {stage}；请复原所选原图或映射后重试。') from exc
            raise
        task = {'task_id': plan['job_id'], 'version': self.pipeline.version, 'operation': 'export-only', 'status': 'queued',
                'stage': 'exporting', 'session_id': plan['session_id'], 'root': plan['root'], 'product': plan['product'],
                'catalog_version': plan['catalog_version'], 'colors': plan['colors'], 'slots': plan['slots'], 'missing': plan['missing'],
                'scope': {'mode': 'colors', 'colors': plan['colors']}, 'output_mode': plan['output_mode'], 'action': plan['action'],
                'output': str(job), 'output_root': plan['output_root'], 'delivery_root': plan['delivery_root'], 'created_at': plan['created_at'],
                'image_count': plan['output_count'], 'zip_files': [], 'worker_pid': os.getpid(),
                'slot_worker_claim': True, 'started_at': now()}
        task.update(asin_count=plan['asin_count'], pending_count=plan.get('pending_count', 0))
        if 'output_root_id' in plan:
            task['output_root_id'] = plan['output_root_id']
        job.mkdir(exist_ok=True)
        with ExitStack() as lease:
            lease.enter_context(hold_output_directory(plan, allow_legacy=retry))
            if not lease.enter_context(task_journal.worker_claim(journal, SLOT_WORKER)):
                require(not retry and journal.is_file(), '本批正在输出，请稍后查看')
                return self.pipeline.task(plan['job_id'])
            if retry:
                task_journal.claim_transition(journal, observed, task, durable_json)
            else:
                with task_journal.transaction(journal):
                    if journal.is_file():
                        return task_journal.read_task(journal)
                    durable_json(job / 'plan-v33.json', plan)
                    durable_json(job / 'input-order-v5.json', self.manifest(plan))
                    durable_json(journal, task)
            self.sessions.busy.add(plan['session_id'])
            self.pipeline.running_roots.add(path_key(plan['root']))
            if background:
                worker_lease = lease.pop_all()
                try:
                    threading.Thread(target=self._execute_with_lease, args=(plan, task, worker_lease),
                                     kwargs={'retry': retry}, daemon=True).start()
                except RuntimeError as exc:
                    failed = dict(task, status='package-failed', error=f'启动输出线程失败，可以按原范围重试：{exc}')
                    with worker_lease:
                        try:
                            self.worker_startup.record_failure(journal, task, failed, durable_json)
                        finally:
                            self.pipeline._release(plan)
                    return self.pipeline.task(plan['job_id'])
                return task
            self._execute(plan, task, retry=retry)
        return self.pipeline.task(plan['job_id'])

    def _execute_with_lease(self, plan, task, lease, *, retry):
        with lease:
            self._execute(plan, task, retry=retry)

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
                state = self.validate(plan, retry=retry)
                require(final.parent == parent and local_input_path(final) == final, '输出目录超出本批范围')
                if final.exists():
                    self._adopt_completed(plan, task)
                    self._verify_completion_receipt(plan, task, final)
                    published = True
                    self._remove_empty_stage(stage, owner)
                    self._finish(plan, task)
                    return
                selected_ids = {row['id'] for row in plan['source_files']}

                def recheck_source():
                    if retry:
                        self.sessions.check_retry_product(state, plan.get('created_at'), selected_ids=selected_ids)
                    else:
                        self.sessions.check_product(state, selected_ids=selected_ids)

                @contextmanager
                def publication(folder):
                    # Recheck the completed files against both the frozen selection and its delivery receipt.
                    image_directory = 'ASIN图片' if plan['output_mode'] == 'images' else None
                    approved = archive_stage.delivery_fingerprint(folder, image_directory)
                    verified = dict(task)
                    self._adopt_completed(plan, verified, folder=folder)
                    self._verify_completion_receipt(plan, verified, folder)
                    with self.sessions.verify_product_for_publication(recheck_source):
                        require(archive_stage.delivery_fingerprint(folder, image_directory) == approved,
                                '发布期间暂存成品已变化，已保留')
                        yield

                if self._recover_stage(plan, task, stage, final, owner, publication=lambda: publication(stage)):
                    published = True
                    self._finish(plan, task)
                    return
                self._create_stage(stage, owner)
                stage_created = True
                archive_stage.output_entry(payload).mkdir()
                expected = self._stage_outputs(plan)

                def record_temporary(path, file_id):
                    self._record_partial(plan, stage, owner, expected, path, file_id)

                if plan['output_mode'] == 'images':
                    images = payload / 'ASIN图片'
                    archive_stage.output_entry(images).mkdir()
                    for index, entry in enumerate(plan['entries'], 1):
                        archive_stage.write_image(images / entry['target'], entry, self._entry_source,
                                                  preparation_root=parent, record_temporary=record_temporary)
                        task['progress'] = index
                        durable_json(job / 'task.json', task)
                    inventory = self.pipeline._inventory(images, {e['asin'] for e in plan['entries']})
                    durable_json(job / 'images-generated.json', inventory)
                    task.update(images_dir=str(final / 'ASIN图片'), generated_inventory=inventory,
                                allowed_asins=sorted({e['asin'] for e in plan['entries']}), status='images-ready')
                else:
                    packages = self._write_archives(plan, payload, expected, record_temporary=record_temporary)
                    task.update(packages=packages, zip_files=[str(final / p['name']) for p in packages],
                                zip_output=str(final), status='packaged')
                state = self.validate(plan, retry=retry)
                self._record_completion(plan, task, payload)
                self._publish(payload, final, owner=owner, publication=lambda: publication(payload))
                published = True
                self._remove_empty_stage(stage, owner)
                self._finish(plan, task)
        except Exception as exc:
            error = str(exc)
            if not published and stage_created:
                try:
                    if archive_stage.output_entry(stage).exists():
                        self._discard_stage(plan, stage, owner)
                except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile) as cleanup:
                    error += '；临时目录已保留：' + str(cleanup)
            if not published:
                task = without_unpublished_delivery(task)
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
            require(not archive_stage.output_entry(stage).exists(), '临时目录被其他文件占用')
            prepared.rename(stage)

    @staticmethod
    def _require_owner(stage, owner):
        marker = stage / STAGE_OWNER
        require(local_input_path(stage) == stage and stage.is_dir() and local_input_path(marker) == marker
                and marker.is_file() and load_json(marker) == owner, '临时目录被其他文件占用，不能清理：' + str(stage))

    def _publish(self, payload, final, *, owner=None, publication=nullcontext):
        directory_id = identity(archive_stage.output_entry(payload))
        for attempt in range(8):
            require(local_input_path(payload) == payload and payload.is_dir() and identity(payload) == directory_id,
                    '临时输出目录已变化，已保留：' + str(payload))
            if owner is not None:
                self._require_owner(payload.parent, owner)
            require(local_input_path(final) == final and not final.exists() and not final.is_symlink(),
                    '已有输出与本批不一致，不能覆盖')
            try:
                with publication():
                    payload.rename(final)
                return
            except PermissionError as exc:
                if os.name != 'nt' or getattr(exc, 'winerror', None) not in {5, 32} or attempt == 7:
                    raise
                # Windows can briefly deny directory rename while handles are being released.
                time.sleep(.025 * (attempt + 1))

    def _discard_stage(self, plan, stage, owner):
        self._require_owner(stage, owner)
        stage_id = identity(stage)
        marker, payload = stage / STAGE_OWNER, stage / STAGE_PAYLOAD
        children = [path for path in stage.iterdir() if path != marker]
        kept = [str(path) for path in children if path != payload]
        directories = []
        children = self._cleanup_children(payload, directories, kept) if payload in children else []
        if plan['output_mode'] == 'images':
            image_dirs = [path for path in children if path.name == 'ASIN图片']
            kept.extend(str(path) for path in children if path not in image_dirs)
            children = self._cleanup_children(image_dirs[0], directories, kept) if image_dirs else []

        expected = self._stage_outputs(plan)
        def verify_member(path):
            self._verify_staged_file(path, expected, plan, stage, owner)
            self._require_owner(stage, owner)
            require(identity(stage) == stage_id and local_input_path(path) == path and
                    all(identity(folder) == directory_id for folder, directory_id in directories),
                    '核验期间临时目录已变化：' + str(path))

        for path in children:
            try:
                require(local_input_path(path) == path and path.is_file(), '不是实际输出文件')
                receipt = archive_stage.verified_file_receipt(path, verify_member)
                remove_file_verified(path, receipt)
            except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile) as exc:
                kept.append(f'{path}（{exc}）')

        require(not kept, '以下临时项无法安全清理，已保留。请核对后移出保留项，再按原范围重试：'
                + '；'.join(kept))
        self._require_owner(stage, owner)
        require(identity(stage) == stage_id, '临时目录已变化，已保留：' + str(stage))
        for directory, directory_id in reversed(directories):
            remove_empty_directory_verified(directory, directory_id)
        self._retire_empty_stage(stage, owner, stage_id)

    def _retire_empty_stage(self, stage, owner, stage_id):
        self._require_owner(stage, owner)
        marker = stage / STAGE_OWNER
        require(identity(stage) == stage_id and list(stage.iterdir()) == [marker],
                '临时目录已变化，已保留：' + str(stage))
        marker_receipt = archive_stage.verified_file_receipt(marker, lambda _: self._require_owner(stage, owner))
        retired = stage.with_name(f'{stage.name}-cleanup-{uuid.uuid4().hex}')
        require(local_input_path(retired) == retired and not retired.is_symlink() and not retired.exists(),
                '临时清理目录已被占用，已保留：' + str(retired))
        # Release the canonical retry path while ownership is still intact.
        stage.rename(retired)
        try:
            self._require_owner(retired, owner)
            marker = retired / STAGE_OWNER
            require(identity(retired) == stage_id and list(retired.iterdir()) == [marker],
                    '临时清理目录已变化，已保留：' + str(retired))
            remove_file_verified(marker, marker_receipt)
            require(local_input_path(retired) == retired and retired.is_dir() and identity(retired) == stage_id
                    and not any(retired.iterdir()), '临时清理目录已变化，已保留：' + str(retired))
            remove_empty_directory_verified(retired, stage_id)
        except (OSError, ValueError):
            # An interrupted or temporarily locked empty cleanup cannot block retry.
            pass

    @staticmethod
    def _cleanup_children(folder, directories, kept):
        if local_input_path(folder) != folder or not folder.is_dir():
            kept.append(str(folder))
            return []
        directories.append((folder, identity(folder)))
        return list(folder.iterdir())

    def _stage_outputs(self, plan):
        if plan['output_mode'] == 'images':
            return {entry['target']: entry for entry in plan['entries']}
        batches = self._zip_batches(plan)
        expected = dict(zip(self._package_names(plan, batches), batches))
        if plan.get('zip_writer') != APPEND_ONLY_ZIP:
            expected.update({f'images-{i:03d}.zip': batch for i, batch in enumerate(batches, 1)})
        return expected

    def _record_partial(self, plan, stage, owner, expected, path, file_id):
        self._require_owner(stage, owner)
        folder = stage / STAGE_PAYLOAD
        if plan['output_mode'] == 'images':
            folder /= 'ASIN图片'
        require(path.parent == folder and local_input_path(folder) == folder and path.name.endswith('.partial')
                and path.name.removesuffix('.partial') in expected, '临时文件超出本批确认清单')
        receipt = self.pipeline.task_path(plan['job_id']) / PARTIAL_RECEIPT
        require(local_input_path(receipt) == receipt and not receipt.with_suffix('.writing').is_symlink(),
                '临时文件身份记录位置已变化：' + str(receipt))
        durable_json(receipt, {
            'owner': owner, 'stage': str(stage), 'stage_id': archive_stage.partial_file_identity(stage.lstat()),
            'relative_path': path.relative_to(stage).as_posix(), 'file_id': file_id,
        })

    def _owns_partial(self, plan, stage, owner, path):
        # Each slot batch writes a single partial at a time. The previous
        # receipt can remain after its file is verified and renamed.
        receipt = self.pipeline.task_path(plan['job_id']) / PARTIAL_RECEIPT
        if not archive_stage.output_entry(receipt).exists() and not receipt.is_symlink():
            return False
        require(receipt.is_file(), '无法核验临时文件身份记录：' + str(receipt))
        saved = load_json(receipt)
        require(isinstance(saved, dict) and saved.get('owner') == owner and saved.get('stage') == str(stage)
                and isinstance(saved.get('stage_id'), list) and isinstance(saved.get('relative_path'), str)
                and isinstance(saved.get('file_id'), list), '临时文件身份记录与本批不符：' + str(receipt))
        if (saved['stage_id'] != archive_stage.partial_file_identity(stage.lstat())
                or saved['relative_path'] != path.relative_to(stage).as_posix()):
            return False
        archive_stage.require_partial_identity(path, saved['file_id'])
        return True

    def _verify_staged_file(self, path, expected, plan, stage, owner):
        name = path.name.removesuffix('.partial')
        require(name in expected, '临时目录包含不属于本批的文件')
        approved = expected[name]
        partial = name != path.name
        owned = partial and self._owns_partial(plan, stage, owner, path)
        if partial and 'partial_receipt_format' in plan:
            require(plan['partial_receipt_format'] == PARTIAL_RECEIPT_FORMAT and owned,
                    '临时输出文件缺少本批可核验的身份记录，已保留')
        if plan['output_mode'] == 'images':
            if owned:
                archive_stage.verify_image_partial(path, approved, self._entry_source)
            else:
                archive_stage.verify_image(path, approved)
        elif owned and plan.get('zip_writer') == APPEND_ONLY_ZIP:
            archive_stage.verify_partial(path, approved, self._entry_source)
        elif plan.get('zip_writer') == APPEND_ONLY_ZIP:
            archive_stage.verify_written_zip(path, approved)
        else:
            # Complete content is the only evidence available for a legacy seekable ZIP.
            archive_stage.verify_zip(path, approved)

    def _remove_empty_stage(self, stage, owner):
        try:
            if local_input_path(stage) != stage or not stage.is_dir():
                return
            marker = stage / STAGE_OWNER
            if local_input_path(marker) == marker and marker.is_file() and list(stage.iterdir()) == [marker]:
                if load_json(marker) == owner:
                    self._retire_empty_stage(stage, owner, identity(stage))
        except (OSError, ValueError):
            # Publication is already complete; a leftover marker cannot change the result.
            pass

    def _recover_stage(self, plan, task, stage, final, owner, *, publication=nullcontext):
        if not archive_stage.output_entry(stage).exists() and not stage.is_symlink():
            return False
        require(stage.is_dir(), '无法确认临时目录属于本批，已保留：' + str(stage))
        marker = archive_stage.output_entry(stage / STAGE_OWNER)
        if marker.exists() or marker.is_symlink():
            self._discard_stage(plan, stage, owner)
            return False
        # Older versions removed ownership immediately before publication. The
        # exact finished payload can be adopted, but an unknown stage stays intact.
        require('completion_receipt_format' not in plan, '无法确认临时目录属于本批，已保留：' + str(stage))
        try:
            self._adopt_completed(plan, task, folder=stage)
        except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile) as exc:
            raise image_zip.InputError('无法确认临时目录属于本批，已保留：' + str(stage)) from exc
        self._record_completion(plan, task, stage)
        self._publish(stage, final, publication=publication)
        return True

    @staticmethod
    def _entry_source(entry):
        return Path(entry['source'])

    @staticmethod
    def _zip_batches(plan):
        if plan.get('zip_writer') == APPEND_ONLY_ZIP:
            return archive_stage.split_entries(plan['entries'])
        return image_zip.split_entries(plan['entries'])

    def _write_archives(self, plan, payload, expected, *, record_temporary):
        if plan.get('zip_writer') == APPEND_ONLY_ZIP:
            for name, batch in expected.items():
                archive_stage.write_zip(payload / name, batch, self._entry_source, preparation_root=payload.parent.parent,
                                        record_temporary=record_temporary)
            return archive_stage.archive_report(payload, expected)
        packages = image_zip.write_archives(plan['entries'], payload, self._entry_source)
        for i, package in enumerate(packages, 1):
            name = plan['product'] + f'_ASIN_{i:02d}.zip'
            archive_stage.output_entry(payload / package['name']).rename(archive_stage.output_entry(payload / name))
            package['name'] = name
        return packages

    @staticmethod
    def _package_names(plan, batches):
        return [f"{plan['product']}_ASIN_{i:02d}.zip" for i in range(1, len(batches) + 1)]

    def _finish(self, plan, task):
        task['stage'] = 'done'
        journal = self.pipeline.task_path(plan['job_id']) / 'task.json'
        durable_json(journal, task)
        try:
            state = self.sessions.load(plan['session_id'])
            state['last_output_job'] = plan['job_id']
            self.sessions.persist(state)
        except (OSError, ValueError) as exc:
            warning = dict(task, warning='输出已完成，最近成果入口保存失败：' + str(exc))
            try:
                task_journal.compare_and_write(journal, task, warning, durable_json)
            except (OSError, ValueError):
                pass  # A committed delivery remains successful if saving its warning fails.

    def _link_recovered_review(self, plan, task):
        """Repair the draft after a verified delivery, without making recovery depend on it."""
        review = plan.get('sku_review')
        if not review or not (review.get('resume_task') or task.get('pending_count')):
            return
        sid = plan['session_id']
        try:
            with self.sessions.lock, self.sessions.lock_session(sid, required=False) as owned:
                if not owned:
                    return
                state = self.sessions.load(sid)
                if any(state[k] != plan[k] for k in ('root', 'product', 'catalog_version', 'revision')):
                    return
                current = state.get('last_output_job')
                if current == task['task_id']:
                    return
                if review.get('resume_task'):
                    if current != review['resume_task']:
                        return  # Another batch has already replaced the original delivery.
                elif current:
                    prior = task_journal.read_task(self.pipeline.task_path(current) / 'task.json')
                    if prior['session_id'] != sid or self.pipeline.output_started_at(prior) >= self.pipeline.output_started_at(task):
                        return
                state['last_output_job'] = task['task_id']
                self.sessions.persist(state)
        except (OSError, ValueError, KeyError, TypeError):
            # The verified journal remains authoritative if a draft has moved or is busy.
            return

    @staticmethod
    def _bound_json(path):
        require(local_input_path(path) == path and path.is_file(), '本批记录无法核对：' + str(path))
        return load_json(path)

    def _frozen_publication_plan(self, journal, task):
        plan = self._bound_json(journal.with_name('plan-v33.json'))
        require(plan.get('kind') == 'slot-export' and plan['operation'] == task['operation'] == 'export-only'
                and plan['job_id'] == task['task_id'] == journal.parent.name,
                '冻结的按位置记录与本批不符')
        fields = ('session_id', 'root', 'product', 'catalog_version', 'output_mode', 'action', 'colors', 'slots',
                  'output_root', 'delivery_root')
        require(all(plan[field] == task[field] for field in fields), '冻结的按位置记录与本批不符')
        approval = self._bound_json(journal.with_name('input-order-v5.json'))
        expected = self.manifest(plan)
        require(all(approval.get(field) == value for field, value in expected.items()
                    if field not in {'tool_version', 'exported_at'}), '本批确认清单与冻结记录不一致')
        require(plan['output_mode'] in {'images', 'zip'}
                and plan['action'] == ('images' if plan['output_mode'] == 'images' else 'package'),
                '冻结的输出类型无效')
        source_files = {row['id']: row for row in plan['source_files']}
        entries = plan['entries']
        require(entries and len(entries) == task['image_count'] == plan['output_count']
                and len({row['target'] for row in entries}) == len(entries), '冻结的图片清单无效')
        for entry in entries:
            source = source_files[entry['id']]
            extension = Path(source['source_path']).suffix.lower()
            require(re.fullmatch(r'[A-Z0-9]{10}', entry['asin']) and re.fullmatch(r'MAIN|PT0[1-8]', entry['slot'])
                    and extension in image_zip.SUPPORTED and entry['target'] == f"{entry['asin']}.{entry['slot']}{extension}"
                    and entry['source'] == source['source_path'] and entry['slot'] == slot(source['position'])
                    and entry['color'] == source['color'] and entry['color'] in plan['colors'] and entry['slot'] in plan['slots']
                    and all(entry[field] == source[field] for field in ('size', 'sha256', 'file_id')),
                    '冻结的图片与原确认清单不一致')
        valid_name(plan['product'])
        base = Path(plan['output_root'])
        final = Path(plan['delivery_root'])
        require(final.parent == base and local_input_path(base) == base and local_input_path(final) == final
                and final.name == f"{plan['product']}_{plan['job_id']}", '本批输出目录与冻结记录不一致')
        return plan

    def _completion_data(self, plan, task, folder):
        job = self.pipeline.task_path(plan['job_id'])
        return {'format': COMPLETION_RECEIPT_FORMAT, 'job_id': plan['job_id'], 'delivery_root': plan['delivery_root'],
                'plan_sha256': sha256(job / 'plan-v33.json'), 'directory_id': archive_stage.partial_file_identity(folder.lstat()),
                'outputs': task['generated_inventory'] if plan['output_mode'] == 'images' else task['packages']}

    def _record_completion(self, plan, task, folder):
        receipt = self.pipeline.task_path(plan['job_id']) / COMPLETION_RECEIPT
        require(local_input_path(receipt) == receipt and not receipt.with_suffix('.writing').is_symlink(),
                '本批交付凭据位置已变化：' + str(receipt))
        durable_json(receipt, self._completion_data(plan, task, folder))

    def _verify_completion_receipt(self, plan, task, folder):
        job = self.pipeline.task_path(plan['job_id'])
        receipt = job / COMPLETION_RECEIPT
        if 'completion_receipt_format' in plan or archive_stage.output_entry(receipt).exists() or receipt.is_symlink():
            require(plan.get('completion_receipt_format', COMPLETION_RECEIPT_FORMAT) == COMPLETION_RECEIPT_FORMAT
                    and archive_stage.matches_delivery_receipt(self._bound_json(receipt), self._completion_data(plan, task, folder),
                                                               'outputs' if plan['output_mode'] == 'images' else None),
                    '已发布的成品与原交付凭据不一致，已保留')
        elif plan['output_mode'] == 'images':
            generated = job / 'images-generated.json'
            if archive_stage.output_entry(generated).exists() or generated.is_symlink():
                require(archive_stage.matches_image_inventory(self._bound_json(generated), task['generated_inventory']),
                        '已发布图片与原交付记录不一致，已保留')

    def recover_published(self, journal, task, *, repair_legacy_status=False):
        """Verify a published slot delivery without loading the live draft or sources."""
        folder = archive_stage.output_entry(task['delivery_root'])
        if not folder.exists() and not folder.is_symlink():
            return None
        plan = self._frozen_publication_plan(journal, task)
        result = dict(task, stage='done', recovered_slot_publication=True)
        self._adopt_completed(plan, result)
        self._verify_completion_receipt(plan, result, folder)
        result.pop('error', None)
        if repair_legacy_status:
            result.pop('recovery_status', None)
        changed, current = task_journal.compare_and_write(journal, task, result, durable_json)
        if changed:
            self._link_recovered_review(plan, result)
            owner = {'job_id': plan['job_id'], 'signature': plan['signature']}
            self._remove_empty_stage(folder.parent / ('.building-' + plan['job_id']), owner)
        return current

    def _adopt_completed(self, plan, task, *, folder=None):
        """Recover publication-before-journal crashes by verifying, never overwriting."""
        final = Path(plan['delivery_root'])
        candidate = folder if folder is not None else final
        names_on_disk = {p.name for p in archive_stage.direct_children(candidate)}
        if plan['output_mode'] == 'images':
            require(names_on_disk == {'ASIN图片'}, '已有输出与本批不一致，不能覆盖')
            images = candidate / 'ASIN图片'
            expected = {entry['target']: entry for entry in plan['entries']}
            files = archive_stage.direct_children(images)
            require({path.name for path in files} == expected.keys(), '已有 ASIN 图片清单与本批不同')
            allowed = sorted({entry['asin'] for entry in expected.values()})
            inventory = self.pipeline._inventory(images, set(allowed))
            require(inventory.keys() == expected.keys() and all(
                (row['size'], row['sha256']) == (expected[name]['size'], expected[name]['sha256'])
                for name, row in inventory.items()), '已有 ASIN 图片与本批不同，已保留')
            task.update(status='images-ready', images_dir=str(final / 'ASIN图片'), generated_inventory=inventory,
                        allowed_asins=allowed)
        else:
            batches = self._zip_batches(plan)
            names = self._package_names(plan, batches)
            require(names_on_disk == set(names), '已有 ZIP 清单与本批不同')
            packages = [archive_stage.verify_zip(candidate / name, batch, report=True, stored=False)
                        for name, batch in zip(names, batches)]
            task.update(status='packaged', zip_output=str(final), zip_files=[str(final/n) for n in names], packages=packages)
