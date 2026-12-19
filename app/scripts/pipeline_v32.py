"""3.2 outputs: shared ASIN plan, inspectable copies, confirmed folder packaging."""
from __future__ import annotations

import copy
import hashlib
import os
import re
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

import archive_stage
import image_zip
import task_journal
from image_validation import require_image
from image_zip import load_json, require, sha256
from picture_move import hold_directory, remove_file_verified
from path_identity import local_input_path
from output_mapping import (OUTPUT_PREVIEW_REVISION, current_output_preview, output_directory_id, require_current_output_preview,
                            validate_previous_mapping, validate_reviewed_mapping)
from pipeline_v3 import Pipeline as LegacyPipeline, legacy_worker_active, read_organize_plan, read_organize_record, transition, undo_work_running
from pipeline_v31 import (Pipeline as OldPipeline, apply_naming_undo, committed_output_signature, discover_naming_undo,
                          naming_undo_entries)
from plan_v32 import batch_members, prepare as prepare_scoped, package_order
import scope_v32 as scopes
from rename_files import durable_json, valid_name
from session_v3 import hold_draft_root, identity, path_key, now, require_output_outside_sources
from scope_v32 import signature as content_signature


IMAGE_FOLDER = archive_stage.ImageStage.payload_directory
LEGACY_IMAGE_RECOVERY_FOLDER = 'ASIN图片-恢复'
REVIEWED_IMAGE_NAME = re.compile(r"([A-Z0-9]{10})\.(MAIN|PT0[1-8])(?:\.(.*))?", re.I | re.ASCII)


def copy_temporary_name(destination_name):
    name = destination_name + '.partial'
    length = len(name.encode('utf-16-le', errors='surrogatepass')) // 2 if os.name == 'nt' else len(os.fsencode(name))
    if length <= 255:
        return name
    return '.copy-' + hashlib.sha256(os.fsencode(destination_name)).hexdigest() + '.partial'


def copy_verified(source, destination, expected, *, record_temporary=None):
    destination = archive_stage.output_entry(destination)
    require(not destination.exists() and not destination.is_symlink(), "输出名称已存在：" + destination.name)
    temporary = archive_stage.output_entry(destination.with_name(copy_temporary_name(destination.name)))
    require(not temporary.exists() and not temporary.is_symlink(), "输出临时名称已存在")
    owned = None
    try:
        digest, size = hashlib.sha256(), 0
        source = local_input_path(source)
        with source.open("rb") as src:
            if "file_id" in expected:
                source_stat = os.fstat(src.fileno())
                require((source_stat.st_dev, source_stat.st_ino) == tuple(expected["file_id"]),
                        f"图片缺失或已改动：{source.name}，请重新预览")
            with archive_stage.create_partial(
                temporary, preparation_root=temporary.parent.parent, record_temporary=record_temporary,
                init_prefix='.drop-partial-init-',
            ) as (out, registered):
                owned = registered or archive_stage.partial_file_identity(os.fstat(out.fileno()))
                while chunk := src.read(1024 * 1024):
                    written = out.write(chunk)
                    digest.update(chunk[:written])
                    size += written
                    require(written == len(chunk), "图片副本写入不完整")
                out.flush()
                os.fsync(out.fileno())
        require(digest.hexdigest() == expected["sha256"] and size == expected["size"], "复制期间图片发生变化")
        require(sha256(temporary) == expected["sha256"], "成品内容校验失败")
        stat = temporary.lstat()
        require(archive_stage.partial_file_identity(stat) == owned and not temporary.is_symlink(),
                "输出临时文件已被替换")
        require(not archive_stage.output_entry(destination).exists() and not destination.is_symlink(), "输出名称已存在：" + destination.name)
        temporary.rename(destination)
        return owned[:2]
    except BaseException:
        # Registered drops have their own durable rollback. For an ordinary
        # copy, remove only the file and bytes this writer actually produced.
        if owned is not None and record_temporary is None:
            receipt = {'file_id': owned[:2], 'birthtime_ns': owned[2], 'size': size, 'sha256': digest.hexdigest()}
            try:
                remove_file_verified(temporary, receipt)
            except FileNotFoundError:
                pass
        raise


def batch_delivery(task):
    output = Path(task['output_root'])
    delivery = Path(task['delivery_root'])
    require(delivery.parent == output and local_input_path(delivery) == delivery, '输出批次超出登记目录')
    return delivery


def is_file_prefix(partial, complete):
    if not 0 < partial.stat().st_size <= complete.stat().st_size:
        return False
    with partial.open('rb') as prefix, complete.open('rb') as source:
        while chunk := prefix.read(1024 * 1024):
            if chunk != source.read(len(chunk)):
                return False
    return True


def legacy_zip_prefix(partial, job, index, batch):
    # Require the first complete local header, including the planned member
    # name. A short prefix such as the generic PK signature proves no ownership.
    if partial.stat().st_size < 30 + len(batch[0]['target'].encode('utf-8')):
        return False
    for report in (job / 'packages').glob('*/report.json'):
        internal = report.parent / f'images-{index:03d}.zip'
        try:
            record = load_json(report)
            if record['status'] == 'passed':
                item = record['packages'][index - 1]
                if (item['name'] != internal.name or internal.stat().st_size != item['bytes']
                        or sha256(internal) != item['sha256']):
                    continue
                archive_stage.verify_zip(internal, batch)
                if is_file_prefix(partial, internal):
                    return True
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue
    return False


def verify_legacy_output(delivery, job, product, entries):
    batches = image_zip.split_entries(entries)
    expected = dict(zip(archive_stage.archive_names(product, len(batches)), batches))
    indices = {name: index for index, name in enumerate(expected, 1)}
    actual = {path.name: path for path in archive_stage.direct_children(delivery)}
    require(actual, '已有空目录无法确认归属，不能移动或覆盖')
    complete = actual.keys() == expected.keys()
    packages = {}
    for name, path in actual.items():
        if name in expected:
            packages[name] = archive_stage.verify_zip(path, expected[name], report=complete)
        else:
            base = name.removesuffix('.partial')
            require(name != base and base in expected and path.is_file()
                    and legacy_zip_prefix(path, job, indices[base], expected[base]),
                    '已有输出包含无法确认的文件，已保留：' + str(path))
    return [packages[name] for name in expected] if complete else None


