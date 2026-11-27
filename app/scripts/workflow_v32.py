"""图序 3.2 shared CLI; legacy commands remain available via workflow.py."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import image_zip
import workflow as legacy
from catalog_v31 import Reports
from image_zip import InputError, load_json, require
from pipeline_v32 import Pipeline
from rename_files import durable_json
from session_v3 import path_key
from session_v32 import Sessions


def context(sessions, args):
    order = load_json(args.order) if args.order else None
    targets = None
    if order:
        legacy.require_executable_order(sessions.workspace, args.order, order)
        require(order.get("format_version") in {3,4} and order.get("kind") == "confirmed", "需要第3或4版确认清单，草稿须先预览确认")
        sid = order.get("task_id")
        if sid and sessions.file(sid).is_file():
            state = sessions.load(sid)
            require(path_key(state["root"]) == path_key(order["source_root"]), "清单与任务目录不一致")
            require(state["revision"] == order["revision"], "导出之后任务已有变化，请重新确认")
        else:
            state = sessions.open_root(order["source_root"])
        old_paths = {row["id"]: path_key(row["source_path"]) for row in order["files"]}
        state = sessions.import_order(state["session_id"], order)
        ids = {path_key(row["source_path"]): row["id"] for row in state["files"]}
        targets = [{"id": ids[old_paths[t["id"]]], "name": t["name"]} for t in order.get("rename_targets", [])] or None
    else:
        require(args.session, "需要 --session 或 --order")
        state = sessions.load(args.session)
    action = "organize" if args.only_organize else args.action or (order or {}).get("action", "package")
    return state, action, (order or {}).get("operation", "organize"), targets, (order or {}).get("output_root")


def main():
    commands = {"open", "settings", "report-preview", "report-apply", "switch-preview", "switch-apply",
                "preview", "run", "retry", "undo", "export", "output-preview", "output-package", "status", "serve"}
    # Old catalog/check/rename/package/page commands keep their exact semantics.
    if len(sys.argv) > 1 and sys.argv[1] not in commands:
        return legacy.main()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=sorted(commands))
    parser.add_argument("--workspace", default=str(legacy.DEFAULT_WORKSPACE))
    for flag in ("root", "source", "sheet", "session", "task", "order", "output", "output-root", "preview-id", "version", "mapping", "sku", "runtime"):
        parser.add_argument("--" + flag)
    parser.add_argument("--sku-column", type=int, help="Zero-based column index")
    parser.add_argument("--asin-column", type=int, help="Zero-based child ASIN column index")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--action", choices=["organize", "images", "package"])
    parser.add_argument("--only-organize", action="store_true")
    scope_options = parser.add_mutually_exclusive_group()
    scope_options.add_argument("--color", action="append", help="仅处理此颜色；可重复指定")
    scope_options.add_argument("--all-colors", action="store_true", help="本批处理全部颜色")
    args = parser.parse_args()
    try:
        sessions = Sessions(args.workspace)
        pipeline, reports = Pipeline(sessions), Reports(sessions)
        if args.command == "serve":
            from local_app_v32 import serve
            serve(args.workspace, port=args.port, runtime=args.runtime)
            return 0
        if args.command == "open":
            require(args.root, "open 需要 --root")
            result = sessions.open_root(args.root)
        elif args.command == "settings":
            result = sessions.set_output(args.output_root) if args.output_root else sessions.settings()
        elif args.command == "report-preview":
            require(args.source, "需要 --source")
            result = reports.preview(args.source, sheet=args.sheet, sku_column=args.sku_column, asin_column=args.asin_column)
        elif args.command == "report-apply":
            result = reports.apply(args.preview_id)
        elif args.command == "switch-preview":
            result = sessions.switch_preview(args.session, args.version)
        elif args.command == "switch-apply":
            result = sessions.switch_catalog(args.session, args.version, args.revision)
        elif args.command in {"run", "preview"}:
            state, action, operation, targets, output_root = context(sessions, args)
            mapping = image_zip.read_mapping(args.mapping, args.sku or state["product"]) if args.mapping else None
            plan = pipeline.prepare(state["session_id"], action, output_root=args.output_root or output_root,
                operation=operation, targets=targets, mapping_override=mapping, mapping_path=args.mapping,
                scope={"mode":"colors","colors":args.color} if args.color is not None else {"mode":"all","colors":[]} if args.all_colors else None)
            result = pipeline.start(plan["preview_id"], background=False) if args.command == "run" else plan
        elif args.command == "retry":
            result = pipeline.retry_package(args.task, background=False)
        elif args.command == "undo":
            result = pipeline.undo(args.task)
        elif args.command == "export":
            require(args.output, "需要 --output")
            result = sessions.export(sessions.load(args.session))
            durable_json(args.output, result)
        elif args.command == "output-preview":
            result = pipeline.preview_output(args.task)
        elif args.command == "output-package":
            result = pipeline.pack_output(args.preview_id, background=False)
        else:
            paths = sorted(pipeline.tasks.glob("*/task.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
            result = {"catalog": sessions.catalog_public(), "settings": sessions.settings(), "recent_sessions": sessions.recent(),
                      "recent_tasks": [pipeline.task(p.parent.name) if p.parent.name.startswith("v3-")
                                       else legacy.refresh_legacy_task(p, load_json(p)) for p in paths]}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result.get("status", "").endswith("failed") else 0
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
