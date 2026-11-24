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

from project_paths import DEFAULT_WORKSPACE, LOCAL_DIRECTORY


def new_task(workspace, root, order=None):
    job = Path(workspace) / "tasks" / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    job.mkdir(parents=True, exist_ok=False)
    task = {"task_id": job.name, "created_at": datetime.now(timezone.utc).isoformat(), "root": str(Path(root).resolve()),
            "status": "prepared", "catalog_version": (order or {}).get("catalog_version"),
            "product": (order or {}).get("product"), "output": str(job)}
    write_json(job / "task.json", task)
    return job, task


def pinned_catalog(workspace, order):
    version = order.get("catalog_version")
    if version:
        require(isinstance(version, str) and len(version) == 16 and all(c in "0123456789abcdef" for c in version), "无效的目录版本")
        path = Path(workspace) / "catalogs" / version / "catalog.json"
        require(path.is_file(), "排序单使用的历史商品数据找不到，请提供对应目录或明确的新映射")
        data = load_json(path)
    else:
        data, path = catalog_data.current_catalog(workspace)
    return data, path


def v3_context(workspace, args):
    from session_v3 import Sessions, path_key
    from pipeline_v3 import Pipeline
    sessions = Sessions(workspace)
    order = load_json(args.order) if args.order else None
    if order:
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["catalog", "page", "check", "rename", "undo", "package", "status", "serve", "preview", "run", "retry", "export"])
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    parser.add_argument("--source")
    parser.add_argument("--incremental", action="store_true")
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
    args = parser.parse_args()
    workspace = Path(args.workspace).resolve()
    try:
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
            data, directory = catalog_data.update_catalog(args.source, workspace, incremental=args.incremental)
            result = {"status": "passed", "version": data["version"], "output": str(directory), "records": len(data["records"]),
                      "products": len(data["products"]), "issues": len(data["issues"]), "changes": load_json(directory / "changes.json")}
            # Summarize; full SKU changes remain in the recorded changes.json.
            result["changes"] = {k: len(v) for k, v in result["changes"].items()}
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
            result = rename_files.undo(args.record)
            task_path = Path(args.record).parent / "task.json"
            if task_path.exists():
                task = load_json(task_path)
                task.update(status="undone", restored_order=str(task_path.parent / "order-restored.json"))
                write_json(task_path, task)
            result = {"status": result["status"], "record": str(Path(args.record).resolve())}
        elif args.command == "status":
            tasks = sorted((workspace / "tasks").glob("*/task.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
            current = load_json(workspace / "catalog-current.json") if (workspace / "catalog-current.json").exists() else None
            from session_v3 import Sessions
            result = {"catalog": current, "recent_tasks": [load_json(p) for p in tasks], "recent_sessions": Sessions(workspace).recent()}
        else:
            require(args.root and args.order, "需要 --root 原图目录和 --order 已确认清单")
            order = load_json(args.order)
            require(order.get("format_version") != 3, "第 3 版清单请使用 run / preview；目录已记录，无需 --root")
            if args.command in {"check", "rename"}:
                _, entries = rename_files.check_plan(args.root, order)
                if args.command == "check":
                    result = {"status": "passed", "renames": entries, "unchanged_images": len(order["files"]) - len(entries)}
                else:
                    job, task = new_task(workspace, args.root, order)
                    task["input_order_sha256"] = sha256(args.order)
                    try:
                        record, _ = rename_files.apply_plan(args.root, order, job)
                        task.update(status="renamed", rename_record=str(record), order=str(job / "order-after-rename.json"))
                        result = task
                    except Exception as exc:
                        task.update(status="rename-failed", error=str(exc), rename_record=str(job / "rename-record.json"))
                        raise
                    finally:
                        write_json(job / "task.json", task)
            else:
                require(order.get("operation") != "rename-only", "高级改名清单不能直接作为图片位置排序单，请先标记图片位置")
                if args.mapping:
                    mapping = image_zip.read_mapping(args.mapping, args.sku or order.get("product"))
                    mapping_path = Path(args.mapping)
                else:
                    data, mapping_path = pinned_catalog(workspace, order)
                    product = args.sku or order.get("product")
                    require(product, "需要明确款号 --sku 或在网页输入款号后导出的清单")
                    mapping = catalog_data.mapping_for(data, product)
                    if not order.get("catalog_version"):
                        order["catalog_version"] = data["version"]
                slots = load_json(args.slots) if args.slots else None
                image_zip.make_plan(args.root, order, mapping, args.mode, slots)
                job, task = new_task(workspace, args.root, order)
                write_json(job / "input-order.json", order)
                try:
                    with source_transaction(args.root):
                        output, report = image_zip.build(args.root, order, mapping, job / "packages", mode=args.mode, slots=slots,
                                                        order_path=args.order, mapping_path=mapping_path, slots_path=args.slots)
                    task.update(status="packaged", zip_output=str(output), packages=report["packages"],
                                order=str(job / "input-order.json"), rename_record=order.get("rename_record"))
                    result = task
                except Exception as exc:
                    task.update(status="package-failed", error=str(exc))
                    raise
                finally:
                    write_json(job / "task.json", task)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
