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
import scope_v32 as scope_rules
from root_journal import transaction as source_transaction
from image_zip import InputError, load_json, require, sha256, write_json
from task_journal import compare_and_write, transaction as task_transaction, worker_active, worker_claim

from path_identity import local_input_path, same_named_location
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
        local_input_path(path)
        if optional and not path.exists():
            return None, None, None
        require(path.is_file(), "排序单使用的历史商品数据找不到，请提供对应目录或明确的新映射")
    else:
        if optional and not local_input_path(Path(workspace) / "catalog-current.json").exists():
            return None, None, None
        _, path = catalog_data.current_catalog(workspace)
    data, digest = image_zip.read_verified_input(path, catalog_data.read_catalog_version, path.parent.name)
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
            available, _, _ = pinned_catalog(workspace, order)
            # An unrelated active report cannot redefine a confirmed spelling.
            if order.get("catalog_version") or bound in available["products"] or bound in available["sku_lookup"]:
                catalog = available
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if catalog is not None:
        bound = catalog_data.resolve_product(catalog, bound) if bound else None
        requested = catalog_data.resolve_product(catalog, requested) if requested else None
    require(not bound or not requested or bound == requested, "指定款号与确认清单不同，请重新核对清单")
    return bound or requested


def require_executable_order(workspace, path, order):
    require(isinstance(order, dict), '清单必须是一个 JSON 对象')
    image_zip.require_order_operation(order)
    message = '这是批次内部的记录快照，不能执行。请从草稿重新预览并导出确认清单'
    require('batch_snapshot' not in order, message)
    if 'operation' in order or 'action' in order or order.get('kind') != 'confirmed':
        return
    names = ('input-order-v3.json', 'order-after-organize-v3.json')
    require(not path or Path(path).name.casefold() not in names, message)
    if not order.get('task_id') or not order.get('exported_at'):
        return
    # Before snapshots had a marker, a copied snapshot was identical to the saved batch record.
    for name in names:
        for snapshot in (Path(workspace) / 'tasks').glob(f'v3-*/{name}'):
            try:
                saved = load_json(snapshot)
            except (OSError, ValueError):
                continue
            require(saved != order, message)


def retained_draft_mapping(sessions, state, mapping, requested, *, sheet=None, colors=None):
    if not mapping and requested is None:
        return None, None
    workbook = mapping and Path(mapping).suffix.lower() == '.xlsx'
    product, exact = state['product'], bool(state.get('exact_product_catalog_version'))
    known_products = ()
    if workbook or requested is not None:
        require(product, '请先明确草稿款号，再生成图片或 ZIP')
        if version := state['catalog_version']:
            from session_v33 import Sessions as ProvenanceSessions

            catalog = sessions.catalog(version)
            known_products = catalog['products']
            provenance = ProvenanceSessions(sessions.workspace)
            product, exact = provenance.draft_mapping_product(state, catalog, requested)
        elif requested is not None:
            requested = requested.strip()
            require(requested, '请输入款号或 seller SKU')
            require(requested == product, '指定款号与当前草稿不同，请核对 --sku 或先确认草稿款号')
    if not mapping:
        return None, None
    if workbook:
        return image_zip.read_verified_input(mapping, image_zip.read_mapping, product, sheet=sheet,
                                             exact_product=exact, colors=colors, known_products=known_products)
    return image_zip.read_verified_input(mapping, image_zip.read_mapping)


def check_draft_root(requested, recorded):
    if requested is not None:
        require(requested and recorded and same_named_location(local_input_path(requested), local_input_path(recorded)),
                "--root 与清单或草稿的原图目录不同，请核对要处理的任务")


def confirmed_rename_targets(order, state):
    requested = order.get("rename_targets")
    if requested is None:
        return None
    from session_v3 import index_photo_paths, path_key

    files = order.get("files")
    require(isinstance(files, list) and isinstance(requested, list), "确认清单的文件或改名目标无效")
    local = index_photo_paths(state["files"])
    source_ids = {}
    for row in files:
        require(isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
                and isinstance(row.get("source_path"), str) and row["source_path"], "确认清单中的原图标识或路径无效")
        uid, path = row["id"], path_key(row["source_path"])
        require(uid not in source_ids, "确认清单中的原图标识重复，无法确定改名目标")
        source_ids[uid] = path
    require(len(source_ids) == len(set(source_ids.values())), "确认清单中的原图路径重复，无法确定改名目标")
    targets, seen = [], set()
    for target in requested:
        uid = target.get("id") if isinstance(target, dict) else None
        require(isinstance(uid, str) and uid in source_ids and uid not in seen, "确认清单中的改名目标标识重复或不存在")
        seen.add(uid)
        photo = local.get(source_ids[uid])
        require(photo is not None and (order.get("task_id") != state["session_id"] or photo["id"] == uid),
                "确认清单中的改名目标标识与原图路径不符")
        targets.append({"id": photo["id"], "name": target["name"]})
    return targets or None


