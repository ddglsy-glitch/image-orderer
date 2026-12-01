"""3.1 outputs: shared ASIN plan, inspectable copies, confirmed folder packaging."""
from __future__ import annotations

import copy
import os
import re
from contextlib import ExitStack
from functools import cached_property
from pathlib import Path

import archive_stage
import image_zip
import task_journal
from archive_stage import partial_file_identity
from image_validation import require_image
from image_zip import load_json, require, sha256
from output_mapping import (OUTPUT_PREVIEW_REVISION, require_current_output_preview,
                            validate_previous_mapping)
from pipeline_v3 import (Pipeline as LegacyPipeline, clear_undo_claim, package_order, transition,
                         undo_claim, undo_work_running)
from rename_files import durable_json, valid_name
from session_v3 import check_file, path_key, now, require_output_outside_sources
from session_v31 import content_signature


def copy_verified(source, destination, expected):
    from pipeline_v32 import copy_verified as copy_owned_image

    return copy_owned_image(source, destination, expected)


def naming_undo_entries(state, record):
    """Restore the batch's filenames wherever its photos are now registered."""
    require(not state.get('drop_recovery_warning'), state.get('drop_recovery_warning'))
    by_id = {row["id"]: row for row in state["files"]}
    entries = []
    for item in record["entries"]:
        old_name, new_name = Path(item["old"]).name, Path(item["new"]).name
        if old_name == new_name:
            continue  # A move to an archive without a rename has no filename to restore.
        row = by_id[item["id"]]
        current = Path(row["source_path"])
        require(current.name == new_name, f"图片已有后续改名，请先撤销较新批次：{current.name}")
        entries.append({"id": row["id"], "old": str(current), "new": str(current.with_name(old_name)),
                        "temporary": None, **{k: row[k] for k in ("sha256", "size", "file_id")}})
    return entries


def discover_naming_undo(pipeline, task, task_path, save):
    if task.get('undo_worker_lock') == 'naming':
        return reconcile_naming_undo(pipeline, task, task_path, save)
    status = task.get('naming_undo_status')
    if status in {'undone', 'needs-recovery'} or undo_work_running(task):
        return task
    path = task_path.with_name('name-undo-v31.json')
    if not path.is_file():
        return task
    recorded = load_json(path)['status']
    old_claim = task.get('version') == '3.1.0' and task.get('undo_worker_pid')
    if status == 'moving' or recorded in {'moving', 'undone', 'needs-recovery'} or old_claim and recorded == 'prepared':
        recovered = dict(task, naming_undo_status='needs-recovery', recovery_status='needs-recovery')
        return task_journal.compare_and_write(task_path, task, recovered, save)[1]
    return task


def reconcile_naming_undo(pipeline, observed, journal, save):
    with task_journal.worker_claim(journal, 'undo') as available:
        if not available:
            return observed
        task = load_json(journal)
        if task != observed:
            return task
        state = pipeline._committed_undo_state(task)
        path = journal.with_name('name-undo-v31.json')
        original = journal.with_name('organize-record.json')
        undo_record = load_json(path)
        record = load_json(original)
        committed = False
        if state is not None:
            try:
                _, committed, shared = validate_naming_undo(pipeline, task, state, record, undo_record)
                _verify_naming_undo_files(pipeline.sessions, state, shared)
            except (OSError, ValueError, KeyError, TypeError):
                committed = False
        replacement = dict(task)
        clear_undo_claim(replacement)
        status = 'undone' if committed else 'needs-recovery'
        replacement.update(naming_undo_status=status, recovery_status=status)
        if not committed:
            replacement['undo_recovery_pending'] = True
        with task_journal.transaction(journal):
            latest = load_json(journal)
            if latest != task:
                return latest
            if committed:
                complete_naming_undo(path, undo_record, original, record, save)
            save(journal, replacement)
            return replacement


def complete_naming_undo(path, undo_record, original, record, save):
    if undo_record['status'] != 'undone':
        undo_record.update(status='undone', undone_at=now())
        save(path, undo_record)
    if record['status'] != 'names-undone':
        record['status'] = 'names-undone'
        save(original, record)


