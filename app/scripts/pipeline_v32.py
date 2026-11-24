"""3.2 outputs: shared ASIN plan, inspectable copies, confirmed folder packaging."""
from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import threading
import uuid
import zipfile
from pathlib import Path

import image_zip
from image_validation import require_image
from image_zip import load_json, require, sha256
from pipeline_v3 import Pipeline as LegacyPipeline, transition, process_alive
from pipeline_v31 import Pipeline as OldPipeline
from plan_v32 import prepare as prepare_scoped, package_order
import scope_v32 as scopes
from rename_files import durable_json, valid_name
from session_v3 import path_key, now
from scope_v32 import signature as content_signature


def copy_verified(source, destination, expected):
    destination = Path(destination)
    require(not destination.exists(), "输出名称已存在：" + destination.name)
    temporary = destination.with_name(destination.name + ".partial")
    require(not temporary.exists(), "输出临时名称已存在")
    try:
        digest, size = hashlib.sha256(), 0
        with Path(source).open("rb") as src, temporary.open("xb") as out:
            while chunk := src.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        require(digest.hexdigest() == expected["sha256"] and size == expected["size"], "复制期间图片发生变化")
        require(sha256(temporary) == expected["sha256"], "成品内容校验失败")
        temporary.rename(destination)
    finally:
        temporary.unlink(missing_ok=True)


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
                task.update(status="review-pack-failed", stage="done", error="上次成品打包中断，请重新检查本批图片后打包；原图和旧成果保留")
                durable_json(path, task)
                return task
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
            self.sessions.verify(state)
            if plan.get('catalog_file'):
                require(sha256(plan['catalog_file'])==plan['mapping_sha256'],'映射文件在预览后已变化，请重新预览')
            confirmed = self.sessions.export(plan['before'],confirmed=True)
            job.mkdir(exist_ok=True)
            task = {'task_id':plan['job_id'],'version':self.version,'session_id':state['session_id'],'root':state['root'],
                    'created_at':now(),'status':'queued','stage':'organizing','action':plan['action'],'product':state['product'],
                    'catalog_version':state['catalog_version'],'output':str(job),'record':str(job/'organize-record.json'),
                    'zip_files':[],'worker_pid':os.getpid(),'scope':plan['scope'],
                    'handled_colors':plan['handled_colors'],'untouched_colors':plan['untouched_colors']}
            # Publish the queued job only after its immutable inputs are durable.
            durable_json(job/'plan-v3.json',plan)
            durable_json(job/'input-order-v3.json',confirmed)
            durable_json(job/'task.json',task)
            self.sessions.busy.add(state['session_id']);self.running_roots.add(path_key(state['root']))
            if background:
                threading.Thread(target=self._execute,args=(plan,),daemon=True).start()
            else:
                self._execute(plan)
            return self.task(plan['job_id'])

    def _execute_locked(self, plan, **kwargs):
        result = super()._execute_locked(plan, **kwargs)
        latest = self.task(plan["job_id"])
        if plan["action"] == "package" and latest["status"] == "organize-failed":
            record = load_json(self.task_path(plan["job_id"]) / "organize-record.json")
            if record["status"] == "applied":
                # Even if the first output-stage journal write failed, the
                # already committed organize phase must never be repeated.
                snapshot = load_json(self.task_path(plan["job_id"]) / "order-after-organize-v3.json")
                latest.update(status="package-failed", stage="packaging", export_signature=content_signature(snapshot, plan["scope"]))
                durable_json(self.task_path(plan["job_id"]) / "task.json", latest)
        latest = self.task(plan["job_id"])
        latest.update(selected_images=sum(r["position"] is not None for r in plan["before"]["files"] if r["id"] in plan["processed_ids"]),
                      extra_images=sum(r["position"] is None for r in plan["before"]["files"] if r["id"] in plan["processed_ids"]))
        durable_json(self.task_path(plan["job_id"]) / "task.json", latest)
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
        delivery = Path(plan["delivery_root"])
        require(delivery.resolve().parent == Path(plan["output_root"]).resolve(), "输出目录超出登记范围")
        if not delivery.exists():
            delivery.mkdir()
        if task["output_mode"] == "images":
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
            internal, report = image_zip.build(state["root"], order, plan["mapping"], job / "packages", selected_files=selected_files)
            published = []
            try:
                for i, entry in enumerate(report["packages"], 1):
                    destination = delivery / f"{state['product']}_ASIN_{i:02d}.zip"
                    if destination.exists():
                        require(destination.is_file() and destination.stat().st_size == entry["bytes"] and sha256(destination) == entry["sha256"], "已有 ZIP 与本批输出不同，不能覆盖")
                    else:
                        copy_verified(internal / entry["name"], destination, {"sha256": entry["sha256"], "size": entry["bytes"]})
                        published.append(destination)
            except Exception:
                for path in published:
                    path.unlink(missing_ok=True)
                raise
            task.update(status="packaged", stage="done", zip_output=str(delivery), zip_files=[str(delivery / f"{state['product']}_ASIN_{i:02d}.zip") for i in range(1, len(report["packages"])+1)],
                        packages=report["packages"], image_count=report["image_count"])
        task.pop("error", None)
        durable_json(job / "task.json", task)
        latest = self.sessions.load(state["session_id"])
        latest["last_output_job"] = task["task_id"]
        try:
            self.sessions.persist(latest)
        except OSError as exc:
            task["warning"] = "成品已完成，保存最近成果入口失败：" + str(exc) + "；可按本批输出路径或批次 ID 查看"
            durable_json(job / "task.json", task)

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
            self.sessions.verify(state)
            self.sessions.busy.add(state["session_id"])
            self.running_roots.add(path_key(state["root"]))
            task.update(status="queued", stage="packaging", worker_pid=os.getpid(), export_signature=expected,
                        started_at=now())
            durable_json(self.task_path(job_id) / "task.json", task)
            def run():
                try:
                    self._package(plan, state, task)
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
            require(task.get("images_dir"), "该批次没有 ASIN 图片文件夹")
            folder = Path(task["images_dir"]).resolve()
            require(Path(task["delivery_root"]).resolve().parent == Path(task["output_root"]).resolve(), "输出批次超出登记目录")
            require(folder.parent == Path(task["delivery_root"]).resolve(), "图片目录超出本批输出范围")
            current = self._inventory(folder, set(task["allowed_asins"]))
            old = task["generated_inventory"]
            changes = {"added": sorted(current.keys() - old.keys()), "removed": sorted(old.keys() - current.keys()),
                       "changed": sorted(k for k in current.keys() & old.keys() if current[k]["sha256"] != old[k]["sha256"])}
            image_zip.split_entries(list(current.values()))
            value = {"preview_id": uuid.uuid4().hex, "task_id": job_id, "images_dir": str(folder),
                     "files": current, "changes": changes, "image_count": len(current)}
            durable_json(self.previews / (value["preview_id"] + "-output.json"), value)
            return value

    def pack_output(self, preview_id, *, background=True):
        require(isinstance(preview_id, str) and re.fullmatch(r"[0-9a-f]{32}", preview_id), "成品预览标识无效")
        with self.guard:
            preview = load_json(self.previews / (preview_id + "-output.json"))
            task = self.task(preview["task_id"])
            if task.get("pack_preview_id") == preview_id:
                return task
            require(task["status"] not in {"running", "queued"}, "本批正在执行")
            current = self._inventory(task["images_dir"], set(task["allowed_asins"]))
            require(current == preview["files"], "成品在预览后发生变化，请重新检查并确认")
            task.update(status="running", stage="reviewed-packaging", pack_preview_id=preview_id, worker_pid=os.getpid(),
                        started_at=now())
            durable_json(self.task_path(task["task_id"]) / "task.json", task)
            def run():
                written = []
                folder = Path(task["delivery_root"]) / ("ZIP-" + preview_id[:12])
                try:
                    require(not folder.exists(), "本次 ZIP 输出目录已存在")
                    folder.mkdir()
                    for index, entries in enumerate(image_zip.split_entries(list(current.values())), 1):
                        target = folder / f"{task['product']}_ASIN_{index:02d}.zip"
                        temporary = target.with_suffix(".zip.partial")
                        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
                            for row in entries:
                                source = Path(task["images_dir"]) / row["source"]
                                require(source.resolve().parent == Path(task["images_dir"]).resolve(), "成品图片超出目录")
                                with source.open("rb") as src, archive.open(row["target"], "w") as out:
                                    digest, size = hashlib.sha256(), 0
                                    while chunk := src.read(1024 * 1024):
                                        digest.update(chunk); size += len(chunk); out.write(chunk)
                                require(digest.hexdigest() == row["sha256"] and size == row["size"], "打包期间成品图片变化，请重新检查")
                        require(temporary.stat().st_size < image_zip.MAX_BYTES, "ZIP 超过容量上限")
                        with zipfile.ZipFile(temporary) as archive:
                            require(archive.namelist() == [row["target"] for row in entries], "ZIP 条目校验失败")
                            for row in entries:
                                with archive.open(row["target"]) as stream:
                                    require(hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"], "ZIP 图片校验失败")
                        temporary.rename(target)
                        written.append(target)
                    durable_json(self.task_path(task["task_id"]) / ("pack-" + preview_id + ".json"), preview)
                    task.update(status="packaged", stage="done", zip_output=str(folder), zip_files=[str(p) for p in written], image_count=len(current))
                    task.pop("error", None)
                except Exception as exc:
                    for path in written:
                        path.unlink(missing_ok=True)
                    if folder.exists():
                        for path in folder.glob("*.partial"):
                            path.unlink(missing_ok=True)
                    task.update(status="review-pack-failed", stage="done", error=str(exc))
                finally:
                    durable_json(self.task_path(task["task_id"]) / "task.json", task)
            if background:
                threading.Thread(target=run, daemon=True).start()
            else:
                run()
            return self.task(task["task_id"])

    def undo(self, job_id):
        """Best-effort filename undo; never move archives or remove outputs."""
        with self.guard, self.sessions.lock:
            task = self.task(job_id)
            if task.get("version") not in self.supported_versions:
                return self._older().undo(job_id)
            require(task["status"] not in {"running", "queued"}, "本批正在执行")
            state = self.sessions.load(task["session_id"])
            require(state["session_id"] not in self.sessions.busy and path_key(state["root"]) not in self.running_roots, "目录正在执行")
            record = load_json(self.task_path(job_id) / "organize-record.json")
            if record["status"] in {"moving", "needs-recovery"}:
                return self._recover_scoped(task, state, record)
            require(record["status"] == "applied" and task.get("naming_undo_status") != "undone", "本批命名未执行或已撤销")
            require(state["last_job"] == job_id, "请先处理较新的命名批次")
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
            undo_record = {"entries": entries, "allowed_roots": [str(p) for p in self.sessions.allowed(state)], "status": "prepared"}
            path = self.task_path(job_id) / "name-undo-v31.json"
            previous = copy.deepcopy(state)
            try:
                durable_json(path, undo_record)
                transition(undo_record, path, "new")
                for item in entries:
                    by_id[item["id"]]["source_path"] = item["new"]
                state["revision"] += 1
                state["history"] = [uid for uid in state["history"] if uid != job_id]
                state["last_job"] = state["history"][-1] if state["history"] else None
                self.sessions.verify(state)
                self.sessions.persist(state)
            except Exception as exc:
                try:
                    transition(undo_record, path, "old")
                except Exception:
                    pass
                raise image_zip.InputError("命名撤销未完成：" + str(exc) + "；可以重新读取目录后手动处理，成品保留") from exc
            undo_record.update(status="undone", undone_at=now())
            durable_json(path, undo_record)
            record["status"] = "names-undone"
            durable_json(self.task_path(job_id) / "organize-record.json", record)
            task["naming_undo_status"] = "undone"
            durable_json(self.task_path(job_id) / "task.json", task)
            return state

    def _recover_scoped(self, task, state, record):
        job = self.task_path(task['task_id'])
        plan = load_json(job/'plan-v3.json')
        before = {r['id']:r for r in plan['before']['files']}
        covered = set(plan['processed_ids'])
        try:
            transition(record,job/'organize-record.json','old')
            restored = copy.deepcopy(state)
            restored['files'] = [copy.deepcopy(before[r['id']]) if r['id'] in covered else r for r in restored['files']]
            restored['archive_roots'] = list(dict.fromkeys(restored['archive_roots']+plan['before']['archive_roots']))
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
        task.update(status='undone',stage='undone',recovery_status='undone')
        durable_json(job/'task.json',task)
        return restored
