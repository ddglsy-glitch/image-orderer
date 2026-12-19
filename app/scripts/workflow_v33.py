"""图序 3.3 shared CLI; legacy commands remain available via workflow.py."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import catalog_data
import image_zip
import workflow as legacy
from scope_v32 import includes, manifest_scope, normalize as normalize_scope
from catalog_v31 import Reports
from image_zip import InputError, load_json, require
from pipeline_v33 import Pipeline
from preparation_v33 import Preparation
from reorder_review import ReorderRequired
from output_mapping import confirmed_output_id
from rename_files import export_draft
from session_v3 import path_key
from session_v33 import Sessions
from task_journal import planned_session, read_task, require_task_identity


def context(sessions, args, order=None):
    requested_root = getattr(args, "root", None)
    if order is None and args.order:
        order = load_json(args.order)
    if order is not None:
        legacy.require_executable_order(sessions.workspace, args.order, order)
        legacy.check_draft_root(requested_root, order.get("source_root"))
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
            scope = manifest_scope(order)
            unchanged = existing and all(order.get(key) == state.get(key) for key in ("files", "product", "catalog_version"))
            if unchanged:
                snapshot = sessions.export({**state, "scope": scope}, confirmed=True)
                unchanged = all(order.get(key) == snapshot.get(key) for key in ("format_version", "input_mode"))
            targets = legacy.confirmed_rename_targets(order, state)
            if not unchanged:
                state = sessions.import_order(state["session_id"], {**order, "action": action}, preserve_scope=True, save=False)
                imported = True
    else:
        require(args.session, "需要 --session 或 --order")
        state = sessions.load(args.session)
        legacy.check_draft_root(requested_root, state["root"])
    return state, action, operation, targets, (order or {}).get("output_root"), scope if order else None, imported


def require_draft_sku(sessions, state, args, selected_ids):
    requested = getattr(args, "sku", None)
    if requested is None or getattr(args, "mapping", None):
        return
    require(state["catalog_version"], catalog_data.CATALOG_REQUIRED)
    sessions.check_product(state, selected_ids=selected_ids)
    sessions.draft_mapping_product(state, sessions.catalog(state["catalog_version"]), requested)


def temporary_mapping(sessions, state, path, requested, *, sheet=None, colors=None, selected_ids=None):
    if not path:
        return None, None
    mapping_hash = image_zip.local_input_digest(path)
    workbook = Path(path).suffix.lower() == ".xlsx"
    if workbook or requested is not None:
        require(state["catalog_version"], catalog_data.CATALOG_REQUIRED)
        sessions.check_product(state, selected_ids=selected_ids)
        catalog = sessions.catalog(state["catalog_version"])
        mapping_label = "临时 Excel 映射" if workbook else "临时 JSON 映射"
        canonical, exact = sessions.draft_mapping_product(
            state, catalog, requested,
            mismatch=mapping_label + "的款号与当前草稿不同，请先确认草稿款号或更换映射")
    if workbook:
        require(not catalog_data.manual_mapping_required(catalog, canonical),
                '本款需要手动映射，请在桌面导入图片颜色和 ASIN，或使用明确颜色的 JSON 映射')
        return image_zip.read_mapping(path, canonical, sheet=sheet, exact_product=exact, colors=colors,
                                      known_products=catalog["products"]), mapping_hash
    return image_zip.read_mapping(path), mapping_hash


def task_status(pipeline, prep, task_id, session_id=None):
    """Look up one receipt directly, including batches beyond the recent list."""
    def require_session(receipt):
        if session_id is None:
            return
        # Suffix operations update every draft that shares a renamed file.
        # Only the affected drafts, not all drafts in the folder, belong here.
        if task_id.startswith('prep-') and receipt.get('mode') == 'suffix':
            affected = receipt.get('affected_session_ids')
            matches = isinstance(affected, list) and session_id in affected
        else:
            matches = receipt.get('session_id') == session_id
        require(session_id and matches, '批次不属于指定草稿')

    if task_id.startswith('v3-'):
        path = pipeline.task_path(task_id) / 'task.json'
        refresh = pipeline.task
    elif task_id.startswith('prep-'):
        path = prep.task_dir(task_id) / 'task.json'
        refresh = prep.task
    else:
        require(re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{8}', task_id), '无效批次标识')
        path = pipeline.tasks / task_id / 'task.json'
        refresh = None

    require(path.is_file(), '找不到执行批次：' + task_id)
    record = read_task(path)
    require_session(record)
    result = refresh(task_id) if refresh else legacy.refresh_legacy_task(path, record)
    require_task_identity(path, result)
    require_session(result)
    return result


def session_status(sessions, pipeline, session_id):
    state = sessions.load(session_id)
    recent_tasks = []
    links = pipeline.session_batch_links(session_id, recent_tasks=recent_tasks)
    if unreadable := links.pop('batch_status_warnings', None):
        known = {*state['history'], state.get('last_job'), state.get('last_output_job')}
        related = [job_id for job_id in unreadable
                   if job_id in known or planned_session(pipeline.tasks / job_id) == session_id]
        if related:
            links['batch_status_warnings'] = related
    fields = ('session_id', 'root', 'product', 'revision', 'updated_at')
    return {'session': {key: state.get(key) for key in fields},
            'catalog': {'version': state.get('catalog_version')}, 'session_batches': links,
            'recent_tasks': recent_tasks}


def main(session_type=Sessions, pipeline_type=Pipeline, serve_function=None, *, allow_direct_catalog=True,
         folder_opener=None, enable_liquidation=False):
    commands = {"open", "confirm-product", "settings", "report-preview", "report-apply", "switch-preview", "switch-apply",
                "preview", "run", "retry", "undo", "export", "output-preview", "output-package", "status", "serve", "merge-preview", "merge-run", "suffix-preview", "suffix-run", "prep-status", "prep-undo", "slot-preview", "slot-run"}
    if enable_liquidation:
        commands.update({"liquidation-preview", "liquidation-run"})
    argv = sys.argv[1:]
    if legacy.uses_legacy_parser(argv):
        return legacy.main(argv, allow_direct_catalog=allow_direct_catalog)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=sorted(commands))
    parser.add_argument("--workspace", default=str(legacy.DEFAULT_WORKSPACE))
    for flag in ("root", "source", "sheet", "session", "task", "order", "output", "output-root", "preview-id", "version", "mapping", "sku", "runtime", "record"):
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
    parser.add_argument("--folder", action="append", help="合并源目录，可重复")
    parser.add_argument("--suffix")
    parser.add_argument("--slot", action="append", help="输出位置，例如 MAIN 或 PT03，可重复指定。清算默认全部位置")
    if folder_opener is not None:
        opening = parser.add_mutually_exclusive_group()
        opening.add_argument("--resume", action="store_true", help="open 继续同一目录上次的排图，保留空位")
        opening.add_argument("--confirm-reorder", help="open 核对重排差异后，用本次 review_id 确认新建")
    if enable_liquidation:
        liquidation_identifiers = parser.add_mutually_exclusive_group()
        liquidation_identifiers.add_argument("--product", action="append", help="清算款号，可重复指定或粘贴多项")
        liquidation_identifiers.add_argument("--asin", action="append", help="清算父体或子体 ASIN，可重复指定或粘贴多项")
        parser.add_argument("--template", help="清算图包的自定义图片路径")
        parser.add_argument("--confirm-asins", action="store_true", help="确认将与已知款号相同的输入作为 ASIN")
    args = parser.parse_args(argv)
    try:
        legacy.check_command_arguments(parser, args, status_filters={'task', 'session'})
        if enable_liquidation:
            if args.command in {"liquidation-preview", "liquidation-run"}:
                return run_liquidation(parser, args)
            require(not args.confirm_asins and all(value is None for value in (args.product, args.asin, args.template)),
                    "--product、--asin、--confirm-asins 和 --template 只用于 liquidation-preview")
        if folder_opener is not None and (args.resume or args.confirm_reorder is not None):
            require(args.command == 'open', '--resume 和 --confirm-reorder 只用于 open')
        if args.command in {"merge-run", "suffix-run"}:
            legacy.require_frozen_preview_arguments(parser, args)
            require(args.preview_id, "需要 --preview-id 指定已确认的文件夹准备预览")
        require(args.record is None or args.command == "undo", "--record 仅用于 undo")
        legacy.require_mapping_sheet_option(args, 'report-preview', {'preview', 'run', 'slot-preview', 'slot-run'})
        sessions = session_type(args.workspace)
        pipeline, reports = pipeline_type(sessions), Reports(sessions)
        prep = Preparation(sessions, pipeline)
        frozen_run = args.command in {"run", "slot-run"} and args.preview_id is not None
        order = None
        if not frozen_run and args.order and args.command in {"run", "preview", "slot-run", "slot-preview"}:
            order = load_json(args.order)
            require(isinstance(order, dict), "清单必须是一个 JSON 对象")
            if order.get("format") == "glassbox-image-order" and order.get("format_version") in (1, 2):
                raise InputError("旧版离线清单不能直接执行，请在桌面恢复、核对后重新导出确认清单。"
                                 "如要按旧清单原样处理，请使用旧版 rename 或 package 命令。")
        if args.command == "merge-preview":
            result = prep.prepare("merge", sources=args.folder, output_root=args.output_root, session_id=args.session)
        elif args.command == "suffix-preview":
            result = prep.prepare("suffix", root=args.root, suffix="-" if args.suffix is None else args.suffix,
                                  session_id=args.session)
        elif args.command in {"merge-run", "suffix-run"}:
            expected = "merge" if args.command == "merge-run" else "suffix"
            require(prep.preview(args.preview_id)["mode"] == expected, "准备操作类型不一致")
            result = prep.start(args.preview_id, background=False)
        elif args.command == "prep-status":
            result = prep.task(args.task)
        elif args.command == "prep-undo":
            result = prep.undo(args.task)
        elif frozen_run:
            legacy.require_frozen_preview_arguments(parser, args)
            plan = pipeline.preview(args.preview_id)
            require((plan.get("operation") == "export-only") == (args.command == "slot-run"),
                    "预览操作类型不匹配，请选择 run 或 slot-run")
            result = pipeline.start(args.preview_id, background=False)
        elif args.command in {"slot-preview", "slot-run"} or order is not None and order.get("format_version") == 5:
            require(not args.only_organize, "按位置输出不支持 --only-organize")
            if args.order:
                require(not args.session, "按位置清单必须使用原任务")
                legacy.check_draft_root(args.root, order.get("source_root"))
                require(not (args.action or args.mapping or args.sku or args.color or args.all_colors or args.slot),
                        "按位置清单使用原确认的输出方式、映射、颜色和槽位，请重新预览以修改这些设置")
                plan = pipeline.exports.from_manifest(order, output_root=args.output_root)
            else:
                with sessions.lock, sessions.lock_session(args.session):
                    state = sessions.load(args.session)
                    legacy.check_draft_root(args.root, state["root"])
                    colors = selected_ids = None
                    if args.sku is not None or args.mapping:
                        _, _, selected, _ = pipeline.exports.selection(state, args.color, args.slot)
                        colors = {row['color'] for row in selected}
                        selected_ids = {row['id'] for row in selected}
                    require_draft_sku(sessions, state, args, selected_ids)
                    mapping, mapping_hash = temporary_mapping(sessions, state, args.mapping, args.sku,
                                                               sheet=args.sheet, colors=colors, selected_ids=selected_ids)
                    plan = pipeline.exports.prepare(args.session, args.action or "package", colors=args.color, slots=args.slot,
                        output_root=args.output_root, mapping_override=mapping, mapping_path=args.mapping,
                        expected_mapping_sha256=mapping_hash, mapping_sheet=args.sheet)
            result = pipeline.start(plan["preview_id"], background=False) if args.command in {"slot-run", "run"} else plan
        elif args.command == "serve":
            if serve_function is None:
                from local_app_v33 import serve as serve_function
            serve_function(args.workspace, port=args.port or 0, runtime=args.runtime)
            return 0
        elif args.command == "open":
            result = folder_opener(sessions, pipeline, args) if folder_opener else sessions.open_user_folder(args.root)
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
            require(order is not None or args.session, "需要 --session 或 --order")
            if order is not None:
                require(isinstance(order.get("source_root"), str) and order["source_root"], "确认清单缺少原图目录")
            with sessions.lock:
                lease = sessions.lock_root(order["source_root"]) if order is not None else sessions.lock_session(args.session)
                with lease:
                    state, action, operation, targets, output_root, scope, imported = context(sessions, args, order)
                    if args.color is not None:
                        scope = {"mode": "colors", "colors": args.color}
                    elif args.all_colors:
                        scope = {"mode": "all", "colors": []}
                    colors = selected_ids = None
                    if action != 'organize' and (args.sku is not None or args.mapping):
                        selected_scope = normalize_scope(state['scope'] if scope is None else scope, state, nonempty=True)
                        selected = [row for row in state['files']
                                    if row['position'] is not None and includes(selected_scope, row['color'])]
                        colors = {row['color'] for row in selected}
                        selected_ids = {row['id'] for row in selected}
                    if args.sku is not None and not args.mapping:
                        # A confirmation may pin a different report. Check the SKU against the original draft.
                        draft = sessions.load(state['session_id']) if imported else state
                        require_draft_sku(sessions, draft, args, selected_ids)
                    mapping, mapping_hash = temporary_mapping(sessions, state, args.mapping, args.sku,
                                                               sheet=args.sheet, colors=colors, selected_ids=selected_ids)
                    review = None
                    mapping_path = args.mapping
                    if action != 'organize' and order and 'sku_review_preview_id' in order:
                        import sku_review
                        require(not args.mapping and not imported, '含人工 ASIN 的确认单请使用原草稿及原映射')
                        source = pipeline.preview(order['sku_review_preview_id'])
                        pipeline.require_current_output_preview(source)
                        require(source.get('sku_review') and source['operation'] == 'organize'
                                and source['session_id'] == state['session_id'] and source['revision'] == state['revision']
                                and source['scope'] == scope and source['before']['product'] == state['product']
                                and source['before']['catalog_version'] == state['catalog_version'],
                                '确认单与原 ASIN 核对记录不同，请重新预览')
                        sku_review.validate_review(sessions, source)
                        review = source['sku_review']
                        mapping, mapping_path, mapping_hash = source['mapping'], source['catalog_file'], source['mapping_sha256']
                    plan = pipeline.prepare(state["session_id"], action, output_root=args.output_root or output_root,
                        operation=operation, targets=targets, mapping_override=mapping, mapping_path=mapping_path,
                        sku_review=review,
                        expected_mapping_sha256=mapping_hash, mapping_sheet=args.sheet, scope=scope,
                        approved_state=state if imported else None,
                        expected_output_id=confirmed_output_id(order, args.output_root) if action != "organize" else None)
            result = pipeline.start(plan["preview_id"], background=False) if args.command == "run" else plan
        elif args.command == "retry":
            result = pipeline.retry_package(args.task, background=False)
        elif args.command == "undo":
            job_id, record = legacy.undo_target(sessions.workspace, args.task, args.record)
            result = pipeline.undo(job_id) if job_id else legacy.undo_rename_record(record, sessions.workspace)
        elif args.command == "export":
            require(args.output, "需要 --output")
            result = export_draft(sessions, args.session, args.output)
        elif args.command == "output-preview":
            result = pipeline.preview_output(args.task)
        elif args.command == "output-package":
            result = pipeline.pack_output(args.preview_id, background=False)
        elif args.command == "status" and args.task is not None:
            result = task_status(pipeline, prep, args.task, args.session)
        elif args.command == "status" and args.session is not None:
            result = session_status(sessions, pipeline, args.session)
        else:
            warnings = []
            draft_warnings = []
            recent_preparations = legacy.recent_task_records(prep.tasks, lambda task_id, _: prep.task(task_id), warnings)
            recent_tasks = legacy.recent_task_records(
                pipeline.tasks, lambda task_id, record: pipeline.task(task_id) if task_id.startswith("v3-")
                else legacy.refresh_legacy_task(pipeline.tasks / task_id / "task.json", record), warnings
            )
            result = {**legacy.status_catalog(sessions), "settings": sessions.settings(), "recent_sessions": sessions.recent(warnings=draft_warnings),
                      "recent_preparations": recent_preparations, "recent_tasks": recent_tasks}
            if warnings:
                result["status_warnings"] = warnings
            if draft_warnings:
                result['recent_session_warnings'] = draft_warnings
        return legacy.print_execution_result(result, args.command)
    except ReorderRequired as exc:
        print(json.dumps({'status': 'needs-confirmation', 'error': str(exc),
                          'reorder_review': exc.review}, ensure_ascii=False, indent=2))
        return 2
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 2


def run_liquidation(parser, args):
    import liquidation

    if args.command == 'liquidation-run':
        legacy.require_frozen_preview_arguments(parser, args)
        require(args.preview_id, 'liquidation-run 需要 --preview-id 指定已核对的清算图包预览')
        return legacy.print_execution_result(liquidation.run(args.workspace, args.preview_id), args.command)
    legacy.require_only_arguments(parser, args, {'product', 'asin', 'template', 'output_root', 'confirm_asins', 'slot'},
                                  'liquidation-preview 不支持这些选项：')
    require(args.product is not None or args.asin is not None, '请指定 --product 或 --asin')
    require(not args.confirm_asins or args.asin, '--confirm-asins 只适用于 --asin')
    mode, values = ('product', args.product) if args.product is not None else ('asin', args.asin)
    result = liquidation.preview(args.workspace, mode=mode, values='\n'.join(values), slots=args.slot,
                                 template=args.template, output_root=args.output_root, confirm_asins=args.confirm_asins)
    legacy.print_execution_result(result, args.command)
    return 0 if result['preview_id'] else 2


if __name__ == "__main__":
    raise SystemExit(main())