def retained_prepare(sessions, pipeline, args, *, order_versions, **options):
    from session_v3 import path_key

    workbook = args.mapping and Path(args.mapping).suffix.lower() == '.xlsx'
    require(args.sheet is None or args.sheet and workbook, '--sheet 仅用于指定临时 XLSX 映射的工作表')
    if args.sheet is not None:
        options['mapping_sheet'] = args.sheet
    order = load_json(args.order) if args.order else None
    if args.order:
        require_executable_order(sessions.workspace, args.order, order)
        check_draft_root(args.root, order.get("source_root"))
        require(order.get("format_version") in order_versions and order.get("kind") == "confirmed",
                "需要此版本支持的确认清单，草稿须先预览确认")
        lease = sessions.lock_root(order["source_root"])
    else:
        require(args.session, "需要 --session 或 --order")
        lease = sessions.lock_session(args.session)
    with sessions.lock, lease:
        targets = None
        if order is not None:
            sid = order.get("task_id")
            existing = sid and sessions.file(sid).is_file()
            if existing:
                require(not args.session or args.session == sid, '确认清单已有原任务，不能改用其他草稿')
                state = sessions.load(sid)
                require(state["revision"] == order["revision"], "导出之后任务已有变化，请重新确认")
            else:
                require(args.session, '找不到确认单的原草稿，请先打开原图目录，再用 --session 指定本地草稿')
                state = sessions.load(args.session)
            require(path_key(state["root"]) == path_key(order["source_root"]), "清单与任务目录不一致")
            action = getattr(args, "action", None) or order.get("action", "package")
            organize_only = args.only_organize or action == "organize"
            if not existing and (order.get("product") or state["product"] or not organize_only):
                from session_v33 import Sessions as ProvenanceSessions

                provenance = ProvenanceSessions(sessions.workspace)
                provenance.require_replacement_product(state, order.get("product"))
                if not organize_only:
                    provenance.check_product(state)
            mapping_state = {
                **state, "product": order.get("product") or state["product"],
                "catalog_version": order.get("catalog_version") or state["catalog_version"],
            }
            if existing and state["product"] and (args.mapping or args.sku is not None):
                require(mapping_state["product"] == state["product"]
                        and mapping_state["catalog_version"] == state["catalog_version"],
                        "确认清单的款号或商品报告与当前草稿不同，请重新核对")
            targets = confirmed_rename_targets(order, state)
            preserve_scope = 'scope' in options
            if preserve_scope:
                declared = scope_rules.manifest_scope(order)
                override = options['scope']
                if override is None:
                    options['scope'] = declared
                else:
                    require((order['format_version'] == 4) == (declared['mode'] == 'colors'),
                            '清单格式与处理颜色范围不一致')
                    require(declared['mode'] == 'all' or (override['mode'] == 'colors' and all(
                        scope_rules.includes(declared, color) for color in override['colors'])),
                        '确认清单使用原处理颜色，请重新预览以扩大颜色范围')
                    if override['mode'] == 'colors':
                        from session_v32 import retain_unselected_layout

                        order = {**order, 'format_version': 4, 'scope': override,
                                 'files': [dict(row) for row in order['files']]}
                        retain_unselected_layout(order, state, override)
                        order['untouched_files'] = scope_rules.untouched_ids(order['files'], override)
            state = sessions.import_order(state["session_id"], order, preserve_scope=preserve_scope, save=False)
            options['approved_state'] = state
        else:
            state = sessions.load(args.session)
            check_draft_root(args.root, state["root"])
            mapping_state = state
        operation = (order or {}).get("operation", "organize")
        action = "organize" if args.only_organize else getattr(args, "action", None) or (order or {}).get("action", "package")
        colors = None
        if 'scope' in options and action != 'organize' and workbook:
            scope = scope_rules.normalize(state['scope'] if options['scope'] is None else options['scope'],
                                          state, nonempty=True)
            colors = {row['color'] for row in state['files']
                      if row['position'] is not None and scope_rules.includes(scope, row['color'])}
        mapping, digest = retained_draft_mapping(sessions, mapping_state, args.mapping, args.sku,
                                                sheet=args.sheet, colors=colors)
        if hasattr(args, "output_root"):
            from output_mapping import confirmed_output_id

            options["output_root"] = args.output_root or (order or {}).get("output_root")
            if action != "organize":
                options["expected_output_id"] = confirmed_output_id(order, args.output_root)
        elif action != "organize" and order and "output_root_id" in order:
            raise InputError("此确认清单指定了输出目录，请使用新版图序 CLI 执行")
        return pipeline.prepare(state["session_id"], action, operation=operation, targets=targets,
                                mapping_override=mapping, mapping_path=args.mapping, expected_mapping_sha256=digest,
                                **options)