def validate_naming_undo(pipeline, task, state, record, undo_record):
    job_id, session_id = task['task_id'], task['session_id']
    require(undo_record.get('job_id', job_id) == job_id and undo_record.get('session_id', session_id) == session_id,
            '命名撤销记录与本批不一致')
    require(record['status'] in {'applied', 'names-undone'}, '本批命名未执行')
    committed = job_id not in state['history']
    require(committed or pipeline._undo_is_in_order(state, job_id), '请先处理较新的命名批次')
    original = {row['id']: row for row in record['entries'] if Path(row['old']).name != Path(row['new']).name}
    entries = undo_record['entries']
    require(len(entries) == len(original) and {entry['id'] for entry in entries} == original.keys(),
            '命名撤销记录包含未确认的图片或缺少已确认的图片')
    by_id = {row['id']: row for row in state['files']}
    for entry in entries:
        row, prior = by_id.get(entry['id']), original[entry['id']]
        old, new = Path(entry['old']), Path(entry['new'])
        temporary = entry.get('temporary')
        require(row and row['source_path'] == entry['new' if committed else 'old']
                and all(row[key] == entry[key] == prior[key] for key in ('sha256', 'size', 'file_id'))
                and old.is_absolute() and new.is_absolute() and old.parent == new.parent
                and old.name == Path(prior['new']).name and new.name == Path(prior['old']).name
                and (not temporary or Path(temporary).parent == old.parent),
                '命名撤销记录与当前图片不一致')
    # Outside the draft directory an archived original grants one exact file.
    # Verify its original path against the parent batch, even after this undo moved it.
    previous_paths = {entry['id']: entry['old'] for entry in entries}
    anchor = {**state, 'files': [{**row, 'source_path': previous_paths.get(row['id'], row['source_path'])}
                                 for row in state['files']]}
    allowed = set(pipeline.sessions.allowed(anchor))
    registered = {Path(value).resolve() for value in undo_record['allowed_roots']}
    shared = {}
    for entry in entries:
        old, new = Path(entry['old']), Path(entry['new'])
        if old in allowed and old in registered and not any(old.parent.is_relative_to(base) for base in allowed):
            require(old.resolve() == old and new.resolve() == new, '归档撤销路径已变化')
            shared[old] = new
        else:
            require(any(old.parent.resolve().is_relative_to(root) for root in registered),
                    '命名撤销记录与当前图片不一致')
    require(registered and registered <= allowed | set(shared.values()), '命名撤销记录包含任务范围外的目录')
    pipeline.sessions.require_recovered_sources(allowed | set(shared.values()), excluding=job_id)
    return by_id, committed, shared


def _verify_naming_undo_files(sessions, state, shared):
    targets = set(shared.values())
    if not targets:
        sessions.verify_recorded_files(state)
        return
    ordinary = []
    for row in state['files']:
        path = Path(row['source_path'])
        if path in targets:
            check_file(row, [path])
        else:
            ordinary.append(row)
    sessions.verify_recorded_files({**state, 'files': ordinary})


def apply_naming_undo(pipeline, task, state, record, undo_record, save, *, resume=False):
    job_id = task['task_id']
    by_id, committed, shared = validate_naming_undo(pipeline, task, state, record, undo_record)
    job = pipeline.task_path(job_id)
    path = job / 'name-undo-v31.json'
    journal = job / 'task.json'
    with ExitStack() as leases, task_journal.worker_claim(journal, 'undo') as claimed:
        require(claimed, '本批正在恢复命名')
        for archive_path in sorted({*shared, *shared.values()}):
            leases.enter_context(pipeline.sessions.lock_root(archive_path))
        with task_journal.transaction(journal):
            require(load_json(journal) == task and not undo_work_running(task), '本批状态已变化，请刷新后重试')
            if not resume:
                undo_record['allowed_roots'] = list(dict.fromkeys([*undo_record['allowed_roots'], *map(str, shared.values())]))
                save(path, undo_record)
            replacement = undo_claim(task, state, 'naming', committed=committed)
            replacement.pop('undo_worker_pid', None)
            replacement.update(naming_undo_status='moving', naming_undo_worker_pid=os.getpid())
            save(journal, replacement)
        try:
            if not committed:
                transition(undo_record, path, 'new')
                for entry in undo_record['entries']:
                    by_id[entry['id']]['source_path'] = entry['new']
                state['revision'] += 1
                state['history'].remove(job_id)
                state['last_job'] = state['history'][-1] if state['history'] else None
                _verify_naming_undo_files(pipeline.sessions, state, shared)
                pipeline.sessions.persist(state)
                committed = True
            else:
                _verify_naming_undo_files(pipeline.sessions, state, shared)
            complete_naming_undo(path, undo_record, job / 'organize-record.json', record, save)
            finish_naming_undo(journal, 'undone', save)
        except Exception as exc:
            untouched = not resume and not committed and undo_record['status'] == 'prepared' and undo_record['entries']
            finish_naming_undo(journal, None if untouched else 'needs-recovery', save)
            raise image_zip.InputError('命名撤销未完成：' + str(exc) + '；成品保留') from exc
        return state


