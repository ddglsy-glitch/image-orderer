"""Project-local entry point for catalog updates, marking, rename history and ZIP output."""
from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import catalog_data
import image_zip
import rename_files
from root_journal import transaction as source_transaction
from image_zip import InputError, load_json, require, sha256, write_json
from task_journal import compare_and_write, transaction as task_transaction, worker_active, worker_claim

from project_paths import DEFAULT_WORKSPACE, LOCAL_DIRECTORY


def new_task(workspace, root, order=None):
    job = Path(workspace) / "tasks" / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    job.mkdir(parents=True, exist_ok=False)
    task = {"task_id": job.name, "created_at": datetime.now(timezone.utc).isoformat(), "root": str(Path(root).resolve()),
            "status": "prepared", "catalog_version": (order or {}).get("catalog_version"),
            "product": (order or {}).get("product"), "output": str(job)}
    write_json(job / "task.json", task)
    return job, task


def pinned_catalog(workspace, order, *, optional=False):
    version = order.get("catalog_version")
    if version:
        require(isinstance(version, str) and len(version) == 16 and all(c in "0123456789abcdef" for c in version), "无效的目录版本")
        path = Path(workspace) / "catalogs" / version / "catalog.json"
        if optional and not path.exists():
            return None, None, None
        require(path.is_file(), "排序单使用的历史商品数据找不到，请提供对应目录或明确的新映射")
    else:
        if optional and not (Path(workspace) / "catalog-current.json").exists():
            return None, None, None
        _, path = catalog_data.current_catalog(workspace)
    data, digest = image_zip.read_verified_input(path, load_json)
    require(data.get("version") == path.parent.name, "商品数据与启用的版本记录不一致")
    return data, path, digest


def legacy_package_product(workspace, order, requested, catalog=None):
    bound = order.get("product")
    require(bound is None or isinstance(bound, str), "确认清单的款号无效")
    bound = bound.strip() if bound else None
    if requested is not None:
        requested = requested.strip()
        require(requested, "请输入款号或 seller SKU")
    if catalog is None and bound and requested and bound != requested:
        try:
            catalog, _, _ = pinned_catalog(workspace, order)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if catalog is not None:
        bound = catalog_data.resolve_product(catalog, bound) if bound else None
        requested = catalog_data.resolve_product(catalog, requested) if requested else None
    require(not bound or not requested or bound == requested, "指定款号与确认清单不同，请重新核对清单")
    return bound or requested


def require_executable_order(workspace, path, order):
    require(isinstance(order, dict), '清单必须是一个 JSON 对象')
    message = '这是批次整理后的记录快照，不能执行。请从草稿重新预览并导出确认清单'
    require('batch_snapshot' not in order, message)
    if 'operation' in order or 'action' in order or order.get('kind') != 'confirmed':
        return
    require(not path or Path(path).name.casefold() != 'order-after-organize-v3.json', message)
    if not order.get('task_id') or not order.get('exported_at'):
        return
    # Before snapshots had a marker, a copied snapshot was identical to the saved batch record.
    for snapshot in (Path(workspace) / 'tasks').glob('v3-*/order-after-organize-v3.json'):
        try:
            saved = load_json(snapshot)
        except (OSError, ValueError):
            continue
        require(saved != order, message)


def v3_context(workspace, args):
    from session_v3 import Sessions, path_key
    from pipeline_v3 import Pipeline
    sessions = Sessions(workspace)
    order = load_json(args.order) if args.order else None
    if order:
        require_executable_order(workspace, args.order, order)
        require(order.get("format_version") == 3 and order.get("kind") == "confirmed",
                "执行入口需要已确认的第 3 版清单；草稿请先预览确认")
        sid = order.get("task_id")
        if sid and sessions.file(sid).is_file():
            state = sessions.load(sid)
            require(path_key(state["root"]) == path_key(order["source_root"]), "清单与任务目录不一致")
            require(state["revision"] == order["revision"], "导出之后任务已有变化，请重新确认并导出")
        else:
            state = sessions.open_root(order["source_root"])
        old_paths = {f["id"]: path_key(f["source_path"]) for f in order["files"]}
        state = sessions.import_order(state["session_id"], order)
        # Advanced targets reference export IDs; remap by the verified source path.
        current_ids = {path_key(f["source_path"]): f["id"] for f in state["files"]}
        targets = [{"id": current_ids[old_paths[t["id"]]], "name": t["name"]} for t in order.get("rename_targets", [])]
    else:
        require(args.session, "需要 --session 任务 ID 或 --order 第 3 版确认清单")
        state = sessions.load(args.session)
        targets = None
    action = "organize" if args.only_organize else (order or {}).get("action", "package")
    operation = (order or {}).get("operation", "organize")
    return sessions, Pipeline(sessions), state, action, operation, targets


