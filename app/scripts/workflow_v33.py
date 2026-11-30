"""图序 3.3 shared CLI; legacy commands remain available via workflow.py."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import catalog_data
import image_zip
import workflow as legacy
from scope_v32 import includes, normalize as normalize_scope
from catalog_v31 import Reports
from image_zip import InputError, load_json, require
from pipeline_v33 import Pipeline
from preparation_v33 import Preparation
from rename_files import durable_json
from session_v3 import path_key
from session_v33 import Sessions


def context(sessions, args, order=None):
    if order is None and args.order:
        order = load_json(args.order)
    if order is not None:
        legacy.require_executable_order(sessions.workspace, args.order, order)
    operation = (order or {}).get("operation", "organize")
    default_action = "organize" if operation == "rename-only" else "package"
    action = "organize" if args.only_organize else args.action or (order or {}).get("action", default_action)
    require(operation != "rename-only" or action == "organize", "高级替换仅负责改名")
    targets = None
    imported = False
    if order:
        versions = {3, 4, 6} if getattr(sessions, "selected_file_orders", False) else {3, 4}
        require(order.get("format") == "glassbox-image-order" and order.get("format_version") in versions
                and order.get("kind") == "confirmed", "需要受支持的确认清单，草稿须先预览确认")
        sid = order.get("task_id")
        alternate = getattr(args, "session", None)
        with sessions.lock, sessions.lock_root(order["source_root"]):
            existing = sid and sessions.file(sid).is_file()
            if existing:
                require(not alternate or alternate == sid, "清单已有原任务，不能改用另一份草稿")
                state = sessions.load(sid)
                require(path_key(state["root"]) == path_key(order["source_root"]), "清单与任务目录不一致")
                require(state["revision"] == order["revision"], "导出之后任务已有变化，请重新确认")
            else:
                require(order["format_version"] in {3, 4}, "找不到确认单指定的选图任务，请重新拖入所选文件")
                require(alternate, "找不到清单原任务，请打开同一目录并运行 confirm-product，再用 --session 指定已确认的本地草稿")
                state = sessions.load(alternate)
                require(state.get("input_mode") != "selected-files"
                        and path_key(state["root"]) == path_key(order["source_root"]), "补用草稿与清单原图目录或选图范围不一致")
                sessions.require_replacement_product(state, order.get("product"))
            require_draft_sku(sessions, state, args)
            scope = normalize_scope(order.get("scope"))
            unchanged = existing and all(order.get(key) == state.get(key) for key in ("files", "product", "catalog_version"))
            if unchanged:
                snapshot = sessions.export({**state, "scope": scope}, confirmed=True)
                unchanged = all(order.get(key) == snapshot.get(key) for key in ("format_version", "input_mode"))
            old_paths = {row["id"]: path_key(row["source_path"]) for row in order["files"]}
            if not unchanged:
                state = sessions.import_order(state["session_id"], {**order, "action": action}, preserve_scope=True, save=False)
                imported = True
        ids = {path_key(row["source_path"]): row["id"] for row in state["files"]}
        targets = [{"id": ids[old_paths[t["id"]]], "name": t["name"]} for t in order.get("rename_targets", [])] or None
    else:
        require(args.session, "需要 --session 或 --order")
        state = sessions.load(args.session)
        require_draft_sku(sessions, state, args)
    return state, action, operation, targets, (order or {}).get("output_root"), scope if order else None, imported


def require_draft_sku(sessions, state, args):
    requested = getattr(args, "sku", None)
    if requested is None or getattr(args, "mapping", None):
        return
    require(requested.strip(), "请输入款号或 seller SKU")
    require(state["catalog_version"], catalog_data.CATALOG_REQUIRED)
    current = sessions.check_product(state)
    catalog = sessions.catalog(state["catalog_version"])
    require(catalog_data.resolve_product(catalog, requested.strip()) == catalog_data.resolve_product(catalog, current),
            "指定款号与当前草稿不同，请核对 --sku 或先确认草稿款号")


def temporary_mapping(sessions, state, path, requested, *, sheet=None, colors=None):
    if not path:
        return None, None
    mapping_hash = image_zip.sha256(path)
    workbook = Path(path).suffix.lower() == ".xlsx"
    if workbook or requested:
        require(state["catalog_version"], catalog_data.CATALOG_REQUIRED)
        current = sessions.check_product(state)
        catalog = sessions.catalog(state["catalog_version"])
        canonical = catalog_data.resolve_product(catalog, current)
        chosen = catalog_data.resolve_product(catalog, requested.strip()) if requested else canonical
        mapping_label = "临时 Excel 映射" if workbook else "临时 JSON 映射"
        require(chosen == canonical, mapping_label + "的款号与当前草稿不同，请先确认草稿款号或更换映射")
    if workbook:
        contested = any(product != canonical and product.casefold() == canonical.casefold()
                        for product in catalog['products'])
        return image_zip.read_mapping(path, canonical, sheet=sheet, exact_product=contested, colors=colors), mapping_hash
    return image_zip.read_mapping(path), mapping_hash


def recent_task_records(directory, refresh, warnings):
    candidates = []
    for path in directory.glob("*/task.json"):
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError as exc:
            warnings.append({"task_id": path.parent.name, "error": "无法读取批次记录：" + str(exc)})
    records = []
    for _, path in sorted(candidates, reverse=True)[:20]:
        task_id = path.parent.name
        try:
            record = load_json(path)
            require(isinstance(record, dict) and record.get("task_id") == task_id
                    and isinstance(record.get("status"), str), "任务日志与本批不符")
            records.append(refresh(task_id, record))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            warnings.append({"task_id": task_id, "error": "无法读取批次记录：" + str(exc)})
    return records


def leading_command(argv):
    """Read the explicit command after any leading global workspace option."""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--workspace":
            i += 2
        elif arg.startswith("--workspace="):
            i += 1
        elif arg == "--":
            return argv[i + 1] if i + 1 < len(argv) else None
        else:
            return arg
    return None


def main(session_type=Sessions, pipeline_type=Pipeline, serve_function=None):
    commands = {"open", "confirm-product", "settings", "report-preview", "report-apply", "switch-preview", "switch-apply",
                "preview", "run", "retry", "undo", "export", "output-preview", "output-package", "status", "serve", "merge-preview", "merge-run", "suffix-preview", "suffix-run", "prep-status", "prep-undo", "slot-preview", "slot-run"}
    argv = sys.argv[1:]
    # Only explicit legacy commands use the legacy parser and engine.
    if leading_command(argv) in {"catalog", "page", "check", "rename", "package"}:
        return legacy.main(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=sorted(commands))
    parser.add_argument("--workspace", default=str(legacy.DEFAULT_WORKSPACE))
    for flag in ("root", "source", "sheet", "session", "task", "order", "output", "output-root", "preview-id", "version", "mapping", "sku", "runtime", "record"):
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
    parser.add_argument("--folder", action="append", help="合并源目录，可重复")
    parser.add_argument("--suffix", default="-")
    parser.add_argument("--slot", action="append", help="只读输出槽位，例如 MAIN 或 PT03，可重复")
    args = parser.parse_args(argv)
    try:
        require(args.record is None or args.command == "undo", "--record 仅用于 undo")
        if args.sheet is not None and args.command != "report-preview":
            require(args.command in {"preview", "run", "slot-preview", "slot-run"}
                    and args.sheet and args.mapping and Path(args.mapping).suffix.lower() == ".xlsx",
                    "--sheet 仅用于报告预览或指定临时 XLSX 映射的工作表")
        sessions = session_type(args.workspace)
        pipeline, reports = pipeline_type(sessions), Reports(sessions)
        prep = Preparation(sessions, pipeline)
        if args.command == "merge-preview":
            result = prep.prepare("merge", sources=args.folder, output_root=args.output_root, session_id=args.session)
        elif args.command == "suffix-preview":
            result = prep.prepare("suffix", root=args.root, suffix=args.suffix, session_id=args.session)
        elif args.command in {"merge-run", "suffix-run"}:
            expected = "merge" if args.command == "merge-run" else "suffix"
            require(prep.preview(args.preview_id)["mode"] == expected, "准备操作类型不一致")
            result = prep.start(args.preview_id, background=False)
        elif args.command == "prep-status":
            result = prep.task(args.task)
        elif args.command == "prep-undo":
            result = prep.undo(args.task)
        elif args.command in {"run", "slot-run"} and args.preview_id:
            extra = [name.replace("_", "-") for name, value in vars(args).items()
                     if name not in {"command", "workspace", "preview_id"} and value != parser.get_default(name)]
            require(not extra, "按预览编号执行不能同时指定 " + "、".join("--" + name for name in extra))
            plan = pipeline.preview(args.preview_id)
            require((plan.get("operation") == "export-only") == (args.command == "slot-run"),
                    "预览操作类型不匹配，请选择 run 或 slot-run")
            result = pipeline.start(args.preview_id, background=False)
        elif args.command in {"slot-preview", "slot-run"} or args.command in {"preview", "run"} and args.order and load_json(args.order).get("format_version") == 5:
            require(not args.only_organize, "按位置输出不支持 --only-organize")
            if args.order:
                require(not args.session, "按位置清单必须使用原任务")
                require(not (args.action or args.mapping or args.sku or args.color or args.all_colors or args.slot),
                        "按位置清单使用原确认的输出方式、映射、颜色和槽位，请重新预览以修改这些设置")
                plan = pipeline.exports.from_manifest(load_json(args.order), output_root=args.output_root)
            else:
                with sessions.lock, sessions.lock_session(args.session):
                    state = sessions.load(args.session)
                    require_draft_sku(sessions, state, args)
                    colors = None
                    if args.mapping and Path(args.mapping).suffix.lower() == '.xlsx':
                        _, _, selected, _ = pipeline.exports.selection(state, args.color, args.slot)
                        colors = {row['color'] for row in selected}
                    mapping, mapping_hash = temporary_mapping(sessions, state, args.mapping, args.sku,
                                                               sheet=args.sheet, colors=colors)
                    plan = pipeline.exports.prepare(args.session, args.action or "package", colors=args.color, slots=args.slot,
                        output_root=args.output_root, mapping_override=mapping, mapping_path=args.mapping,
                        expected_mapping_sha256=mapping_hash, mapping_sheet=args.sheet)
            result = pipeline.start(plan["preview_id"], background=False) if args.command in {"slot-run", "run"} else plan
        elif args.command == "serve":
            if serve_function is None:
                from local_app_v33 import serve as serve_function
            serve_function(args.workspace, port=args.port, runtime=args.runtime)
            return 0
        elif args.command == "open":
            require(args.root, "open 需要 --root")
            require(not args.sku, "请用 confirm-product --session <任务ID> --sku <款号> 确认本任务的款号")
            result = sessions.open_root(args.root)
        elif args.command == "confirm-product":
            require(args.session and args.sku, "需要 --session 和 --sku")
            confirm = getattr(sessions, "confirm_product", None)
            require(confirm, "当前版本不支持命令行选款")
            result = confirm(args.session, args.sku, args.revision)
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
            result = sessions.present_product(sessions.switch_catalog(args.session, args.version, args.revision))
        elif args.command in {"run", "preview"}:
            require(not args.slot, "--slot 只用于 slot-preview 或 slot-run")
            require(not args.order or not (args.color or args.all_colors),
                    "确认清单使用原处理颜色，请重新预览以更改颜色范围")
            order = load_json(args.order) if args.order else None
            require(order or args.session, "需要 --session 或 --order")
            with sessions.lock:
                lease = sessions.lock_root(order["source_root"]) if order else sessions.lock_session(args.session)
                with lease:
                    state, action, operation, targets, output_root, scope, imported = context(sessions, args, order)
                    if args.color is not None:
                        scope = {"mode": "colors", "colors": args.color}
                    elif args.all_colors:
                        scope = {"mode": "all", "colors": []}
                    colors = None
                    if action != 'organize' and args.mapping and Path(args.mapping).suffix.lower() == '.xlsx':
                        selected_scope = normalize_scope(state['scope'] if scope is None else scope, state, nonempty=True)
                        colors = {row['color'] for row in state['files']
                                  if row['position'] is not None and includes(selected_scope, row['color'])}
                    mapping, mapping_hash = temporary_mapping(sessions, state, args.mapping, args.sku,
                                                               sheet=args.sheet, colors=colors)
                    plan = pipeline.prepare(state["session_id"], action, output_root=args.output_root or output_root,
                        operation=operation, targets=targets, mapping_override=mapping, mapping_path=args.mapping,
                        expected_mapping_sha256=mapping_hash, mapping_sheet=args.sheet, scope=scope,
                        approved_state=state if imported else None)
            result = pipeline.start(plan["preview_id"], background=False) if args.command == "run" else plan
        elif args.command == "retry":
            result = pipeline.retry_package(args.task, background=False)
        elif args.command == "undo":
            require(bool(args.task) != bool(args.record), "undo 需要 --task 或 --record，二选一")
            if args.record:
                record_path = Path(args.record).resolve()
                record = load_json(record_path)
                require(isinstance(record, dict), "不是受支持的改名记录")
                if record.get("format") == "glassbox-organize-record" and record.get("format_version") == 3:
                    job_id = record_path.parent.name
                    expected = pipeline.task_path(job_id) / "organize-record.json"
                    require(record_path == expected, "改名记录不属于当前工作区的整理批次")
                    result = pipeline.undo(job_id)
                else:
                    require(record.get("format") == "glassbox-rename-record" and record.get("format_version") == 1,
                            "不是受支持的改名记录")
                    result = legacy.undo_rename_record(record_path)
            else:
                result = pipeline.undo(args.task)
        elif args.command == "export":
            require(args.output, "需要 --output")
            result = sessions.export(sessions.load(args.session))
            durable_json(Path(args.output), result)
        elif args.command == "output-preview":
            result = pipeline.preview_output(args.task)
        elif args.command == "output-package":
            result = pipeline.pack_output(args.preview_id, background=False)
        else:
            warnings = []
            draft_warnings = []
            recent_preparations = recent_task_records(prep.tasks, lambda task_id, _: prep.task(task_id), warnings)
            recent_tasks = recent_task_records(
                pipeline.tasks, lambda task_id, record: pipeline.task(task_id) if task_id.startswith("v3-")
                else legacy.refresh_legacy_task(pipeline.tasks / task_id / "task.json", record), warnings
            )
            result = {"catalog": sessions.catalog_public(), "settings": sessions.settings(), "recent_sessions": sessions.recent(warnings=draft_warnings),
                      "recent_preparations": recent_preparations, "recent_tasks": recent_tasks}
            if warnings:
                result["status_warnings"] = warnings
            if draft_warnings:
                result['recent_session_warnings'] = draft_warnings
            if args.session:
                require(sessions.file(args.session).is_file(), "找不到这个任务，请重新选择目录")
                result["session_batches"] = pipeline.session_batch_links(args.session)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result.get("status", "").endswith("failed") else 0
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