def finish_naming_undo(journal, status, save):
    with task_journal.transaction(journal):
        latest = load_json(journal)
        require(latest.get('naming_undo_worker_pid') == os.getpid() and latest.get('undo_worker_lock') == 'naming',
                '本批恢复状态已变化，请刷新后重试')
        clear_undo_claim(latest)
        if status:
            latest.update(naming_undo_status=status, recovery_status=status)
            if status == 'needs-recovery':
                latest['undo_recovery_pending'] = True
        else:
            latest.pop('naming_undo_status', None)
        save(journal, latest)


def committed_output_signature(job, state, plan, task, signature):
    job_id = task['task_id']
    require(job.name == job_id == plan['job_id'] and plan['session_id'] == state['session_id'] == task['session_id']
            and task['root'] == plan['root'] == state['root'] and job_id in state['history'],
            '本批没有可确认的整理结果，请重新预览')
    record = load_json(job / 'organize-record.json')
    require(record.get('status') == 'applied' and record.get('session_id') == plan['session_id']
            and record.get('root') == plan['root'], '本批没有可确认的整理结果，请重新预览')
    keys = ('id', 'old', 'new', 'file_id', 'size', 'sha256')
    require([{key: row[key] for key in keys} for row in record['entries']]
            == [{key: row[key] for key in keys} for row in plan['entries']],
            '本批整理记录与确认计划不一致，请重新预览')
    order = load_json(job / 'order-after-organize-v3.json')
    require(order.get('format') == 'glassbox-image-order' and order.get('kind') == 'confirmed'
            and order.get('task_id') == plan['session_id'] and order.get('source_root') == plan['root']
            and order.get('revision') == plan['revision'] + 1 and order.get('batch_snapshot', job_id) == job_id,
            '本批整理后的清单不匹配，请重新预览')
    before, paths = plan['before'], plan['desired']
    rows = [{**row, 'source_path': paths.get(row['id'], row['source_path'])} for row in before['files']]
    expected = signature({**before, 'files': rows})
    require(signature(order) == expected, '本批整理后的清单不匹配，请重新预览')
    return expected


def legacy_retry_signature(job, state, plan, task):
    return task.get('export_signature') or committed_output_signature(job, state, plan, task, content_signature)