def undo_target(workspace, task, record):
    require((task is None) != (record is None) and (task or record), "undo 需要 --task 或 --record，二选一")
    if task is not None:
        return task, None
    path = Path(record).resolve()
    data = load_json(path)
    require(isinstance(data, dict) and type(data.get("format_version")) is int, "不是受支持的改名记录")
    if data.get("format") == "glassbox-organize-record" and data.get("format_version") == 3:
        job_id = path.parent.name
        require(path == workspace / "tasks" / job_id / "organize-record.json", "改名记录不属于当前工作区的整理批次")
        return job_id, None
    require(data.get("format") == "glassbox-rename-record" and data["format_version"] == 1, "不是受支持的改名记录")
    return None, path


def legacy_rename_owner(path, task, record):
    """Reject contradictory metadata. An older interrupted record may have no ownership receipt."""
    job = path.parent
    require(isinstance(task, dict) and isinstance(record, dict)
            and record.get('format') == 'glassbox-rename-record' and record.get('format_version') == 1
            and task.get('task_id') == job.name and task.get('output') == str(job)
            and task.get('root') == record.get('root') and task.get('root')
            and task.get('status') in {'prepared', 'renamed', 'rename-failed', 'undone'}
            and task.get('rename_record', str(path)) == str(path)
            and record.get('task_id', job.name) == job.name
            and 'package_confirmation' not in task, '旧改名记录与本批任务日志不一致')
    if 'task_id' not in record:
        # Older records lack a job ID. A frozen handoff independently identifies the
        # approved files and their resulting names, even when two jobs shared a root.
        if task.get('rename_record') == str(path) and task.get('input_order_sha256') and (
                task['input_order_sha256'] == record.get('input_order_sha256')):
            return True
        handoff = path.with_name('order-after-rename.json')
        require(task.get('order', str(handoff)) == str(handoff), '旧改名交接清单与本批任务日志不一致')
        if task.get('rename_record') != str(path) or not handoff.is_file():
            return False
        original = rename_files.checked_rename_order(path, record)
        entries = record['entries']
        expected = rename_files.rebind_order(original, {row['old']: row['new'] for row in entries})
        expected['rename_record'] = str(path)
        with_ids = rename_files.bind_renamed_files(expected, entries, 'new')
        require(rename_files.matches_order_handoff(load_json(handoff), with_ids, expected, original.get('ui')),
                '旧改名交接清单与本批任务日志不一致')
    return True


def undo_rename_record(path, workspace):
    path = Path(path).resolve()
    task_path = path.with_name('task.json')
    if path.name != 'rename-record.json' or path.parent.parent != Path(workspace) / 'tasks' or not task_path.exists():
        result = rename_files.undo(path)
    else:
        root = Path(load_json(path)['root']).resolve()
        with source_transaction(root), task_transaction(task_path):
            task = load_json(task_path)
            record = load_json(path)
            require(Path(record['root']).resolve() == root, '改名记录的原图目录已变化')
            owned = legacy_rename_owner(path, task, record)
            result = rename_files.undo(path)
            restored = str(path.with_name("order-restored.json"))
            if owned and (task.get("status") != "undone" or task.get("restored_order") != restored):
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