def undo_rename_record(path):
    path = Path(path).resolve()
    result = rename_files.undo(path)
    task_path = path.parent / "task.json"
    if task_path.exists():
        with task_transaction(task_path):
            task = load_json(task_path)
            restored = str(task_path.parent / "order-restored.json")
            if task.get("status") != "undone" or task.get("restored_order") != restored:
                task.update(status="undone", restored_order=restored)
                rename_files.durable_json(task_path, task)
    return {"status": result["status"], "record": str(path)}


def refresh_legacy_package_task(path, task):
    confirmed = 'package_confirmation' in task or (path.parent / 'packages').is_dir()
    if task.get('status') not in {'prepared', 'package-failed'} or not confirmed:
        return task
    with source_transaction(task['root'], required=False) as claimed:
        if not claimed or ('package_confirmation' in task and worker_active(path, 'legacy-package')):
            return task
        try:
            recovered = image_zip.recover_legacy_package(path.parent, task)
        except PermissionError:
            return task
        if recovered is None:
            if task['status'] != 'prepared':
                return task
            interrupted = dict(task, status='package-failed', error='上次打包中断或成果无法核验，请重新打包。已有文件已保留')
            return compare_and_write(path, task, interrupted, rename_files.durable_json)[1]
        folder, report, order = recovered
        updated = dict(task, status='packaged', zip_output=str(folder), packages=report['packages'],
                       order=str(path.with_name('input-order.json')), rename_record=order.get('rename_record'))
        updated.pop('error', None)
        return compare_and_write(path, task, updated, rename_files.durable_json)[1]


