"""图序 3.2 shared CLI; legacy commands remain available via workflow.py."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import workflow as legacy
from catalog_v31 import Reports
from image_zip import InputError, require
from pipeline_v32 import Pipeline
from rename_files import export_draft
from session_v32 import Sessions


def main():
    commands = {"open", "settings", "report-preview", "report-apply", "switch-preview", "switch-apply",
                "preview", "run", "retry", "undo", "export", "output-preview", "output-package", "status", "serve"}
    argv = sys.argv[1:]
    if legacy.uses_legacy_parser(argv):
        return legacy.main(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=sorted(commands))
    parser.add_argument("--workspace", default=str(legacy.DEFAULT_WORKSPACE))
    for flag in ("root", "source", "sheet", "session", "task", "order", "output", "output-root", "preview-id", "version", "mapping", "sku", "runtime"):
        parser.add_argument("--" + flag)
    parser.add_argument("--sku-column", type=int, help="Zero-based column index")
    parser.add_argument("--asin-column", type=int, help="Zero-based child ASIN column index")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--port", type=int)
    parser.add_argument("--action", choices=["organize", "images", "package"])
    parser.add_argument("--only-organize", action="store_true")
    scope_options = parser.add_mutually_exclusive_group()
    scope_options.add_argument("--color", action="append", help="仅处理此颜色；可重复指定")
    scope_options.add_argument("--all-colors", action="store_true", help="本批处理全部颜色")
    args = parser.parse_args(argv)
    try:
        legacy.check_open_and_output_arguments(parser, args)
        legacy.require_mapping_sheet_option(args, 'report-preview', {'preview', 'run'})
        sessions = Sessions(args.workspace)
        pipeline, reports = Pipeline(sessions), Reports(sessions)
        if args.command == "serve":
            from local_app_v32 import serve
            serve(args.workspace, port=args.port or 0, runtime=args.runtime)
            return 0
        if args.command == "open":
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
        elif args.command == "run" and args.preview_id is not None:
            result = legacy.start_retained_preview(parser, args, pipeline, pipeline.supported_versions)
        elif args.command in {"run", "preview"}:
            plan = legacy.retained_prepare(sessions, pipeline, args, order_versions={3, 4},
                scope={"mode": "colors", "colors": args.color} if args.color is not None
                else {"mode": "all", "colors": []} if args.all_colors else None)
            result = pipeline.start(plan["preview_id"], background=False) if args.command == "run" else plan
        elif args.command == "retry":
            result = pipeline.retry_package(args.task, background=False)
        elif args.command == "undo":
            result = pipeline.undo(args.task)
        elif args.command == "export":
            require(args.output, "需要 --output")
            result = export_draft(sessions, args.session, args.output)
        elif args.command == "output-preview":
            result = pipeline.preview_output(args.task)
        elif args.command == "output-package":
            result = pipeline.pack_output(args.preview_id, background=False)
        else:
            warnings = []
            recent_tasks = legacy.recent_task_records(
                pipeline.tasks, lambda task_id, record: pipeline.task(task_id) if task_id.startswith("v3-")
                else legacy.refresh_legacy_task(pipeline.tasks / task_id / "task.json", record), warnings
            )
            result = {"catalog": sessions.catalog_public(), "settings": sessions.settings(), "recent_sessions": sessions.recent(),
                      "recent_tasks": recent_tasks}
            if warnings:
                result["status_warnings"] = warnings
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result.get("status", "").endswith("failed") else 0
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