def status_catalog(sessions, *, pointer_only=False):
    try:
        if pointer_only:
            path = sessions.workspace / "catalog-current.json"
            value = load_json(path) if path.exists() else None
            if value is not None:
                require(isinstance(value, dict) and isinstance(value.get("version"), str), "默认报告版本记录无效")
                sessions.catalog_public(value["version"])
            version = value and value["version"]
        else:
            value = sessions.catalog_public()
            version = value["version"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"catalog": None, "catalog_warning": f"默认商品报告暂时无法读取：{exc}"}
    result = {"catalog": value}
    if not version:
        result["catalog_warning"] = "当前未启用默认商品报告"
    return result


def refresh_legacy_task(path, task):
    record_path = path.with_name("rename-record.json")
    if not record_path.is_file():
        return refresh_legacy_package_task(path, task)
    root = Path(task["root"]).resolve()
    with source_transaction(root, required=False) as claimed:
        if not claimed:
            return task
        record = load_json(record_path)
        require(legacy_rename_owner(record_path, task, record), '旧改名记录缺少本批归属依据，请核对批次')
        status = record["status"]
        refreshed = dict(task, rename_record=str(record_path))
        if status == "undone":
            undo_rename_record(record_path, path.parents[2])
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


def uses_legacy_parser(argv):
    """Recognize old commands after any leading global workspace option."""
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--workspace":
            index += 2
        elif arg.startswith("--workspace="):
            index += 1
        else:
            if arg == "--":
                arg = argv[index + 1] if index + 1 < len(argv) else None
            return arg in {"catalog", "page", "check", "rename", "package"}
    return False


def require_only_arguments(parser, args, allowed, message):
    permitted = {"command", "workspace", *allowed}
    extras = ["--" + name.replace("_", "-") for name, value in vars(args).items()
              if name not in permitted and value != parser.get_default(name)]
    require(not extras, message + "、".join(extras))


def require_frozen_preview_arguments(parser, args):
    require_only_arguments(parser, args, {"preview_id"}, "按预览编号执行不能同时指定 ")


DRAFT_PLAN_ARGUMENTS = {"root", "session", "order", "action", "only_organize", "output_root",
                        "mapping", "sheet", "sku", "color", "all_colors", "slot"}

# These commands stage or write files or change a saved selection. Each uses
# only the arguments defining that operation, even when the shared parser
# also knows another command's source directory, color or slot flags.
FILE_COMMAND_ARGUMENTS = {
    "merge-preview": {"folder", "output_root", "session"},
    "suffix-preview": {"root", "suffix", "session"},
    "open": {"root", "resume", "confirm_reorder"},
    "confirm-product": {"session", "revision", "sku"},
    "report-preview": {"source", "sheet", "sku_column", "asin_column"},
    "report-apply": {"preview_id"},
    "switch-apply": {"session", "version", "revision"},
    "preview": DRAFT_PLAN_ARGUMENTS,
    "run": DRAFT_PLAN_ARGUMENTS,
    "slot-preview": DRAFT_PLAN_ARGUMENTS,
    "slot-run": DRAFT_PLAN_ARGUMENTS,
    "export": {"session", "output"},
    "output-preview": {"task"},
    "catalog": {"source", "sheet", "sku_column", "asin_column", "incremental"},
    "check": {"root", "order"},
    "rename": {"root", "order"},
    "package": {"root", "order", "sku", "mapping", "sheet", "slots", "mode"},
    "page": {"output"},
}


def check_command_arguments(parser, args, *, status_filters=()):
    from path_identity import local_input_path
    for field in ('root', 'source', 'order', 'mapping', 'slots', 'record', 'output_root', 'output', 'workspace', 'runtime'):
        value = getattr(args, field, None)
        if value is not None:
            require(str(value).strip(), '--' + field.replace('_', '-') + ' 路径不能为空')
            local_input_path(value)
    for folder in getattr(args, 'folder', None) or ():
        require(folder.strip(), '--folder 路径不能为空')
        local_input_path(folder)
    if args.command == 'status':
        require_only_arguments(parser, args, status_filters, 'status 不支持这些选项：')
    if args.command == 'open':
        require(args.root, 'open 需要 --root')
        require(args.sku is None, 'open 不支持 --sku。请打开目录后使用最新版 confirm-product 确认本任务的款号')
    elif args.command == 'output-package':
        require_frozen_preview_arguments(parser, args)
        require(args.preview_id, 'output-package 需要 --preview-id 指定已确认的成品预览')
    elif args.command in {'retry', 'undo', 'prep-undo'}:
        allowed = {'task', 'record'} if args.command == 'undo' else {'task'}
        require_only_arguments(parser, args, allowed, '此操作使用原批次的完整范围，不能同时指定 ')
    if args.command in {'run', 'slot-run'} and getattr(args, 'preview_id', None) is not None:
        return  # The frozen-preview handler checks every option against the original plan.
    allowed = FILE_COMMAND_ARGUMENTS.get(args.command)
    if args.command == 'settings' and args.output_root is not None:
        allowed = {'output_root'}
    if allowed is not None:
        require_only_arguments(parser, args, allowed, args.command + ' 不支持这些选项：')


