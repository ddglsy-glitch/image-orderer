"""3.2 outputs: shared ASIN plan, inspectable copies, confirmed folder packaging."""
from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

import archive_stage
import image_zip
import task_journal
from image_validation import require_image
from image_zip import load_json, require, sha256
from pipeline_v3 import Pipeline as LegacyPipeline, transition, process_alive, undo_work_running
from pipeline_v31 import Pipeline as OldPipeline
from plan_v32 import prepare as prepare_scoped, package_order
import scope_v32 as scopes
from rename_files import durable_json, valid_name
from session_v3 import path_key, now
from scope_v32 import signature as content_signature


def copy_verified(source, destination, expected, *, record_temporary=None):
    destination = Path(destination)
    require(not destination.exists() and not destination.is_symlink(), "输出名称已存在：" + destination.name)
    temporary = destination.with_name(destination.name + ".partial")
    require(not temporary.exists() and not temporary.is_symlink(), "输出临时名称已存在")
    owned = None
    try:
        digest, size = hashlib.sha256(), 0
        with Path(source).open("rb") as src, temporary.open("xb") as out:
            stat = os.fstat(out.fileno())
            owned = stat.st_dev, stat.st_ino
            if record_temporary is not None:
                record_temporary(temporary, owned)
            while chunk := src.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        require(digest.hexdigest() == expected["sha256"] and size == expected["size"], "复制期间图片发生变化")
        require(sha256(temporary) == expected["sha256"], "成品内容校验失败")
        stat = temporary.lstat()
        require((stat.st_dev, stat.st_ino) == owned and not temporary.is_symlink(), "输出临时文件已被替换")
        require(not destination.exists() and not destination.is_symlink(), "输出名称已存在：" + destination.name)
        temporary.rename(destination)
    finally:
        if owned is not None:
            try:
                stat = temporary.lstat()
            except FileNotFoundError:
                pass
            else:
                if (stat.st_dev, stat.st_ino) == owned:
                    temporary.unlink(missing_ok=True)


def batch_delivery(task):
    output = Path(task['output_root'])
    delivery = Path(task['delivery_root'])
    require(delivery.parent == output and delivery.resolve() == delivery, '输出批次超出登记目录')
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
    for name, path in actual.items():
        if name in expected:
            archive_stage.verify_zip(path, expected[name])
        else:
            base = name.removesuffix('.partial')
            require(name != base and base in expected and path.is_file()
                    and legacy_zip_prefix(path, job, indices[base], expected[base]),
                    '已有输出包含无法确认的文件，已保留：' + str(path))
    return archive_stage.archive_report(delivery, expected) if actual.keys() == expected.keys() else None