def refresh_legacy_task(path, task):
    record_path = path.with_name("rename-record.json")
    if not record_path.is_file():
        return refresh_legacy_package_task(path, task)
    record = load_json(record_path)
    require(record.get("format") == "glassbox-rename-record" and record.get("format_version") == 1,
            "批次的旧改名记录无效")
    root = Path(record["root"]).resolve()
    require(root == Path(task["root"]).resolve(), "批次和旧改名记录的目录不一致")
    with source_transaction(root, required=False) as claimed:
        if not claimed:
            return task
        record = load_json(record_path)
        status = record["status"]
        refreshed = dict(task, rename_record=str(record_path))
        if status == "undone":
            undo_rename_record(record_path)
            return load_json(path)
        if status == "applied":
            refreshed.update(status="renamed", recovery_status="applied")
            refreshed.pop("error", None)
            try:
                rename_files.finish_applied_order(record_path, record)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                refreshed.pop("order", None)
                return dict(refreshed, handoff_warning=f"文件已改名，后续清单暂时无法恢复：{exc}")
            refreshed["order"] = str(path.with_name("order-after-rename.json"))
        elif status in {"moving", "needs-recovery", "undoing"}:
            refreshed.update(status="rename-failed", recovery_status="needs-recovery",
                             error="上次改名中断，请按本批记录撤销并恢复原文件名")
        elif status in {"prepared", "rolled-back"}:
            refreshed.update(status="rename-failed", recovery_status=status)
            refreshed.setdefault("error", "本批未完成，请重新预览后执行")
        else:
            return task
        return compare_and_write(path, task, refreshed, rename_files.durable_json)[1] if refreshed != task else task


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["catalog", "page", "check", "rename", "undo", "package", "status", "serve", "preview", "run", "retry", "export"])
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    parser.add_argument("--source")
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--sheet")
    parser.add_argument("--sku-column", type=int, help="Zero-based SKU column for incremental catalog imports")
    parser.add_argument("--asin-column", type=int, help="Zero-based child ASIN column for incremental catalog imports")
    parser.add_argument("--output")
    parser.add_argument("--root")
    parser.add_argument("--order")
    parser.add_argument("--sku")
    parser.add_argument("--mapping")
    parser.add_argument("--slots")
    parser.add_argument("--mode", choices=["full", "aux"], default="full")
    parser.add_argument("--record")
    parser.add_argument("--session")
    parser.add_argument("--task")
    parser.add_argument("--only-organize", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--runtime")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve()
    try:
        require(args.command == "catalog" or all(value is None for value in (args.sheet, args.sku_column, args.asin_column)),
                "这些报告字段选项仅用于 catalog --incremental")
        if args.command == "serve":
            from local_app_v3 import serve
            serve(workspace, port=args.port, runtime=args.runtime)
            return 0
        elif args.command in {"preview", "run"}:
            sessions, pipeline, state, action, operation, targets = v3_context(workspace, args)
            mapping = image_zip.read_mapping(args.mapping, args.sku or state["product"]) if args.mapping else None
            plan = pipeline.prepare(state["session_id"], action, operation=operation, targets=targets,
                                    mapping_override=mapping, mapping_path=args.mapping)
            result = pipeline.start(plan["preview_id"], background=False) if args.command == "run" else plan
            if args.command == "run" and result["status"].endswith("failed"):
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 2
        elif args.command == "retry":
            from session_v3 import Sessions
            from pipeline_v3 import Pipeline
            require(args.task, "retry 需要 --task 批次 ID")
            result = Pipeline(Sessions(workspace)).retry_package(args.task, background=False)
            if result["status"].endswith("failed"):
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 2
        elif args.command == "export":
            from session_v3 import Sessions
            require(args.session and args.output, "export 需要 --session 任务 ID 和 --output 路径")
            sessions = Sessions(workspace)
            write_json(args.output, sessions.export(sessions.load(args.session)))
            result = {"status": "passed", "order": str(Path(args.output).resolve())}
        elif args.command == "catalog":
            require(args.source, "catalog 需要 --source 商品报告路径")
            data, directory, changes = catalog_data.update_catalog(
                args.source, workspace, incremental=args.incremental, sheet=args.sheet,
                sku_column=args.sku_column, asin_column=args.asin_column, return_changes=True)
            result = {"status": "passed", "version": data["version"], "output": str(directory), "records": len(data["records"]),
                      "products": len(data["products"]), "issues": len(data["issues"]),
                      "changes": {key: len(rows) for key, rows in changes.items()}}
            if args.incremental:
                result["selection"] = data["source"]["selection"]
        elif args.command == "page":
            data, _ = catalog_data.current_catalog(workspace)
            template = Path(__file__).resolve().parent.parent / "assets/image-orderer-v2.html"
            output = Path(args.output) if args.output else LOCAL_DIRECTORY / "legacy-page.html"
            catalog_data.publish_page(template, output, data)
            result = {"status": "passed", "page": str(output.resolve()), "catalog_version": data["version"], "sha256": sha256(output)}
        elif args.command == "undo":
            if args.task or args.record and load_json(args.record).get("format_version") == 3:
                from session_v3 import Sessions
                from pipeline_v3 import Pipeline
                job_id = args.task or Path(args.record).parent.name
                state = Pipeline(Sessions(workspace)).undo(job_id)
                print(json.dumps({"status": "undone", "session_id": state["session_id"], "root": state["root"]}, ensure_ascii=False, indent=2))
                return 0
            require(args.record, "undo 需要 --record 本次改名记录路径")
            result = undo_rename_record(args.record)
        elif args.command == "status":
            tasks = sorted((workspace / "tasks").glob("*/task.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
            current = load_json(workspace / "catalog-current.json") if (workspace / "catalog-current.json").exists() else None
            from session_v3 import Sessions
            result = {"catalog": current, "recent_tasks": [refresh_legacy_task(p, load_json(p)) for p in tasks],
                      "recent_sessions": Sessions(workspace).recent()}
        else:
            require(args.root and args.order, "需要 --root 原图目录和 --order 已确认清单")
            order, order_sha256 = image_zip.read_verified_input(args.order, load_json)
            require(order.get("format_version") != 3, "第 3 版清单请使用 run / preview；目录已记录，无需 --root")
            if args.command in {"check", "rename"}:
                _, entries = rename_files.check_plan(args.root, order)
                if args.command == "check":
                    result = {"status": "passed", "renames": entries, "unchanged_images": len(order["files"]) - len(entries)}
                else:
                    job, task = new_task(workspace, args.root, order)
                    task["input_order_sha256"] = order_sha256
                    try:
                        record, _ = rename_files.apply_plan(args.root, order, job)
                        task.update(status="renamed", rename_record=str(record), order=str(job / "order-after-rename.json"))
                        result = task
                    except Exception as exc:
                        task.update(status="rename-failed", error=str(exc), rename_record=str(job / "rename-record.json"))
                        raise
                    finally:
                        with task_transaction(job / "task.json"):
                            rename_files.durable_json(job / "task.json", task)
            else:
                require(order.get("operation") != "rename-only", "高级改名清单不能直接作为图片位置排序单，请先标记图片位置")
                if args.mapping:
                    product = legacy_package_product(workspace, order, args.sku)
                    colors = [group['label'] for group in order.get('groups', [])
                              if isinstance(group, dict) and group.get('order')]
                    mapping_path = Path(args.mapping)
                    exact_product = False
                    if product and mapping_path.suffix.lower() == '.xlsx':
                        catalog, _, _ = pinned_catalog(workspace, order, optional=True)
                        if catalog is None:
                            exact_product = bool(order.get('catalog_version'))
                        else:
                            variants = [name for name in catalog['products'] if name.casefold() == product.casefold()]
                            if len(variants) == 1:
                                product = variants[0]
                            elif len(variants) > 1:
                                require(product in variants, '该款号有多个大小写写法，请明确确认清单中的款号')
                                exact_product = True
                    mapping, mapping_sha256 = image_zip.read_verified_input(
                        mapping_path, image_zip.read_mapping, product, colors=colors, exact_product=exact_product)
                else:
                    data, mapping_path, mapping_sha256 = pinned_catalog(workspace, order)
                    product = legacy_package_product(workspace, order, args.sku, data)
                    require(product, "需要明确款号 --sku 或在网页输入款号后导出的清单")
                    mapping = catalog_data.mapping_for(data, product)
                    if not order.get("catalog_version"):
                        order["catalog_version"] = data["version"]
                if product:
                    order["product"] = product
                slots, slots_sha256 = image_zip.read_verified_input(args.slots, load_json) if args.slots else (None, None)
                digests = {"order": order_sha256, "mapping": mapping_sha256, "slots": slots_sha256}
                plan = image_zip.make_plan(args.root, order, mapping, args.mode, slots)
                job, task = new_task(workspace, args.root, order)
                journal = job / 'task.json'
                with worker_claim(journal, 'legacy-package') as claimed:
                    require(claimed, '本批正在打包')
                    rename_files.durable_json(job / "input-order.json", order)
                    task['package_confirmation'] = image_zip.legacy_package_confirmation(order, plan, digests)
                    with task_transaction(journal):
                        rename_files.durable_json(journal, task)
                    try:
                        with source_transaction(args.root):
                            output, report = image_zip.build(
                                args.root, order, mapping, job / "packages", mode=args.mode, slots=slots,
                                order_path=args.order, mapping_path=mapping_path, slots_path=args.slots, input_hashes=digests)
                        task.update(status="packaged", zip_output=str(output), packages=report["packages"],
                                    order=str(job / "input-order.json"), rename_record=order.get("rename_record"))
                        result = task
                    except Exception as exc:
                        task.update(status="package-failed", error=str(exc))
                        raise
                    finally:
                        with task_transaction(journal):
                            rename_files.durable_json(journal, task)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