def start_retained_preview(parser, args, pipeline, versions):
    require_frozen_preview_arguments(parser, args)
    plan = pipeline.preview(args.preview_id)
    require(isinstance(plan, dict) and plan.get("preview_id") == args.preview_id, "预览编号与记录不一致")
    require(plan.get("tool_version") in versions, "预览版本与当前命令不匹配，请使用对应版本或重新预览")
    require(plan.get("operation") in {"organize", "rename-only"}, "预览操作类型不匹配")
    return pipeline.start(args.preview_id, background=False)


def print_execution_result(result, command):
    status = result.get('status') or ''
    running = False
    if status and command in {'run', 'slot-run', 'merge-run', 'suffix-run', 'retry', 'output-package'}:
        from pipeline_v3 import batch_is_running
        running = batch_is_running(result)
    if running:
        result = {**result, 'message': '本批仍在运行，请稍后查询批次状态。'}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if running or status.endswith('failed') else 0


def require_mapping_sheet_option(args, report_command, mapping_commands):
    if args.sheet is not None and args.command != report_command:
        require(args.command in mapping_commands and args.sheet and args.mapping
                and Path(args.mapping).suffix.lower() == '.xlsx', '--sheet 仅用于报告或指定临时 XLSX 映射的工作表')


def main(argv=None, *, allow_direct_catalog=True):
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
    try:
        check_command_arguments(parser, args)
        from path_identity import local_input_path
        workspace = local_input_path(args.workspace)
        require(args.record is None or args.command == "undo", "--record 仅用于 undo")
        require(args.command == "catalog" or all(value is None for value in (args.sku_column, args.asin_column)),
                "这些报告字段选项仅用于 catalog --incremental")
        require_mapping_sheet_option(args, 'catalog', {'package', 'preview', 'run'})
        if args.command == "serve":
            from local_app_v3 import serve
            serve(workspace, port=args.port, runtime=args.runtime)
            return 0
        elif args.command in {"preview", "run"}:
            from session_v3 import Sessions
            from pipeline_v3 import Pipeline

            sessions = Sessions(workspace)
            pipeline = Pipeline(sessions)
            plan = retained_prepare(sessions, pipeline, args, order_versions={3})
            result = pipeline.start(plan["preview_id"], background=False) if args.command == "run" else plan
            if args.command == "run":
                return print_execution_result(result, args.command)
        elif args.command == "retry":
            from session_v3 import Sessions
            from pipeline_v3 import Pipeline
            require(args.task, "retry 需要 --task 批次 ID")
            result = Pipeline(Sessions(workspace)).retry_package(args.task, background=False)
            return print_execution_result(result, args.command)
        elif args.command == "export":
            from rename_files import export_draft
            from session_v3 import Sessions
            require(args.session and args.output, "export 需要 --session 任务 ID 和 --output 路径")
            sessions = Sessions(workspace)
            export_draft(sessions, args.session, args.output)
            result = {"status": "passed", "order": str(Path(args.output).resolve())}
        elif args.command == "catalog":
            require(args.incremental or allow_direct_catalog,
                    "更新完整商品报告请先用 report-preview --source 预览，再用 report-apply --preview-id 确认。"
                    "仅在明确追加或更新部分 SKU 时使用 catalog --incremental。")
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
            page_directory = LOCAL_DIRECTORY if workspace == DEFAULT_WORKSPACE.resolve() else workspace / "exports"
            output = Path(args.output) if args.output else page_directory / "legacy-page.html"
            catalog_data.publish_page(template, output, data, workspace=workspace)
            result = {"status": "passed", "page": str(output.resolve()), "catalog_version": data["version"], "sha256": sha256(output)}
        elif args.command == "undo":
            job_id, record = undo_target(workspace, args.task, args.record)
            if job_id:
                from session_v3 import Sessions
                from pipeline_v3 import Pipeline
                state = Pipeline(Sessions(workspace)).undo(job_id)
                print(json.dumps({"status": "undone", "session_id": state["session_id"], "root": state["root"]}, ensure_ascii=False, indent=2))
                return 0
            result = undo_rename_record(record, workspace)
        elif args.command == "status":
            from pipeline_v3 import Pipeline
            from session_v3 import Sessions

            sessions = Sessions(workspace)
            pipeline = Pipeline(sessions)
            def refresh(job_id, task):
                if not job_id.startswith("v3-"):
                    return refresh_legacy_task(pipeline.tasks / job_id / "task.json", task)
                if task.get("version") == "3.0.0" and task.get("operation") != "export-only":
                    return pipeline.task(job_id)
                return task

            warnings = []
            recent_tasks = recent_task_records(pipeline.tasks, refresh, warnings)
            result = {**status_catalog(sessions, pointer_only=True), "recent_tasks": recent_tasks, "recent_sessions": sessions.recent()}
            if warnings:
                result["status_warnings"] = warnings
        else:
            require(args.root and args.order, "需要 --root 原图目录和 --order 已确认清单")
            order, order_sha256 = image_zip.read_verified_input(args.order, load_json)
            require(isinstance(order, dict), "清单必须是一个 JSON 对象")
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
                colors = [group['label'] for group in order.get('groups', [])
                          if isinstance(group, dict) and group.get('order')]
                if args.mapping:
                    product = legacy_package_product(workspace, order, args.sku)
                    mapping_path = Path(args.mapping)
                    exact_product = bool((order.get('product') or '').strip() or order.get('catalog_version'))
                    known_products = ()
                    unbound = not (order.get('product') or '').strip()
                    if product and (mapping_path.suffix.lower() == '.xlsx' or unbound):
                        catalog, _, _ = pinned_catalog(workspace, order, optional=True)
                        if catalog is not None:
                            known_products = catalog['products']
                            if unbound:
                                product = catalog_data.temporary_mapping_product_selector(catalog, product)
                            if order.get('catalog_version'):
                                exact_product = False
                    mapping, mapping_sha256 = image_zip.read_verified_input(
                        mapping_path, image_zip.read_mapping, product, sheet=args.sheet, colors=colors, exact_product=exact_product,
                        known_products=known_products)
                else:
                    data, mapping_path, mapping_sha256 = pinned_catalog(workspace, order)
                    product = legacy_package_product(workspace, order, args.sku, data)
                    require(product, "需要明确款号 --sku 或在网页输入款号后导出的清单")
                    mapping = catalog_data.mapping_for(data, product, colors=colors)
                    if not order.get("catalog_version"):
                        order["catalog_version"] = data["version"]
                if product:
                    order["product"] = product
                slots, slots_sha256 = image_zip.read_verified_input(args.slots, load_json) if args.slots else (None, None)
                digests = {"order": order_sha256, "mapping": mapping_sha256, "slots": slots_sha256}
                plan = image_zip.make_plan(args.root, order, mapping, args.mode, slots)
                image_zip.check_legacy_mapping_asins(workspace, order, plan, args.mapping)
                job, task = new_task(workspace, args.root, order)
                journal = job / 'task.json'
                with worker_claim(journal, 'legacy-package') as claimed:
                    require(claimed, '本批正在打包')
                    rename_files.durable_json(job / "input-order.json", order)
                    if args.sheet is not None:
                        task['mapping_sheet'] = args.sheet
                    task['package_confirmation'] = image_zip.legacy_package_confirmation(order, plan, digests,
                                                                                         mapping_sheet=args.sheet)
                    with task_transaction(journal):
                        rename_files.durable_json(journal, task)
                    try:
                        with source_transaction(args.root):
                            output, report = image_zip.build(
                                args.root, order, mapping, job / "packages", mode=args.mode, slots=slots,
                                order_path=args.order, mapping_path=mapping_path, slots_path=args.slots,
                                input_hashes=digests, legacy_workspace=workspace, mapping_sheet=args.sheet)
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