class Pipeline(LegacyPipeline):
    version = "3.2.1"
    supported_versions = {"3.2.0", "3.2.1"}
    output_preview_revision = OUTPUT_PREVIEW_REVISION
    current_output_preview = current_output_preview
    require_current_output_preview = require_current_output_preview
    validate_previous_mapping = validate_previous_mapping
    retry_mapping_guard = validate_previous_mapping

    def _older(self):
        pipeline = OldPipeline(self.sessions)
        pipeline.guard, pipeline.running_roots = self.guard, self.running_roots
        pipeline.organize_startup = self.organize_startup
        return pipeline

    def task(self, job_id):
        path = self.task_path(job_id) / "task.json"
        recovered = self.organize_startup.reconcile(path, durable_json)
        if recovered is not None:
            return recovered
        if path.is_file():
            task = task_journal.read_task(path)
            if task.get('undo_worker_lock') == 'organize':
                return self._reconcile_organize_undo(path, task)
            if task.get('undo_worker_lock') == 'naming':
                return discover_naming_undo(self, task, path, durable_json)
            if self._reviewed_worker_ended(path, task):
                recovered = dict(task)
                stage = self._recover_reviewed_output(recovered)
                with task_journal.transaction(path):
                    if load_json(path) == task:
                        if stage is not None:
                            self._schedule_zip_cleanup(recovered, stage)
                        if recovered != task:
                            durable_json(path, recovered)
                    else:
                        stage = None
                if stage is not None:
                    self._resume_zip_cleanup(recovered, stage)
            elif task.get('status') == 'packaged':
                self._resume_zip_cleanup(task)
            if task.get('pack_preview_id') and task.get('status') in {'packaged', 'review-pack-failed'}:
                self._resume_prior_review_cleanup(task)
            if task.get('status') in {'images-ready', 'packaged', 'review-pack-failed'}:
                self._resume_images_cleanup(task)
            with task_journal.transaction(path):
                # Validation and cleanup can outlive another reader's recovery
                # or a completed naming undo. Discover from the current journal.
                task = task_journal.read_task(path)
                if task.get('stage') == 'reviewed-packaging':
                    return task
                if task.get('version') in (self.supported_versions | {'3.1.0'}) and task.get('operation') != 'export-only':
                    task = discover_naming_undo(self, task, path, durable_json)
                    if task.get('naming_undo_status') in {'moving', 'needs-recovery'}:
                        return task
                    if task.get('recovery_status') == 'needs-recovery':
                        record = path.with_name('organize-record.json')
                        if record.is_file() and read_organize_record(record.parent, task)['status'] == 'undone':
                            task.update(status='undone', stage='undone', recovery_status='undone')
                            durable_json(path, task)
        return super().task(job_id)

    def _read_ordinary_completion(self, job, task):
        mode = task.get('output_mode')
        if not task.get('output_root'):
            return super()._read_ordinary_completion(job, task)
        if task.get('stage') != 'packaging' or task.get('action') != 'package' or mode not in {'images', 'zip'}:
            return None
        try:
            plan = load_json(job / 'plan-v3.json')
            require(plan['job_id'] == task['task_id'] and plan['session_id'] == task['session_id']
                    and plan['root'] == task['root'] and plan['output_mode'] == mode
                    and plan['before']['product'] == task['product']
                    and plan['delivery_root'] == task['delivery_root'] and plan['output_root'] == task['output_root'],
                    '已生成的成品回执与本批不一致')
            common_path = job / 'asin-output-plan.json'
            common = load_json(common_path)
            require(common['root'] == plan['root'], '成品计划与原图目录不一致')
            if mode == 'zip':
                return self._read_ordinary_zip(task, common, common_path)
            folder = self._image_delivery(plan, batch_delivery(task)) / IMAGE_FOLDER
            self._image_stage(task, common).verify_delivery(folder)
            allowed_asins = {entry['target'].split('.')[0] for entry in common['entries']}
            inventory = self._inventory(folder, allowed_asins)
            receipt = self._ordinary_receipt(task, common_path, 'images')
            if receipt is not None:
                require(receipt['delivery'] == str(folder) and archive_stage.matches_image_inventory(receipt['inventory'], inventory)
                        and receipt['directory_id'] == archive_stage.partial_file_identity(folder.lstat()),
                        '已发布 ASIN 图片与原交付回执不同')
            generated = job / 'images-generated.json'
            if generated.is_file():
                require(archive_stage.matches_image_inventory(load_json(generated), inventory), '已生成的 ASIN 图片与原回执不一致')
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return {'status': 'images-ready', 'stage': 'done', 'images_dir': str(folder),
                'image_count': len(inventory), 'allowed_asins': sorted(allowed_asins), 'generated_inventory': inventory,
                'ordinary_output_recovered': True}

    def _read_ordinary_zip(self, task, common, common_path):
        delivery = batch_delivery(task)
        allowed = (delivery, delivery / 'ZIP-恢复')
        stage = self._ordinary_zip_stage(task, common)
        receipt = self._ordinary_receipt(task, common_path, 'zip')
        if receipt is not None:
            folder = Path(receipt['delivery'])
            require(folder in allowed, 'ZIP 回执指向未登记的交付目录')
            candidates = (folder,)
        else:
            candidates = allowed
        for folder in candidates:
            if archive_stage.output_entry(folder).is_dir():
                try:
                    packages = self._verified_published_zip(folder, stage)
                    require(receipt is None or (
                        receipt['directory_id'] == archive_stage.partial_file_identity(folder.lstat())
                        and receipt['packages'] == packages), '已发布 ZIP 与原交付回执不同')
                except (OSError, ValueError):
                    continue
                return {'status': 'packaged', 'stage': 'done', 'zip_output': str(folder),
                        'zip_files': [str(folder / entry['name']) for entry in packages], 'packages': packages,
                        'image_count': common['image_count'], 'ordinary_output_recovered': True}
        return None

    @staticmethod
    def _ordinary_zip_stage(task, common):
        return archive_stage.ArchiveStage(
            task['output_root'], task['task_id'], task['product'], common['entries'],
            lambda entry: image_zip.safe_source(Path(common['root']), entry['source']),
        )

    @staticmethod
    def _ordinary_receipt(task, common_path, mode):
        path = common_path.with_name(f'ordinary-{mode}-receipt.json')
        if task.get('ordinary_receipt_version') == 1 or path.is_file():
            require(path.resolve() == path, '本批成品回执位置已变化')
            receipt = load_json(path)
            require(receipt['task_id'] == task['task_id'] and receipt['session_id'] == task['session_id']
                    and receipt['plan_sha256'] == sha256(common_path), '成品回执与冻结计划不一致')
            return receipt
        return None

    def _record_ordinary_delivery(self, task, delivery, directory, **details):
        job = self.task_path(task['task_id'])
        path = job / f"ordinary-{task['output_mode']}-receipt.json"
        require(path.resolve() == path and not path.with_suffix('.writing').is_symlink(), '本批成品回执位置已变化')
        receipt = {'task_id': task['task_id'], 'session_id': task['session_id'], 'delivery': str(delivery),
                   'plan_sha256': sha256(job / 'asin-output-plan.json'),
                   'directory_id': archive_stage.partial_file_identity(directory.lstat()), **details}
        if path.is_file():
            prior = load_json(path)
            if directory == delivery or prior['directory_id'] == receipt['directory_id']:
                require(archive_stage.matches_delivery_receipt(prior, receipt, 'inventory' if 'inventory' in details else None),
                        '成品与原交付回执不同，现有文件已保留')
        durable_json(path, receipt)
        if 'inventory' in details:
            durable_json(job / 'images-generated.json', details['inventory'])

    def _finish_ordinary_recovery(self, journal, task):
        if not task.get('ordinary_output_recovered'):
            return task
        if task['status'] == 'packaged':
            self._resume_zip_cleanup(task)
        elif task['status'] == 'images-ready':
            self._resume_images_cleanup(task)
        return load_json(journal)

    def _reviewed_worker_ended(self, journal, task):
        if task.get('stage') != 'reviewed-packaging' or task['status'] not in {'queued', 'running'}:
            return False
        if task.get('pack_preview_id') in self.reviewed_pack_jobs:
            return False
        if task.get('reviewed_worker_claim'):
            return not task_journal.worker_active(journal, 'reviewed')
        return not legacy_worker_active(journal, task)

    def prepare(self, session_id, action="package", **kwargs):
        return prepare_scoped(self, session_id, action, **kwargs)

    def preview(self, preview_id):
        plan = super().preview(preview_id)
        if plan.get('operation') == 'rename-only' and 'scope' in plan:
            plan.update(batch_members(plan['before']['files'], plan['summary']))
        return plan

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            job = self.task_path(plan['job_id'])
            if (job/'task.json').exists():
                return self.task(plan['job_id'])
            if plan['action'] == 'organize':
                require(plan.get('tool_version') in self.supported_versions,
                        '预览版本与当前命令不匹配，请使用对应版本或重新预览')
            else:
                self.require_current_output_preview(plan)
            state = self.sessions.load(plan['session_id'])
            require(state['revision']==plan['revision'],'预览之后布局已变更，请重新预览')
            if plan['action'] == 'package' and self.product_provenance is not self.sessions:
                approved = plan['before'] if 'draft_before' in plan else state
                selected_ids = {row['id'] for row in plan['summary'] if row.get('slot')}
                self.product_provenance.check_product(approved, selected_ids=selected_ids)
            require(state['session_id'] not in self.sessions.busy and path_key(state['root']) not in self.running_roots,'这个图片目录已有任务正在执行')
            self.sessions.require_recovered_sources(plan['allowed_roots'], excluding=plan['job_id'])
            self.sessions.verify(state)
            if plan.get('catalog_file'):
                require(image_zip.local_input_digest(plan['catalog_file'])==plan['mapping_sha256'],'映射文件在预览后已变化，请重新预览')
            # Older previews embedded the approved batch scope in the draft.
            plan = {**plan, 'before': {**plan['before'], 'scope': state['scope']}}
            if 'draft_before' in plan:
                require(state['root'] == plan['root'], '预览之后原图目录已变更，请重新预览')
                plan['draft_before'] = state
            if plan['action'] == 'package' and plan.get('output_mode') == 'images':
                plan['image_stage_format'] = 1
            confirmed = self._export_confirmed_order(plan['before'], plan)
            processed = set(plan['processed_ids'])
            handled = [row for row in plan['before']['files'] if row['id'] in processed]
            selected = sum(row['position'] is not None for row in handled)
            task = {'task_id':plan['job_id'],'version':self.version,'session_id':state['session_id'],'root':state['root'],
                    'created_at':now(),'status':'queued','stage':'organizing','action':plan['action'],'product':plan['before']['product'],
                    'catalog_version':plan['before']['catalog_version'],'output':str(job),'record':str(job/'organize-record.json'),
                    'zip_files':[],'worker_pid':os.getpid(),'scope':plan['scope'],
                    'handled_colors':plan['handled_colors'],'untouched_colors':plan['untouched_colors'],
                    'selected_images':selected,'extra_images':len(handled) - selected}
            if plan['action'] == 'package':
                task.update(asin_count=plan['asin_count'], pending_count=plan.get('pending_count', 0))
            job.mkdir(exist_ok=True)
            return self._queue_ordinary_batch(plan, task, confirmed, background=background)

    def _execute_locked(self, plan, **kwargs):
        result = super()._execute_locked(plan, **kwargs)
        journal = self.task_path(plan['job_id']) / 'task.json'
        latest = self.task(plan["job_id"])
        if (plan["action"] == "package" and latest["status"] == "organize-failed"
                and latest.get("recovery_status") == "applied"):
            record = load_json(self.task_path(plan["job_id"]) / "organize-record.json")
            if record["status"] == "applied":
                # Even if the first output-stage journal write failed, the
                # already committed organize phase must never be repeated.
                snapshot = load_json(self.task_path(plan["job_id"]) / "order-after-organize-v3.json")
                failed = dict(latest, status="package-failed", stage="packaging", export_signature=content_signature(snapshot, plan["scope"]))
                task_journal.compare_and_write(journal, latest, failed, durable_json)
        return result

    def _verified_output_sources(self, plan, state):
        require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
        approved = {row['id'] for row in plan['summary'] if row.get('slot')}
        rows = [row for row in state['files']
                if row['position'] is not None and scopes.includes(plan['scope'], row['color'])]
        require(approved and {row['id'] for row in rows} == approved and len(rows) == len(approved),
                '本批输出图片与已确认的槽位不一致，请重新预览')
        selected = {**state, 'files': rows}
        self.sessions.verify_recorded_files(selected)
        return selected

    def _package(self, plan, state, task, *, retry=False):
        if not plan.get("output_root"):
            return super()._package(plan, state, task)
        require_output_outside_sources(plan['output_root'], state['root'],
                                       [*plan['allowed_roots'], *self.sessions.allowed(state)])
        job = self.task_path(task["task_id"])
        task.update(status="running", stage="packaging", output_mode=plan.get("output_mode", "zip"),
                    export_signature=content_signature(state, plan["scope"]), export_snapshot=copy.deepcopy(state),
                    output_root=plan["output_root"], delivery_root=plan["delivery_root"], failed_phase=None)
        task['ordinary_receipt_version'] = 1
        durable_json(job / "task.json", task)
        if retry:
            output_state = self._verified_output_sources(plan, state)
        else:
            self.sessions.verify(state)
            output_state = state
        require(image_zip.local_input_digest(plan["catalog_file"]) == plan["mapping_sha256"], "映射数据发生变化，请提供原版本后重试")
        order = package_order(output_state, plan["scope"])
        selected_files = retry or state.get("input_mode") == "selected-files"
        common = image_zip.make_plan(state["root"], order, plan["mapping"], selected_files=selected_files)
        durable_json(job / "asin-output-plan.json", image_zip.delivery_plan(common))
        delivery = batch_delivery(plan)
        image_stage = zip_stage = None

        def recheck_source():
            self._check_retry_product(state, plan, task)

        def publication():
            return self.sessions.verify_product_for_publication(recheck_source)

        if task["output_mode"] == "images":
            image_stage = self._image_stage(task, common)
            destination = self._image_delivery(plan, delivery)
            final = destination / IMAGE_FOLDER
            publish = not destination.exists()
            images = final
            if publish:
                image_stage.build(copy_verified)
                self._check_retry_product(state, plan, task)
                images = image_stage.payload / IMAGE_FOLDER
            allowed_asins = {entry['target'].split('.')[0] for entry in common['entries']}
            image_stage.verify_delivery(images)
            inventory = self._inventory(images, allowed_asins)
            self._record_ordinary_delivery(task, final, images, inventory=inventory)
            if publish:
                image_stage.publish(destination, publication=publication)
            task.update(status="images-ready", stage="done", images_dir=str(final), image_count=len(inventory),
                        allowed_asins=sorted(allowed_asins), generated_inventory=inventory)
        else:
            recovery_folder = "ZIP-恢复"
            legacy = task['version'] != self.version
            if legacy and delivery.is_dir() and {path.name for path in delivery.iterdir()} <= {recovery_folder}:
                # Older publishers created the final directory before writing
                # any ZIP. Use a separate child without moving that directory.
                delivery = delivery / recovery_folder
                require(local_input_path(delivery) == delivery, "恢复输出目录超出登记范围")
            zip_stage = self._ordinary_zip_stage(task, common)
            existing = delivery.exists()
            packages = None
            if existing:
                try:
                    packages = archive_stage.verified_delivery(delivery, zip_stage.expected)
                except (OSError, ValueError):
                    if not legacy:
                        raise
                    packages = verify_legacy_output(delivery, job, state['product'], common['entries'])
            publish = packages is None
            if publish:
                packages = zip_stage.build()
                self._check_retry_product(state, plan, task)
                if existing and delivery.exists():
                    verified = verify_legacy_output(delivery, job, state['product'], common['entries'])
                    if verified is not None:
                        packages, publish = verified, False
            self._record_ordinary_delivery(task, delivery, zip_stage.payload if publish else delivery, packages=packages)
            if publish:
                if existing and delivery.exists():
                    delivery.rename(delivery.with_name(f".interrupted-zip-{task['task_id']}-{uuid.uuid4().hex}"))
                zip_stage.publish(delivery, publication=publication, packages=packages)
            paths = [str(delivery / package['name']) for package in packages]
            task.update(status="packaged", stage="done", zip_output=str(delivery), zip_files=paths,
                        packages=packages, image_count=common['image_count'])
        task.pop("error", None)
        if zip_stage is not None:
            self._schedule_zip_cleanup(task, zip_stage)
        durable_json(job / "task.json", task)
        if zip_stage is not None:
            self._resume_zip_cleanup(task, zip_stage)
        if image_stage is not None:
            self._resume_images_cleanup(task, image_stage)
        try:
            latest = self.sessions.load(state["session_id"])
            latest["last_output_job"] = task["task_id"]
            self.sessions.persist(latest)
        except (OSError, ValueError) as exc:
            self._record_output_warning(task, "成品已完成，保存最近成果入口失败：" + str(exc) + "；可按本批输出路径或批次 ID 查看")

    @staticmethod
    def _image_delivery(plan, delivery):
        if not delivery.exists() and not delivery.is_symlink():
            return delivery
        children = archive_stage.direct_children(delivery)
        if delivery / IMAGE_FOLDER in children:
            return delivery
        require('image_stage_format' not in plan,
                '本批输出目录已存在，且没有可核验的 ASIN 图片；既有目录已保留：' + str(delivery))
        recovery = delivery / LEGACY_IMAGE_RECOVERY_FOLDER
        require(all(path == recovery or path.is_dir() and re.fullmatch(r'\.building-[0-9a-f]{32}', path.name)
                    for path in children), '旧版图片交付目录含有无法识别的内容，已保留：' + str(delivery))
        if recovery in children:
            require({path.name for path in archive_stage.direct_children(recovery)} == {IMAGE_FOLDER},
                    '旧版图片恢复位置已被占用，原内容已保留：' + str(recovery))
        return recovery

    @staticmethod
    def _image_stage(task, common):
        return archive_stage.ImageStage(task['output_root'], task['task_id'], task['product'], common['entries'],
                                        lambda row: image_zip.safe_source(Path(common['root']), row['source']))

    def _resume_images_cleanup(self, task, stage=None):
        if task.get('operation') == 'export-only' or not task.get('output_root') or not task.get('images_dir'):
            return
        job_id = task['task_id']
        prefix = archive_stage.ImageStage.stage_prefix
        job = self.task_path(job_id)
        try:
            if not archive_stage.cleanup_candidates(task['output_root'], job_id, prefix=prefix):
                return
            with archive_stage.cleanup_claim(job / 'image-stage-cleanup.lock') as claimed:
                if not claimed:
                    return
                if stage is None:
                    stage = self._image_stage(task, load_json(job / 'asin-output-plan.json'))
                folder = self._reviewed_images(task)
                if any(archive_stage.output_entry(candidate / archive_stage.PAYLOAD).is_dir()
                       for candidate in archive_stage.cleanup_candidates(task['output_root'], job_id, prefix=prefix)):
                    stage.verify_delivery(folder)
                stage.discard()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            warning = 'ASIN 图片已发布，暂存清理未完成，已保留：' + str(exc)
            if warning not in (task.get('warning') or ''):
                self._record_output_warning(task, warning)

    def _record_output_warning(self, task, message, *, replacing=None):
        path = self.task_path(task['task_id']) / 'task.json'
        try:
            with task_journal.transaction(path):
                recorded = load_json(path)
                keys = ('status', 'zip_files', 'images_dir', 'pack_preview_id')
                if any(recorded.get(key) != task.get(key) for key in keys):
                    return  # A later reviewed attempt may already own the task journal.
                previous = recorded.get('warning', '')
                if replacing:
                    previous = ('；' + previous + '；').replace('；' + replacing + '；', '；', 1).strip('；')
                warning = '；'.join(item for item in (previous, message) if item)
                if warning:
                    recorded['warning'] = warning
                else:
                    recorded.pop('warning', None)
                durable_json(path, recorded)
        except (OSError, ValueError):
            # The published paths and completed status are already durable.
            pass

    def _zip_cleanup_path(self, task, token):
        return self.task_path(task['task_id']) / f'zip-cleanup-{token}.json'

    def _schedule_zip_cleanup(self, task, stage):
        path = self._zip_cleanup_path(task, stage.token)
        if not path.is_file():
            try:
                durable_json(path, self._zip_cleanup_record(task, 'pending'))
            except OSError:
                # A reader can discover the verified stage from the completed task.
                pass

    @staticmethod
    def _zip_cleanup_record(task, state, **details):
        record = {'state': state, 'zip_output': task['zip_output'], **details}
        if state in {'pending', 'retry'} and task.get('pack_preview_id'):
            keys = ('task_id', 'status', 'pack_preview_id', 'product', 'output_root', 'delivery_root',
                    'images_dir', 'zip_output', 'zip_files')
            record['result'] = {key: task[key] for key in keys}
        return record

    def _resume_prior_review_cleanup(self, task):
        preview_id = task['pack_preview_id']
        if not isinstance(preview_id, str) or not re.fullmatch(r'[0-9a-f]{32}', preview_id):
            return
        job = self.task_path(task['task_id'])
        current = self._zip_cleanup_path(task, 'reviewed-' + preview_id)
        for path in job.glob('zip-cleanup-reviewed-*.json'):
            if path == current:
                continue
            try:
                record = load_json(path)
                result = record.get('result') if isinstance(record, dict) else None
                if (isinstance(result, dict) and result.get('task_id') == task['task_id'] and result.get('status') == 'packaged'
                        and isinstance(result.get('pack_preview_id'), str) and re.fullmatch(r'[0-9a-f]{32}', result['pack_preview_id'])
                        and path == self._zip_cleanup_path(result, 'reviewed-' + result['pack_preview_id'])):
                    self._resume_zip_cleanup(result)
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _completed_zip_stage(self, task):
        delivery = batch_delivery(task)
        if task.get('pack_preview_id'):
            preview_id = task['pack_preview_id']
            _, stage = self._reviewed_stage(task, preview_id)
            folder = self._reviewed_destination(task, preview_id)
        else:
            job = self.task_path(task['task_id'])
            common = load_json(job / 'asin-output-plan.json')
            stage = archive_stage.ArchiveStage(task['output_root'], task['task_id'], task['product'], common['entries'],
                                               lambda row: image_zip.safe_source(Path(common['root']), row['source']))
            folder = Path(task['zip_output'])
            require(folder in {delivery, delivery / 'ZIP-恢复'}, '已发布目录与本批不一致')
        require(folder == Path(task['zip_output']), '已发布目录与本批不一致')
        return stage, folder

    @staticmethod
    def _verified_published_zip(folder, stage):
        try:
            return archive_stage.verified_delivery(folder, stage.expected)
        except PermissionError:
            raise
        except (OSError, ValueError):
            batches = image_zip.split_entries(stage.entries)
            names = archive_stage.archive_names(stage.product, len(batches))
            return archive_stage.verified_delivery(folder, dict(zip(names, batches)))

    def _resume_zip_cleanup(self, task, stage=None):
        preview_id = task.get('pack_preview_id')
        if preview_id:
            if not isinstance(preview_id, str) or not re.fullmatch(r'[0-9a-f]{32}', preview_id):
                return
            token = 'reviewed-' + preview_id
        elif task.get('operation') != 'export-only' and task.get('output_mode') == 'zip':
            token = task['task_id']
        else:
            return
        if not task.get('output_root') or not task.get('zip_output') or not task.get('zip_files'):
            return
        path = self._zip_cleanup_path(task, token)
        try:
            if not path.is_file() and not archive_stage.cleanup_candidates(task['output_root'], token):
                return
            record = load_json(path) if path.is_file() else {}
            if not self._zip_cleanup_due(record, task):
                return
            with archive_stage.cleanup_claim(path.with_suffix('.lock')) as claimed:
                if claimed:
                    self._continue_zip_cleanup(task, stage, path, token)
        except (OSError, ValueError, KeyError, TypeError):
            # Clean-up bookkeeping is advisory once the output is published.
            pass

    @staticmethod
    def _zip_cleanup_due(record, task):
        require(isinstance(record, dict), '暂存清理记录无效')
        if record and record.get('zip_output') != task['zip_output']:
            return False
        if record.get('state') in {'done', 'preserved'}:
            return False
        if record.get('pid') != os.getpid():
            return True
        return record.get('retry_after', 0) <= time.monotonic()

    def _continue_zip_cleanup(self, task, stage, path, token):
        record = load_json(path) if path.is_file() else {}
        if not self._zip_cleanup_due(record, task):
            return
        task_path = self.task_path(task['task_id']) / 'task.json'
        latest = load_json(task_path)
        keys = ('status', 'zip_output', 'zip_files', 'pack_preview_id')
        if any(latest.get(key) != task.get(key) for key in keys):
            # Reviewed tokens are unique to one publication. Validate its
            # delivery afresh if another attempt has since taken over.
            stage = None
        state, warning = 'done', None
        try:
            if stage is None:
                stage, folder = self._completed_zip_stage(task)
            else:
                folder = Path(task['zip_output'])
            candidates = archive_stage.cleanup_candidates(task['output_root'], token)
            if any(archive_stage.output_entry(candidate / archive_stage.PAYLOAD).is_dir() for candidate in candidates):
                self._verified_published_zip(folder, stage)
            self._cleanup_published_zip(task, stage)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Invalid or missing proof stays visible but is not reread on every poll.
            state = 'retry' if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError) else 'preserved'
            warning = 'ZIP 已发布，暂存清理未完成，已保留：' + str(exc)
        if warning != record.get('warning'):
            self._record_output_warning(task, warning, replacing=record.get('warning'))
        durable_json(path, self._zip_cleanup_record(task, state, warning=warning,
                                                    pid=os.getpid(), retry_after=time.monotonic() + 2))

    def _cleanup_published_zip(self, task, stage):
        stage.discard()

    def _committed_output_signature(self, state, plan, task):
        return committed_output_signature(self.task_path(task['task_id']), state, plan, task,
                                          lambda value: content_signature(value, plan['scope']))

    def retry_inputs(self, state, plan, task):
        expected = task.get('export_signature') or self._committed_output_signature(state, plan, task)
        return state, expected

    def retry_package(self, job_id, *, background=True):
        with self.guard, self.sessions.lock:
            task = self.task(job_id)
            if task['status'] in {'packaged', 'images-ready'} and task.get('ordinary_output_recovered'):
                return task
            if task.get("version") not in self.supported_versions:
                return self._older().retry_package(job_id, background=background)
            require(task["status"] == "package-failed", "这个批次不需要重试输出")
            state = self.sessions.load(task["session_id"])
            plan = read_organize_plan(self.task_path(job_id), task)
            state, expected = self.retry_inputs(state, plan, task)
            require(content_signature(state, plan["scope"]) == expected, "图片位置、命名或映射已变化，请重新预览")
            require(state["session_id"] not in self.sessions.busy and path_key(state["root"]) not in self.running_roots, "任务正在执行")
            require(not undo_work_running(task), '本批正在恢复命名')
            self._verified_output_sources(plan, state)
            observed = dict(task)
            task.update(status="queued", stage="packaging", worker_pid=os.getpid(), export_signature=expected,
                        started_at=now())
            def run():
                try:
                    with self.sessions.lock, self.sessions.lock_root(plan['root']), ExitStack() as leases:
                        current, expected = self.retry_inputs(self.sessions.load(task['session_id']), plan, task)
                        for archive in current['archive_roots']:
                            leases.enter_context(self.sessions.lock_root(archive))
                        require(content_signature(current, plan['scope']) == expected, '图片位置、命名或映射已变化，请重新预览')
                        self._package(plan, current, task, retry=True)
                except Exception as exc:
                    task.update(status="package-failed", error=str(exc))
                    durable_json(self.task_path(job_id) / "task.json", task)
                finally:
                    self._release(plan)
            return self._start_retry_worker(plan, task, observed, run, background=background)

    def _inventory(self, folder, allowed_asins):
        folder = local_input_path(folder)
        require(folder.is_dir(), "ASIN 图片目录不存在")
        found, occupied = {}, set()
        for path in sorted(folder.iterdir()):
            resolved = local_input_path(path)
            if resolved.is_dir():
                raise image_zip.InputError("ASIN 图片目录不能包含子文件夹：" + path.name)
            match = REVIEWED_IMAGE_NAME.fullmatch(path.name)
            if match is None and path.suffix.lower() not in image_zip.PHOTO_EXT:
                continue
            require(resolved.parent == folder, "图片指向成品目录之外")
            require(match is not None, "图片命名无效：" + path.name)
            extension = (match[3] or '').lower()
            require('.' + extension in image_zip.SUPPORTED, '成品图片扩展名无效：' + path.name + '（支持 JPG、JPEG、PNG、BMP）')
            before = archive_stage.file_fingerprint(path)
            file_id = list(before[:2])
            require_image(path)
            asin, position = match[1].upper(), match[2].upper()
            require(asin in allowed_asins, "图片不属于本批 ASIN：" + path.name)
            require((asin, position) not in occupied, "同一 ASIN 位置有重复图片：" + path.name)
            occupied.add((asin, position))
            with image_zip.open_source(path, {'file_id': file_id}) as contents:
                digest = hashlib.file_digest(contents, 'sha256').hexdigest()
            require(archive_stage.file_fingerprint(path) == before, '检查期间成品图片已变化：' + path.name)
            found[path.name] = {"source": path.name, "target": f"{asin}.{position}.{extension}",
                                "size": before[2], "sha256": digest, "file_id": file_id}
        require(found, "成品文件夹中没有可打包图片")
        return found

    def _validate_reviewed_mapping(self, task):
        validate_reviewed_mapping(self, task)

    @staticmethod
    def _pin_reviewed_directories(lease, task, images, expected=None):
        paths = (Path(task['output_root']), batch_delivery(task), images)
        identities = [output_directory_id(task, allow_legacy=True), identity(paths[1]), identity(images)]
        require(expected is None or expected == identities, '成品目录已变化，请重新检查')
        for path, file_id in zip(paths, identities):
            lease.enter_context(hold_directory(path, file_id, '成品目录已变化，请重新检查'))
        return identities

    def preview_output(self, job_id):
        with self.guard, ExitStack() as lease:
            task = self.task(job_id)
            folder = self._reviewed_images(task)
            directory_ids = self._pin_reviewed_directories(lease, task, folder)
            require_output_outside_sources(task['output_root'], task['root'])
            self._validate_reviewed_mapping(task)
            current = self._inventory(folder, set(task["allowed_asins"]))
            old = task["generated_inventory"]
            changes = {"added": sorted(current.keys() - old.keys()), "removed": sorted(old.keys() - current.keys()),
                       "changed": sorted(k for k in current.keys() & old.keys() if current[k]["sha256"] != old[k]["sha256"]
                                         or 'file_id' in old[k] and current[k]['file_id'] != old[k]['file_id'])}
            archive_stage.split_entries(list(current.values()))
            value = {"preview_id": uuid.uuid4().hex, "task_id": job_id, "images_dir": str(folder),
                     "files": current, "changes": changes, "image_count": len(current), "directory_ids": directory_ids}
            durable_json(self.previews / (value["preview_id"] + "-output.json"), value)
            return value

    @staticmethod
    def _reviewed_images(task):
        require(task.get('images_dir'), '该批次没有 ASIN 图片文件夹')
        folder = Path(task['images_dir'])
        delivery = batch_delivery(task)
        allowed = {delivery / IMAGE_FOLDER, delivery / LEGACY_IMAGE_RECOVERY_FOLDER / IMAGE_FOLDER}
        require(folder in allowed and local_input_path(folder) == folder, '图片目录超出本批输出范围')
        return folder

    @staticmethod
    def _reviewed_destination(task, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '成品预览标识无效')
        folder = batch_delivery(task) / ('ZIP-' + preview_id[:12])
        require(local_input_path(folder) == folder, 'ZIP 输出超出本批范围')
        return folder

    def _recover_reviewed_output(self, task):
        preview_id = task.get('pack_preview_id')
        try:
            folder = self._reviewed_destination(task, preview_id)
            preview, stage = self._reviewed_stage(task, preview_id)
            packages = self._verified_published_zip(folder, stage)
            receipt = self.task_path(task['task_id']) / ('pack-' + preview_id + '.json')
            with task_journal.transaction(receipt):
                try:
                    recorded = load_json(receipt)
                except FileNotFoundError:
                    recorded = None
                if task.get('pack_receipt_version') == 2:
                    require(isinstance(recorded, dict) and bool(recorded.get('packages')),
                            '找不到本次 ZIP 的原交付回执，不能重新登记成果')
                if recorded:
                    require({key: value for key, value in recorded.items() if key != 'packages'} == preview,
                            '本次 ZIP 回执与确认预览不同')
                if recorded and 'packages' in recorded:
                    require(recorded['packages'] == packages, '已发布 ZIP 的摘要与原交付回执不同')
                else:
                    durable_json(receipt, dict(preview, packages=packages))
        except PermissionError:
            # The workspace or the published ZIP may be temporarily locked.
            # Keep this preview eligible for the next status check.
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            task.update(status='review-pack-failed', stage='done',
                        error='上次成品打包中断，请重新检查本批图片后打包；原图和旧成果保留：' + str(exc))
            return
        self._finish_reviewed_output(task, preview, folder, packages)
        return stage

    def _reviewed_stage(self, task, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '成品预览标识无效')
        preview = image_zip.confirmed_preview(load_json(self.previews / (preview_id + '-output.json')), preview_id)
        require(preview['task_id'] == task['task_id'], '成品预览与本批不一致')

        def source(row):
            images = self._reviewed_images(task)
            require(str(images) == preview['images_dir'], '成品目录已变化')
            path = images / row['source']
            require(local_input_path(path).parent == images, '成品图片超出目录')
            return path

        return preview, archive_stage.ArchiveStage(task['output_root'], 'reviewed-' + preview_id, task['product'],
                                                  list(preview['files'].values()), source)

    @staticmethod
    def _finish_reviewed_output(task, preview, folder, packages):
        task.update(status='packaged', stage='done', zip_output=str(folder),
                    zip_files=[str(folder / package['name']) for package in packages], packages=packages,
                    image_count=len(preview['files']))
        task.pop('error', None)

    def _verified_review_receipt(self, task, preview, receipt):
        preview_id = preview['preview_id']
        recorded = load_json(receipt)
        require(isinstance(recorded, dict) and {key: value for key, value in recorded.items() if key != 'packages'} == preview,
                '历史 ZIP 回执与确认预览不同')
        _, stage = self._reviewed_stage(task, preview_id)
        folder = self._reviewed_destination(task, preview_id)
        packages = self._verified_published_zip(folder, stage)
        if task.get('pack_preview_id') == preview_id and task.get('pack_receipt_version') == 2:
            require(recorded.get('packages'), '找不到本次 ZIP 的原交付摘要')
        if 'packages' in recorded:
            require(recorded['packages'] == packages, '历史 ZIP 的摘要与原交付回执不同')
        return folder, packages

    def _replay_reviewed_output(self, task, preview):
        preview_id = preview['preview_id']
        if task.get('pack_preview_id') == preview_id:
            return None
        receipt = self.task_path(task['task_id']) / ('pack-' + preview_id + '.json')
        if not receipt.is_file():
            return None
        folder, packages = self._verified_review_receipt(task, preview, receipt)
        keys = ('task_id', 'session_id', 'version', 'product', 'catalog_version', 'operation', 'action',
                'output_mode', 'output', 'output_root', 'delivery_root', 'images_dir')
        historical = {key: task[key] for key in keys if key in task}
        if historical.get('operation') == 'export-only':
            self._historical_slot_metadata(historical, preview)
        elif 'scope' in task:
            historical['scope'] = task['scope']
        historical['pack_preview_id'] = preview_id
        self._finish_reviewed_output(historical, preview, folder, packages)
        return historical

    def _historical_slot_metadata(self, task, preview):
        plan = load_json(self.task_path(task['task_id']) / 'plan-v33.json')
        require(plan.get('operation') == 'export-only' and plan.get('job_id') == task['task_id']
                and plan.get('session_id') == task['session_id'] and plan.get('delivery_root') == task['delivery_root']
                and str(Path(plan['delivery_root']) / IMAGE_FOLDER) == preview['images_dir'],
                '历史 ZIP 与本批按位置计划不一致')
        for key in ('colors', 'slots'):
            values = plan[key]
            require(isinstance(values, list) and values and all(isinstance(value, str) for value in values),
                    '历史 ZIP 缺少可核验的颜色或位置')
            task[key] = values
        task['missing'] = plan.get('missing', [])

    def pack_output(self, preview_id, *, background=True):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "成品预览标识无效")
        with self.guard, ExitStack() as admission:
            preview = image_zip.confirmed_preview(load_json(self.previews / (preview_id + "-output.json")), preview_id)
            job = self.task_path(preview['task_id'])
            journal = job / 'task.json'
            candidate = load_json(journal)
            require(candidate['task_id'] == preview['task_id'], '成品预览与本批不一致')
            historical = self._replay_reviewed_output(candidate, preview)
            if historical is not None:
                return historical
            task = self.task(preview['task_id'])
            if task.get("pack_preview_id") == preview_id:
                if task['status'] == 'packaged':
                    folder, packages = self._verified_review_receipt(task, preview, job / ('pack-' + preview_id + '.json'))
                    require(task.get('zip_output') == str(folder)
                            and task.get('zip_files') == [str(folder / row['name']) for row in packages],
                            'ZIP 交付路径与本批记录不同')
                return task
            if task.get('pack_preview_id') != candidate.get('pack_preview_id'):
                historical = self._replay_reviewed_output(task, preview)
                if historical is not None:
                    return historical
            require(task["status"] not in {"running", "queued"}, "本批正在执行")
            require(not undo_work_running(task), '本批正在恢复命名')
            observed = dict(task)
            images = self._reviewed_images(task)
            require(preview.get('directory_ids'), '旧成品预览没有目录身份，请重新检查成品再打包')
            self._pin_reviewed_directories(admission, task, images, preview['directory_ids'])
            require_output_outside_sources(task['output_root'], task['root'])
            self._validate_reviewed_mapping(task)
            require(all('file_id' in row for row in preview['files'].values()), '旧成品预览没有图片身份，请重新检查成品再打包')
            current = self._inventory(images, set(task['allowed_asins']))
            require(str(images) == preview['images_dir'] and current == preview['files'], '成品在预览后发生变化，请重新检查并确认')
            folder = self._reviewed_destination(task, preview_id)
            previous = task.get('pack_preview_id')
            if previous and previous != preview_id and task.get('status') != 'packaged':
                # Keep the old preview discoverable until its verified stage is reclaimed.
                try:
                    _, old_stage = self._reviewed_stage(task, previous)
                    old_lock = self._zip_cleanup_path(task, old_stage.token).with_suffix('.lock')
                    with archive_stage.cleanup_claim(old_lock) as claimed:
                        if claimed:
                            old_stage.discard()
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    task['warning'] = '此前打包暂存未能核验，已保留：' + str(exc)
            _, stage = self._reviewed_stage(task, preview_id)
            task.update(status="running", stage="reviewed-packaging", pack_preview_id=preview_id,
                        pack_receipt_version=2, reviewed_worker_claim=True, worker_pid=os.getpid(), started_at=now())

            def run():
                try:
                    require(not archive_stage.output_entry(folder).exists(), '本次 ZIP 输出目录已存在')
                    packages = stage.build()
                    require(self._reviewed_images(task) == images
                            and self._inventory(images, set(task['allowed_asins'])) == current,
                            '打包期间成品图片变化，请重新检查')
                    require(self._reviewed_destination(task, preview_id) == folder, '本次 ZIP 输出目录已变化')
                    def approve_publication():
                        self._validate_reviewed_mapping(task)
                        durable_json(journal.with_name('pack-' + preview_id + '.json'), dict(preview, packages=packages))

                    stage.publish(folder, publication=lambda: self.sessions.verify_product_for_publication(approve_publication),
                                  packages=packages)
                    self._finish_reviewed_output(task, preview, folder, packages)
                    self._schedule_zip_cleanup(task, stage)
                except Exception as exc:
                    task.update(status="review-pack-failed", stage="done", error=str(exc))
                try:
                    durable_json(journal, task)
                except (OSError, ValueError):
                    # The worker lease now ends; another reader can verify the published receipt.
                    return
                if task['status'] == 'packaged':
                    self._resume_zip_cleanup(task, stage)

            require(admission.enter_context(task_journal.worker_claim(journal, 'reviewed')), '本批正在打包成品')
            task_journal.claim_transition(journal, observed, task, durable_json)
            return self._start_reviewed_pack_worker(task, run, background=background, lease=admission.pop_all())

    def undo(self, job_id):
        """Best-effort filename undo; never move archives or remove outputs."""
        with self.guard, self.sessions.lock, ExitStack() as leases:
            task = self.task(job_id)
            leases.enter_context(self.sessions.lock_session(task['session_id']))
            state = self.sessions.load(task['session_id'])
            for root in state['archive_roots']:
                leases.enter_context(self.sessions.lock_root(root))
            record = self.task_path(job_id) / 'organize-record.json'
            if record.is_file():
                for root in read_organize_record(record.parent, task)['allowed_roots']:
                    leases.enter_context(self.sessions.lock_root(root))
            leases.enter_context(hold_draft_root(state))
            return self._undo_with_lock(job_id)

    def _undo_with_lock(self, job_id):
        task = self.task(job_id)
        if task.get("version") not in self.supported_versions:
            return self._older().undo(job_id)
        require(task["status"] not in {"running", "queued"}, "本批正在执行")
        require(not undo_work_running(task), '本批正在恢复命名')
        state = self.sessions.load(task["session_id"])
        require(state["session_id"] not in self.sessions.busy and path_key(state["root"]) not in self.running_roots, "目录正在执行")
        job = self.task_path(job_id)
        record = read_organize_record(job, task)
        if task.get('naming_undo_status') == 'needs-recovery':
            return apply_naming_undo(self, task, state, record, load_json(job / 'name-undo-v31.json'), durable_json, resume=True)
        if record["status"] in {"moving", "needs-recovery"}:
            return self._recover_scoped(task, state, record)
        require(record["status"] == "applied" and task.get("naming_undo_status") != "undone", "本批命名未执行或已撤销")
        require(self._undo_is_in_order(state, job_id), "请先处理较新的命名批次")
        self.sessions.require_recovered_sources(self.sessions.allowed(state), excluding=job_id)
        self.sessions.verify_recorded_files(state)
        entries = naming_undo_entries(state, record)
        undo_record = {'entries': entries, 'allowed_roots': [str(p) for p in self.sessions.allowed(state)],
                       'status': 'prepared', 'job_id': job_id, 'session_id': state['session_id']}
        return apply_naming_undo(self, task, state, record, undo_record, durable_json)

    def _recover_scoped(self, task, state, record):
        job = self.task_path(task['task_id'])
        plan = read_organize_plan(job, task)
        draft_before = plan.get('draft_before')
        with self._claim_undo_work(task, state) as journal:
            changes = {}
            try:
                try:
                    transition(record,job/'organize-record.json','old')
                    restored = copy.deepcopy(state)
                    if (draft_before is not None and task['task_id'] in state['history']
                            and state['revision'] == plan['revision'] + 1):
                        restored = copy.deepcopy(draft_before)
                        restored['revision'] = state['revision']
                        if 'last_output_job' in state:
                            restored['last_output_job'] = state['last_output_job']
                    else:
                        old_paths = {row['id']: row['old'] for row in record['entries']}
                        for row in restored['files']:
                            if row['id'] in old_paths:
                                row['source_path'] = old_paths[row['id']]
                        restored['archive_roots'] = list(dict.fromkeys(restored['archive_roots'] + plan['before']['archive_roots']))
                    restored['history'] = [uid for uid in restored['history'] if uid!=task['task_id']]
                    restored['last_job'] = restored['history'][-1] if restored['history'] else None
                    restored['revision'] += 1
                    # New photos can remain in the folder until the interrupted batch is recovered.
                    self.sessions.verify_recorded_files(restored)
                    self.sessions.persist(restored)
                except Exception as exc:
                    record.update(status='needs-recovery',undo_error=str(exc))
                    changes.update(recovery_status='needs-recovery', undo_recovery_pending=True)
                    durable_json(job/'organize-record.json',record)
                    raise image_zip.InputError('本批恢复未完成：'+str(exc)) from exc
                record.update(status='undone',undone_at=now())
                durable_json(job/'organize-record.json',record)
                changes.update(status='undone', stage='undone', recovery_status='undone')
                return restored
            finally:
                self._finish_undo_work(journal, **changes)