class Pipeline(LegacyPipeline):
    version = "3.2.1"
    supported_versions = {"3.2.0", "3.2.1"}

    def _older(self):
        pipeline = OldPipeline(self.sessions)
        pipeline.guard, pipeline.running_roots = self.guard, self.running_roots
        return pipeline

    def task(self, job_id):
        path = self.task_path(job_id) / "task.json"
        if path.is_file():
            task = load_json(path)
            if task.get("stage") == "reviewed-packaging" and task["status"] in {"queued", "running"} and not process_alive(task.get("worker_pid")):
                recovered = dict(task)
                stage = self._recover_reviewed_output(recovered)
                with task_journal.transaction(path):
                    if load_json(path) == task:
                        if stage is not None:
                            self._schedule_zip_cleanup(recovered, stage)
                        durable_json(path, recovered)
                    else:
                        stage = None
                if stage is not None:
                    self._resume_zip_cleanup(recovered, stage)
            elif task.get('status') == 'packaged':
                self._resume_zip_cleanup(task)
            if task.get('pack_preview_id') and task.get('status') in {'packaged', 'review-pack-failed'}:
                self._resume_prior_review_cleanup(task)
            with task_journal.transaction(path):
                # Validation and cleanup can outlive another reader's recovery
                # or a completed naming undo. Discover from the current journal.
                task = load_json(path)
                if task.get('stage') == 'reviewed-packaging':
                    return task
                if task.get('version') in self.supported_versions and task.get('operation') != 'export-only':
                    self._discover_naming_undo(task, path)
                    if task.get('naming_undo_status') in {'moving', 'needs-recovery'}:
                        return task
                    if task.get('recovery_status') == 'needs-recovery':
                        record = path.with_name('organize-record.json')
                        if record.is_file() and load_json(record)['status'] == 'undone':
                            task.update(status='undone', stage='undone', recovery_status='undone')
                            durable_json(path, task)
        return super().task(job_id)

    def prepare(self, session_id, action="package", **kwargs):
        return prepare_scoped(self, session_id, action, **kwargs)

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            job = self.task_path(plan['job_id'])
            if (job/'task.json').exists():
                return self.task(plan['job_id'])
            state = self.sessions.load(plan['session_id'])
            require(state['revision']==plan['revision'],'预览之后布局已变更，请重新预览')
            require(state['session_id'] not in self.sessions.busy and path_key(state['root']) not in self.running_roots,'这个图片目录已有任务正在执行')
            self.sessions.require_recovered_sources(plan['allowed_roots'], excluding=plan['job_id'])
            self.sessions.verify(state)
            if plan.get('catalog_file'):
                require(sha256(plan['catalog_file'])==plan['mapping_sha256'],'映射文件在预览后已变化，请重新预览')
            # Older previews embedded the approved batch scope in the draft.
            plan = {**plan, 'before': {**plan['before'], 'scope': state['scope']}}
            if 'draft_before' in plan:
                require(state['root'] == plan['root'], '预览之后原图目录已变更，请重新预览')
                plan['draft_before'] = state
            confirmed = self._export_confirmed_order(plan['before'], plan)
            job.mkdir(exist_ok=True)
            processed = set(plan['processed_ids'])
            handled = [row for row in plan['before']['files'] if row['id'] in processed]
            selected = sum(row['position'] is not None for row in handled)
            task = {'task_id':plan['job_id'],'version':self.version,'session_id':state['session_id'],'root':state['root'],
                    'created_at':now(),'status':'queued','stage':'organizing','action':plan['action'],'product':plan['before']['product'],
                    'catalog_version':plan['before']['catalog_version'],'output':str(job),'record':str(job/'organize-record.json'),
                    'zip_files':[],'worker_pid':os.getpid(),'scope':plan['scope'],
                    'handled_colors':plan['handled_colors'],'untouched_colors':plan['untouched_colors'],
                    'selected_images':selected,'extra_images':len(handled) - selected}
            # Publish the queued job only after its immutable inputs are durable.
            journal = job / 'task.json'
            with task_journal.transaction(journal):
                if journal.is_file():
                    return load_json(journal)
                durable_json(job/'plan-v3.json',plan)
                durable_json(job/'input-order-v3.json',confirmed)
                durable_json(journal,task)
            self.sessions.busy.add(state['session_id']);self.running_roots.add(path_key(state['root']))
            if background:
                threading.Thread(target=self._execute,args=(plan,),daemon=True).start()
            else:
                self._execute(plan)
            return self.task(plan['job_id'])

    def _execute_locked(self, plan, **kwargs):
        result = super()._execute_locked(plan, **kwargs)
        journal = self.task_path(plan['job_id']) / 'task.json'
        latest = self.task(plan["job_id"])
        if plan["action"] == "package" and latest["status"] == "organize-failed":
            record = load_json(self.task_path(plan["job_id"]) / "organize-record.json")
            if record["status"] == "applied":
                # Even if the first output-stage journal write failed, the
                # already committed organize phase must never be repeated.
                snapshot = load_json(self.task_path(plan["job_id"]) / "order-after-organize-v3.json")
                failed = dict(latest, status="package-failed", stage="packaging", export_signature=content_signature(snapshot, plan["scope"]))
                task_journal.compare_and_write(journal, latest, failed, durable_json)
        return result

    def _package(self, plan, state, task):
        if not plan.get("output_root"):
            return super()._package(plan, state, task)
        job = self.task_path(task["task_id"])
        task.update(status="running", stage="packaging", output_mode=plan.get("output_mode", "zip"),
                    export_signature=content_signature(state, plan["scope"]), export_snapshot=copy.deepcopy(state),
                    output_root=plan["output_root"], delivery_root=plan["delivery_root"], failed_phase=None)
        durable_json(job / "task.json", task)
        self.sessions.verify(state)
        require(sha256(plan["catalog_file"]) == plan["mapping_sha256"], "映射数据发生变化，请提供原版本后重试")
        order = package_order(state, plan["scope"])
        selected_files = state.get("input_mode") == "selected-files"
        common = image_zip.make_plan(state["root"], order, plan["mapping"], selected_files=selected_files)
        durable_json(job / "asin-output-plan.json", common)
        delivery = batch_delivery(plan)
        stage = None
        if task["output_mode"] == "images":
            if not delivery.exists():
                delivery.mkdir()
            final = delivery / "ASIN图片"
            if final.exists():
                actual = self._inventory(final, {e["target"].split(".")[0] for e in common["entries"]})
                expected = {e["target"]: {k: e[k] for k in ("size", "sha256")} for e in common["entries"]}
                require({k: {f: v[f] for f in ("size", "sha256")} for k, v in actual.items()} == expected,
                        "已有 ASIN 图片与本批计划不同，请保留检查结果并重新生成新批次")
            else:
                staging = delivery / (".building-" + uuid.uuid4().hex)
                staging.mkdir()
                try:
                    for entry in common["entries"]:
                        copy_verified(Path(common["root"]) / entry["source"], staging / entry["target"], entry)
                    self._check_retry_product(state, plan, task)
                    staging.rename(final)
                except Exception:
                    require(staging.resolve().parent == delivery.resolve() and staging.name.startswith(".building-"), "临时输出目录越界")
                    if staging.exists():
                        shutil.rmtree(staging)
                    raise
            inventory = self._inventory(final, {entry["target"].split(".")[0] for entry in common["entries"]})
            durable_json(job / "images-generated.json", inventory)
            task.update(status="images-ready", stage="done", images_dir=str(final), image_count=len(inventory),
                        allowed_asins=sorted({entry["target"].split(".")[0] for entry in common["entries"]}),
                        generated_inventory=inventory)
        else:
            recovery_folder = "ZIP-恢复"
            legacy = task['version'] != self.version
            if legacy and delivery.is_dir() and {path.name for path in delivery.iterdir()} <= {recovery_folder}:
                # Older publishers created the final directory before writing
                # any ZIP. Use a separate child without moving that directory.
                delivery = delivery / recovery_folder
                require(delivery.resolve() == delivery, "恢复输出目录超出登记范围")
            stage = archive_stage.ArchiveStage(
                plan['output_root'], task['task_id'], state['product'], common['entries'],
                lambda entry: image_zip.safe_source(Path(common['root']), entry['source']),
            )
            existing = delivery.exists()
            packages = None
            if existing:
                try:
                    packages = archive_stage.verified_delivery(delivery, stage.expected)
                except (OSError, ValueError):
                    if not legacy:
                        raise
                    packages = verify_legacy_output(delivery, job, state['product'], common['entries'])
            if packages is None:
                packages = stage.build()
                self._check_retry_product(state, plan, task)
                if existing and delivery.exists():
                    newer = verify_legacy_output(delivery, job, state['product'], common['entries'])
                    if newer is None:
                        delivery.rename(delivery.with_name(f".interrupted-zip-{task['task_id']}-{uuid.uuid4().hex}"))
                        stage.publish(delivery)
                    else:
                        packages = newer
                else:
                    stage.publish(delivery)
            paths = [str(delivery / package['name']) for package in packages]
            task.update(status="packaged", stage="done", zip_output=str(delivery), zip_files=paths,
                        packages=packages, image_count=common['image_count'])
        task.pop("error", None)
        if stage is not None:
            self._schedule_zip_cleanup(task, stage)
        durable_json(job / "task.json", task)
        if stage is not None:
            self._resume_zip_cleanup(task, stage)
        try:
            latest = self.sessions.load(state["session_id"])
            latest["last_output_job"] = task["task_id"]
            self.sessions.persist(latest)
        except (OSError, ValueError) as exc:
            self._record_output_warning(task, "成品已完成，保存最近成果入口失败：" + str(exc) + "；可按本批输出路径或批次 ID 查看")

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
            if any((candidate / archive_stage.PAYLOAD).is_dir() for candidate in candidates):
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

    def retry_inputs(self, state, plan, task):
        return state, task.get("export_signature")

    def retry_package(self, job_id, *, background=True):
        with self.guard, self.sessions.lock:
            task = self.task(job_id)
            if task.get("version") not in self.supported_versions:
                return self._older().retry_package(job_id, background=background)
            require(task["status"] == "package-failed", "这个批次不需要重试输出")
            state = self.sessions.load(task["session_id"])
            plan = load_json(self.task_path(job_id) / "plan-v3.json")
            state, expected = self.retry_inputs(state, plan, task)
            if not expected:
                return super().retry_package(job_id, background=background)
            require(content_signature(state, plan["scope"]) == expected, "图片位置、命名或映射已变化，请重新预览")
            require(state["session_id"] not in self.sessions.busy and path_key(state["root"]) not in self.running_roots, "任务正在执行")
            require(not undo_work_running(task), '本批正在恢复命名')
            self.sessions.verify(state)
            observed = dict(task)
            task.update(status="queued", stage="packaging", worker_pid=os.getpid(), export_signature=expected,
                        started_at=now())
            task_journal.claim_transition(self.task_path(job_id) / 'task.json', observed, task, durable_json)
            self.sessions.busy.add(state["session_id"])
            self.running_roots.add(path_key(state["root"]))
            def run():
                try:
                    with self.sessions.lock, self.sessions.lock_root(plan['root']), ExitStack() as leases:
                        current, expected = self.retry_inputs(self.sessions.load(task['session_id']), plan, task)
                        for archive in current['archive_roots']:
                            leases.enter_context(self.sessions.lock_root(archive))
                        require(content_signature(current, plan['scope']) == expected, '图片位置、命名或映射已变化，请重新预览')
                        self._package(plan, current, task)
                except Exception as exc:
                    task.update(status="package-failed", error=str(exc))
                    durable_json(self.task_path(job_id) / "task.json", task)
                finally:
                    self._release(plan)
            if background:
                threading.Thread(target=run, daemon=True).start()
            else:
                run()
            return self.task(job_id)

    def _inventory(self, folder, allowed_asins):
        folder = Path(folder).resolve()
        require(folder.is_dir(), "ASIN 图片目录不存在")
        found, occupied = {}, set()
        for path in sorted(folder.iterdir()):
            if path.is_dir():
                raise image_zip.InputError("ASIN 图片目录不能包含子文件夹：" + path.name)
            if path.suffix.lower() not in image_zip.PHOTO_EXT:
                continue
            require(path.resolve().parent == folder, "图片指向成品目录之外")
            match = re.fullmatch(r"([A-Za-z0-9]{10})\.(MAIN|PT0[1-8])\.(jpg|jpeg|png|bmp)", path.name, re.I)
            require(match is not None, "图片命名无效：" + path.name)
            require_image(path)
            asin, position, extension = match[1].upper(), match[2].upper(), match[3].lower()
            require(asin in allowed_asins, "图片不属于本批 ASIN：" + path.name)
            require((asin, position) not in occupied, "同一 ASIN 位置有重复图片：" + path.name)
            occupied.add((asin, position))
            found[path.name] = {"source": path.name, "target": f"{asin}.{position}.{extension}", "size": path.stat().st_size, "sha256": sha256(path)}
        require(found, "成品文件夹中没有可打包图片")
        return found

    def preview_output(self, job_id):
        with self.guard:
            task = self.task(job_id)
            folder = self._reviewed_images(task)
            current = self._inventory(folder, set(task["allowed_asins"]))
            old = task["generated_inventory"]
            changes = {"added": sorted(current.keys() - old.keys()), "removed": sorted(old.keys() - current.keys()),
                       "changed": sorted(k for k in current.keys() & old.keys() if current[k]["sha256"] != old[k]["sha256"])}
            archive_stage.split_entries(list(current.values()))
            value = {"preview_id": uuid.uuid4().hex, "task_id": job_id, "images_dir": str(folder),
                     "files": current, "changes": changes, "image_count": len(current)}
            durable_json(self.previews / (value["preview_id"] + "-output.json"), value)
            return value

    @staticmethod
    def _reviewed_images(task):
        require(task.get('images_dir'), '该批次没有 ASIN 图片文件夹')
        folder = Path(task['images_dir'])
        require(folder.parent == batch_delivery(task) and folder.resolve() == folder, '图片目录超出本批输出范围')
        return folder

    @staticmethod
    def _reviewed_destination(task, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '成品预览标识无效')
        folder = batch_delivery(task) / ('ZIP-' + preview_id[:12])
        require(folder.resolve() == folder, 'ZIP 输出超出本批范围')
        return folder

    def _recover_reviewed_output(self, task):
        preview_id = task.get('pack_preview_id')
        try:
            folder = self._reviewed_destination(task, preview_id)
            preview, stage = self._reviewed_stage(task, preview_id)
            packages = self._verified_published_zip(folder, stage)
            receipt = self.task_path(task['task_id']) / ('pack-' + preview_id + '.json')
            with task_journal.transaction(receipt):
                recorded = load_json(receipt) if receipt.is_file() else None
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
        except (OSError, ValueError, KeyError, TypeError) as exc:
            task.update(status='review-pack-failed', stage='done',
                        error='上次成品打包中断，请重新检查本批图片后打包；原图和旧成果保留：' + str(exc))
            return
        self._finish_reviewed_output(task, preview, folder, packages)
        return stage

    def _reviewed_stage(self, task, preview_id):
        require(isinstance(preview_id, str) and re.fullmatch(r'[0-9a-f]{32}', preview_id), '成品预览标识无效')
        preview = load_json(self.previews / (preview_id + '-output.json'))
        require(preview['task_id'] == task['task_id'] and preview['preview_id'] == preview_id, '成品预览与本批不一致')

        def source(row):
            images = self._reviewed_images(task)
            require(str(images) == preview['images_dir'], '成品目录已变化')
            path = images / row['source']
            require(path.resolve().parent == images, '成品图片超出目录')
            return path

        return preview, archive_stage.ArchiveStage(task['output_root'], 'reviewed-' + preview_id, task['product'],
                                                  list(preview['files'].values()), source)

    @staticmethod
    def _finish_reviewed_output(task, preview, folder, packages):
        task.update(status='packaged', stage='done', zip_output=str(folder),
                    zip_files=[str(folder / package['name']) for package in packages], packages=packages,
                    image_count=len(preview['files']))
        task.pop('error', None)

    def pack_output(self, preview_id, *, background=True):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "成品预览标识无效")
        with self.guard:
            preview = load_json(self.previews / (preview_id + "-output.json"))
            task = self.task(preview["task_id"])
            if task.get("pack_preview_id") == preview_id:
                return task
            require(task["status"] not in {"running", "queued"}, "本批正在执行")
            require(not undo_work_running(task), '本批正在恢复命名')
            observed = dict(task)
            images = self._reviewed_images(task)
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
                        pack_receipt_version=2, worker_pid=os.getpid(), started_at=now())
            journal = self.task_path(task['task_id']) / 'task.json'
            task_journal.claim_transition(journal, observed, task, durable_json)
            def run():
                try:
                    require(not folder.exists(), '本次 ZIP 输出目录已存在')
                    packages = stage.build()
                    require(self._reviewed_images(task) == images and self._inventory(images, set(task['allowed_asins'])) == current,
                            '打包期间成品图片变化，请重新检查')
                    require(self._reviewed_destination(task, preview_id) == folder, '本次 ZIP 输出目录已变化')
                    durable_json(self.task_path(task['task_id']) / ('pack-' + preview_id + '.json'), dict(preview, packages=packages))
                    stage.publish(folder)
                    self._finish_reviewed_output(task, preview, folder, packages)
                    self._schedule_zip_cleanup(task, stage)
                except Exception as exc:
                    task.update(status="review-pack-failed", stage="done", error=str(exc))
                finally:
                    durable_json(journal, task)
                if task['status'] == 'packaged':
                    self._resume_zip_cleanup(task, stage)
            if background:
                threading.Thread(target=run, daemon=True).start()
            else:
                run()
            return self.task(task["task_id"])

    @staticmethod
    def _discover_naming_undo(task, task_path):
        status = task.get('naming_undo_status')
        if status in {'undone', 'needs-recovery'} or (status == 'moving' and process_alive(task.get('naming_undo_worker_pid'))):
            return
        path = task_path.with_name('name-undo-v31.json')
        if path.is_file() and (status == 'moving' or load_json(path)['status'] in {'moving', 'undone', 'needs-recovery'}):
            task.update(naming_undo_status='needs-recovery', recovery_status='needs-recovery')
            durable_json(task_path, task)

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
                for root in load_json(record)['allowed_roots']:
                    leases.enter_context(self.sessions.lock_root(root))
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
        record = load_json(job / "organize-record.json")
        if task.get('naming_undo_status') == 'needs-recovery':
            return self._apply_naming_undo(task, state, record, load_json(job / 'name-undo-v31.json'), resume=True)
        if record["status"] in {"moving", "needs-recovery"}:
            return self._recover_scoped(task, state, record)
        require(record["status"] == "applied" and task.get("naming_undo_status") != "undone", "本批命名未执行或已撤销")
        require(state["last_job"] == job_id, "请先处理较新的命名批次")
        self.sessions.require_recovered_sources(self.sessions.allowed(state), excluding=job_id)
        self.sessions.verify(state)
        by_id = {row["id"]: row for row in state["files"]}
        entries = []
        for item in record["entries"]:
            row = by_id[item["id"]]
            current = Path(row["source_path"])
            target = current.with_name(Path(item["old"]).name)
            if str(current) != str(target):
                entries.append({"id": row["id"], "old": str(current), "new": str(target), "temporary": None,
                                **{k: row[k] for k in ("sha256", "size", "file_id")}})
        undo_record = {'entries': entries, 'allowed_roots': [str(p) for p in self.sessions.allowed(state)],
                       'status': 'prepared', 'job_id': job_id, 'session_id': state['session_id']}
        return self._apply_naming_undo(task, state, record, undo_record)

    def _apply_naming_undo(self, task, state, record, undo_record, *, resume=False):
        job_id = task['task_id']
        session_id = task['session_id']
        require(undo_record.get('job_id', job_id) == job_id and undo_record.get('session_id', session_id) == session_id,
                '命名撤销记录与本批不一致')
        require(record['status'] in {'applied', 'names-undone'}, '本批命名未执行')
        committed = job_id not in state['history']
        require(committed or state['last_job'] == job_id, '请先处理较新的命名批次')
        by_id = {row['id']: row for row in state['files']}
        for entry in undo_record['entries']:
            row = by_id.get(entry['id'])
            require(row and row['source_path'] == entry['new' if committed else 'old']
                    and all(row[key] == entry[key] for key in ('sha256', 'size', 'file_id')),
                    '命名撤销记录与当前图片不一致')

        job = self.task_path(job_id)
        path = job / 'name-undo-v31.json'
        journal = job / 'task.json'
        with task_journal.transaction(journal):
            require(load_json(journal) == task, '本批状态已变化，请刷新后重试')
            if not resume:
                durable_json(path, undo_record)
            task.update(naming_undo_status='moving', naming_undo_worker_pid=os.getpid())
            durable_json(journal, task)
        try:
            if not committed:
                transition(undo_record, path, 'new')
                for entry in undo_record['entries']:
                    by_id[entry['id']]['source_path'] = entry['new']
                state['revision'] += 1
                state['history'].remove(job_id)
                state['last_job'] = state['history'][-1] if state['history'] else None
                self.sessions.verify_recorded_files(state)
                self.sessions.persist(state)
                committed = True
            else:
                self.sessions.verify_recorded_files(state)
            undo_record.update(status='undone', undone_at=now())
            durable_json(path, undo_record)
            record['status'] = 'names-undone'
            durable_json(job / 'organize-record.json', record)
            self._finish_naming_undo(journal, 'undone')
        except Exception as exc:
            untouched = not resume and not committed and undo_record['status'] == 'prepared' and undo_record['entries']
            self._finish_naming_undo(journal, None if untouched else 'needs-recovery')
            raise image_zip.InputError('命名撤销未完成：' + str(exc) + '；成品保留') from exc
        return state

    @staticmethod
    def _finish_naming_undo(journal, status):
        with task_journal.transaction(journal):
            latest = load_json(journal)
            require(latest.get('naming_undo_worker_pid') == os.getpid(), '命名撤销状态已变化，请刷新后重试')
            latest.pop('naming_undo_worker_pid')
            if status:
                latest.update(naming_undo_status=status, recovery_status=status)
            else:
                latest.pop('naming_undo_status', None)
            durable_json(journal, latest)

    def _recover_scoped(self, task, state, record):
        job = self.task_path(task['task_id'])
        plan = load_json(job/'plan-v3.json')
        draft_before = plan.get('draft_before')
        journal = self._claim_undo_work(task)
        changes = {}
        try:
            try:
                transition(record,job/'organize-record.json','old')
                restored = copy.deepcopy(state)
                if draft_before is None:
                    before = {r['id']: r for r in plan['before']['files']}
                    covered = set(plan['processed_ids'])
                    restored['files'] = [copy.deepcopy(before[r['id']]) if r['id'] in covered else r for r in restored['files']]
                    restored['archive_roots'] = list(dict.fromkeys(restored['archive_roots']+plan['before']['archive_roots']))
                elif task['task_id'] in state['history']:
                    # Before the draft commit there is no imported layout to undo.
                    if state['revision'] == plan['revision'] + 1:
                        restored = copy.deepcopy(draft_before)
                        restored['revision'] = state['revision']
                        if 'last_output_job' in state:
                            restored['last_output_job'] = state['last_output_job']
                    else:
                        # A later edit owns the layout. Reconcile only the paths moved by this batch.
                        old_paths = {row['id']: row['old'] for row in record['entries']}
                        for row in restored['files']:
                            if row['id'] in old_paths:
                                row['source_path'] = old_paths[row['id']]
                restored['history'] = [uid for uid in restored['history'] if uid!=task['task_id']]
                restored['last_job'] = restored['history'][-1] if restored['history'] else None
                restored['revision'] += 1
                # New photos can remain in the folder until the interrupted batch is recovered.
                self.sessions.verify_recorded_files(restored)
                self.sessions.persist(restored)
            except Exception as exc:
                record.update(status='needs-recovery',undo_error=str(exc))
                durable_json(job/'organize-record.json',record)
                raise image_zip.InputError('本批恢复未完成：'+str(exc)) from exc
            record.update(status='undone',undone_at=now())
            durable_json(job/'organize-record.json',record)
            changes.update(status='undone', stage='undone', recovery_status='undone')
            return restored
        finally:
            self._finish_undo_work(journal, **changes)