class Pipeline(LegacyPipeline):
    version = "3.1.0"
    output_preview_revision = OUTPUT_PREVIEW_REVISION
    retry_mapping_guard = validate_previous_mapping
    layout_color_key = staticmethod(str)

    @cached_property
    def _output_pipeline(self):
        from pipeline_v32 import Pipeline as OutputPipeline

        pipeline = OutputPipeline(self.sessions)
        pipeline.guard = self.guard
        pipeline.reviewed_pack_jobs = self.reviewed_pack_jobs
        pipeline.running_roots = self.running_roots
        pipeline.organize_startup = self.organize_startup
        return pipeline

    def task(self, job_id):
        path = self.task_path(job_id) / "task.json"
        if path.is_file():
            task = load_json(path)
            ordinary_zip = task['status'] == 'packaged' and task.get('output_mode') == 'zip' and task.get('output_root')
            if ordinary_zip or task.get('pack_preview_id') or task.get('stage') == 'reviewed-packaging':
                return self._output_pipeline.task(job_id)
            if task.get('version') == '3.1.0':
                checked = discover_naming_undo(self, task, path, durable_json)
                if checked != task or checked.get('naming_undo_status') in {'moving', 'needs-recovery'}:
                    return checked
        return super().task(job_id)

    def _read_ordinary_completion(self, job, task):
        if task.get('output_root'):
            return self._output_pipeline._read_ordinary_completion(job, task)
        return super()._read_ordinary_completion(job, task)

    def _finish_ordinary_recovery(self, path, task):
        return self._output_pipeline._finish_ordinary_recovery(path, task)

    def prepare(self, session_id, action="package", *, output_root=None, mapping_sheet=None, **kwargs):
        require(action in {"organize", "package", "images"}, "未知输出方式")
        state = kwargs.get('approved_state') or self.sessions.load(session_id)
        root = None
        if action != "organize":
            selected = output_root or self.sessions.settings()["output_root"]
            require(selected, "请先选择输出目录")
            root = Path(selected).resolve()
            require(root.is_dir(), "输出目录不存在，请重新选择")
            require_output_outside_sources(root, state['root'], self.sessions.allowed(state))
        plan = self._prepare(session_id, "package" if action == "images" else action,
                             zip_split=archive_stage.split_entries if action == "package" else None, **kwargs)
        plan["tool_version"] = self.version
        plan["output_mode"] = "images" if action == "images" else "zip"
        if root:
            target = root / (state["product"] + "_" + plan["job_id"])
            valid_name(target.name)
            require(not target.exists(), "本批输出目录已存在，请重新预览")
            plan.update(output_root=str(root), delivery_root=str(target))
            if mapping_sheet is not None:
                plan['mapping_sheet'] = mapping_sheet
            validate_previous_mapping(self, plan, plan['before'])
            plan['output_preview_revision'] = self.output_preview_revision
        durable_json(self.previews / (plan["preview_id"] + ".json"), plan)
        return plan

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            if plan['action'] != 'organize' and not (self.task_path(plan['job_id']) / 'task.json').exists():
                require_current_output_preview(self, plan)
            return super().start(preview_id, background=background)

    def _execute_locked(self, plan, **kwargs):
        task = kwargs.get("task") or self.task(plan["job_id"])
        task["version"] = plan.get("tool_version", task["version"])
        durable_json(self.task_path(task["task_id"]) / "task.json", task)
        result = super()._execute_locked(plan, **kwargs)
        latest = self.task(plan["job_id"])
        if plan["action"] == "package" and latest["status"] == "organize-failed":
            record = load_json(self.task_path(plan["job_id"]) / "organize-record.json")
            if record["status"] == "applied":
                # Even if the first output-stage journal write failed, the
                # already committed organize phase must never be repeated.
                failed = dict(latest, status="package-failed", stage="packaging", recovery_status="applied")
                task_journal.compare_and_write(self.task_path(plan['job_id']) / 'task.json', latest, failed, durable_json)
        return result

    def _package(self, plan, state, task):
        if not plan.get("output_root"):
            return super()._package(plan, state, task)
        require_output_outside_sources(plan['output_root'], state['root'], self.sessions.allowed(state))
        job = self.task_path(task["task_id"])
        task.update(status="running", stage="packaging", output_mode=plan.get("output_mode", "zip"),
                    export_signature=content_signature(state), export_snapshot=copy.deepcopy(state),
                    output_root=plan["output_root"], delivery_root=plan["delivery_root"], failed_phase=None)
        task['ordinary_receipt_version'] = 1
        durable_json(job / "task.json", task)
        self.sessions.verify(state)
        require(sha256(plan["catalog_file"]) == plan["mapping_sha256"], "映射数据发生变化，请提供原版本后重试")
        order = package_order(state)
        common = image_zip.make_plan(state["root"], order, plan["mapping"])
        durable_json(job / "asin-output-plan.json", image_zip.delivery_plan(common))
        delivery = Path(plan["delivery_root"])
        require(delivery.resolve() == delivery and delivery.parent == Path(plan["output_root"]), "输出目录超出登记范围")
        image_stage = zip_stage = None

        def recheck_source():
            self._check_retry_product(state, plan, task)

        def publication():
            return self.sessions.verify_product_for_publication(recheck_source)

        if task["output_mode"] == "images":
            if not delivery.exists():
                delivery.mkdir()
            final = delivery / "ASIN图片"
            allowed_asins = {entry['target'].split('.')[0] for entry in common['entries']}
            if final.exists():
                inventory = self._inventory(final, allowed_asins)
                expected = {e["target"]: {k: e[k] for k in ("size", "sha256")} for e in common["entries"]}
                require({k: {f: v[f] for f in ("size", "sha256")} for k, v in inventory.items()} == expected,
                        "已有 ASIN 图片与本批计划不同，请保留检查结果并重新生成新批次")
                self._output_pipeline._record_ordinary_delivery(task, final, final, inventory=inventory)
            else:
                image_stage = self._output_pipeline._image_stage(task, common)
                try:
                    image_stage.build(copy_verified)
                    images = image_stage.payload / "ASIN图片"
                    image_stage.verify_delivery(images)
                    inventory = self._inventory(images, allowed_asins)
                    self._output_pipeline._record_ordinary_delivery(task, final, images, inventory=inventory)
                    require(final.resolve() == final and not final.is_symlink() and not final.exists(),
                            "本批图片输出目录已存在，不能覆盖")
                    with publication():
                        images.rename(final)
                except (OSError, ValueError) as exc:
                    try:
                        image_stage.discard()
                    except (OSError, ValueError) as cleanup:
                        raise image_zip.InputError(f'{exc}。暂存图片及目录已保留：{cleanup}') from exc
                    raise
            task.update(status="images-ready", stage="done", images_dir=str(final), image_count=len(inventory),
                        allowed_asins=sorted(allowed_asins),
                        generated_inventory=inventory)
        else:
            zip_stage = self._output_pipeline._ordinary_zip_stage(task, common)
            delivery, packages = self._ordinary_zip_delivery(task, delivery, zip_stage, publication=publication)
            task.update(status='packaged', stage='done', zip_output=str(delivery),
                        zip_files=[str(delivery / entry['name']) for entry in packages], packages=packages,
                        image_count=common['image_count'])
        task.pop("error", None)
        if zip_stage is not None:
            self._output_pipeline._schedule_zip_cleanup(task, zip_stage)
        durable_json(job / "task.json", task)
        if zip_stage is not None:
            self._output_pipeline._resume_zip_cleanup(task, zip_stage)
        if image_stage is not None:
            self._output_pipeline._resume_images_cleanup(task, image_stage)
        latest = self.sessions.load(state["session_id"])
        latest["last_output_job"] = task["task_id"]
        try:
            self.sessions.persist(latest)
        except OSError as exc:
            warning = "成品已完成，保存最近成果入口失败：" + str(exc) + "；可按本批输出路径或批次 ID 查看"
            task_journal.compare_and_write(job / 'task.json', task, dict(task, warning=warning), durable_json)

    def _ordinary_zip_delivery(self, task, delivery, stage, *, publication):
        verify = self._output_pipeline._verified_published_zip
        common = self.task_path(task['task_id']) / 'asin-output-plan.json'
        receipt_path = common.with_name('ordinary-zip-receipt.json')
        if receipt_path.exists() or receipt_path.is_symlink():
            receipt = self._output_pipeline._ordinary_receipt(task, common, 'zip')
            recorded = Path(receipt['delivery'])
            require(recorded in {delivery, delivery / 'ZIP-恢复'}, 'ZIP 回执指向未登记的交付目录')
            candidate = recorded if recorded.exists() or recorded.is_symlink() else stage.payload
            packages = verify(candidate, stage)
            require(receipt['directory_id'] == partial_file_identity(candidate.lstat())
                    and receipt['packages'] == packages, '现有 ZIP 与原交付回执不同，已保留')
            if candidate == stage.payload:
                stage.publish(recorded, publication=publication)
            return recorded, packages
        packages = None
        if delivery.exists():
            require(delivery.is_dir(), '已存在的输出位置不是目录，原内容已保留：' + str(delivery))
            recovery = delivery / 'ZIP-恢复'
            if recovery.exists() or recovery.is_symlink():
                delivery, packages = recovery, verify(recovery, stage)
            else:
                try:
                    packages = verify(delivery, stage)
                except PermissionError:
                    # A read/share lock is not evidence that the existing ZIP
                    # belongs to a different publication.
                    raise
                except (OSError, ValueError):
                    # Preserve old ZIPs and partials in place, and publish into a separate child.
                    delivery = recovery
        publish = packages is None
        if publish:
            packages = stage.build()
        self._output_pipeline._record_ordinary_delivery(task, delivery, stage.payload if publish else delivery, packages=packages)
        if publish:
            stage.publish(delivery, publication=publication)
        return delivery, packages

    def retry_package(self, job_id, *, background=True):
        with self.guard, self.sessions.lock:
            version = self._require_legacy_ordinary_task(job_id, '3.0.0', self.version)
            if version == '3.0.0':
                return super().retry_package(job_id, background=background)
            task = self.task(job_id)
            if task['status'] in {'packaged', 'images-ready'} and task.get('ordinary_output_recovered'):
                return task
            require(task["status"] == "package-failed", "这个批次不需要重试输出")
            require(not undo_work_running(task), '本批正在恢复命名')
            state = self.sessions.load(task["session_id"])
            job = self.task_path(job_id)
            plan = load_json(job / "plan-v3.json")
            expected = legacy_retry_signature(job, state, plan, task)
            require(content_signature(state) == expected, "图片位置、命名或映射已变化，请重新预览")
            require(state["session_id"] not in self.sessions.busy and path_key(state["root"]) not in self.running_roots, "任务正在执行")
            self.sessions.verify(state)
            observed = dict(task)
            task.update(status="queued", stage="packaging", worker_pid=os.getpid(), started_at=now(),
                        export_signature=expected)
            def run():
                try:
                    with self.sessions.lock, self.sessions.lock_session(state['session_id']):
                        current = self.sessions.load(state['session_id'])
                        require(content_signature(current) == task['export_signature'],
                                '图片位置、命名或映射已变化，请重新预览')
                        self._check_retry_product(current, plan, task)
                        self._package(plan, current, task)
                except Exception as exc:
                    task.update(status="package-failed", error=str(exc))
                    durable_json(self.task_path(job_id) / "task.json", task)
                finally:
                    self._release(plan)
            return self._start_retry_worker(plan, task, observed, run, background=background)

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
        return self._output_pipeline.preview_output(job_id)

    def pack_output(self, preview_id, *, background=True):
        return self._output_pipeline.pack_output(preview_id, background=background)

    def undo(self, job_id):
        """Best-effort filename undo; never move archives or remove outputs."""
        with self.guard, self.sessions.lock, ExitStack() as leases:
            version = self._require_legacy_ordinary_task(job_id, '3.0.0', self.version)
            if version == '3.0.0':
                return super().undo(job_id)
            task = self.task(job_id)
            leases.enter_context(self.sessions.lock_session(task['session_id']))
            task = self.task(job_id)
            require(task["status"] not in {"running", "queued"}, "本批正在执行")
            require(not undo_work_running(task), '本批正在恢复命名')
            state = self.sessions.load(task["session_id"])
            require(state["session_id"] not in self.sessions.busy and path_key(state["root"]) not in self.running_roots, "目录正在执行")
            job = self.task_path(job_id)
            record = load_json(job / "organize-record.json")
            allowed = self.sessions.allowed(state)
            for root in allowed:
                leases.enter_context(self.sessions.lock_root(root))
            if task.get('naming_undo_status') == 'needs-recovery':
                saved = load_json(job / 'name-undo-v31.json')
                return apply_naming_undo(self, task, state, record, saved, durable_json, resume=True)
            if record["status"] in {"moving", "needs-recovery"}:
                return self._restore_organize(job_id, version=self.version)
            require(record["status"] == "applied" and task.get("naming_undo_status") != "undone", "本批命名未执行或已撤销")
            require(self._undo_is_in_order(state, job_id), "请先处理较新的命名批次")
            self.sessions.require_recovered_sources(allowed, excluding=job_id)
            self.sessions.verify_recorded_files(state)
            undo_record = {'entries': naming_undo_entries(state, record), 'allowed_roots': [str(p) for p in allowed],
                           'status': 'prepared', 'job_id': job_id, 'session_id': state['session_id']}
            return apply_naming_undo(self, task, state, record, undo_record, durable_json)
