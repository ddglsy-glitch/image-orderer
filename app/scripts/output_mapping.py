"""Versioned output admission and verification of older frozen ASIN mappings."""

from pathlib import Path

import asin_ownership
import catalog_data
import image_zip
import scope_v32 as scopes
from image_zip import InputError, load_json, require
from picture_move import hold_directory
from path_identity import local_input_path, named_path
from session_v3 import DraftUnavailable, identity, read_draft_record, require_output_outside_sources
from session_v33 import Sessions as ProvenanceSessions


OUTPUT_PREVIEW_REVISION = 20
RETAINED_OUTPUT_VERSIONS = {'3.1.0', '3.2.1'}


def confirmed_output_id(order, override):
    if not order or 'output_root_id' not in order:
        return None  # Older ordinary confirmations only recorded a path.
    saved = order.get('output_root')
    require(isinstance(saved, str) and Path(saved).is_absolute(), '确认清单缺少有效输出目录')
    if override:
        chosen = local_input_path(override)
        if named_path(Path(override).absolute()) != named_path(Path(saved)):
            try:
                original = local_input_path(saved)
            except InputError:
                return None  # A new local destination need not probe the old network drive.
            if named_path(chosen) != named_path(original):
                return None
    expected = order['output_root_id']
    require(isinstance(expected, list) and len(expected) == 2 and all(type(n) is int for n in expected),
            '确认清单的输出目录身份无效，请重新预览')
    return expected


def preview_output_id(root, expected=None):
    observed = identity(root)
    require(expected is None or observed == expected, '输出目录已变化，请重新预览')
    return observed


def output_directory_id(plan, *, allow_legacy=False):
    root = Path(plan['output_root'])
    require(local_input_path(root) == root and root.is_dir(), '输出目录已变化，请重新预览')
    current = identity(root)
    if 'output_root_id' in plan:
        require(plan['output_root_id'] == current, '输出目录已变化，请重新预览')
    else:
        require(allow_legacy and (plan.get('output_preview_revision') or 0) < 13,
                '旧输出预览没有目录身份，请重新预览')
    return current


def hold_output_directory(plan, *, allow_legacy=False):
    return hold_directory(Path(plan['output_root']), output_directory_id(plan, allow_legacy=allow_legacy),
                          '输出目录已变化，请重新预览')


def current_output_preview(pipeline, plan):
    revision = getattr(pipeline, 'output_preview_revision', None)
    return (revision is not None and plan.get('tool_version') == pipeline.version
            and plan.get('output_preview_revision') == revision)


def require_current_output_preview(pipeline, plan):
    require(current_output_preview(pipeline, plan), '旧版本的输出预览尚未执行，请用当前版本重新预览并核对 ASIN')


def validate_reviewed_mapping(pipeline, task):
    slot_export = task.get('operation') == 'export-only'
    plan_name = 'plan-v33.json' if slot_export else 'plan-v3.json'
    job = pipeline.task_path(task['task_id'])
    plan = load_json(job / plan_name)
    frozen = plan if slot_export else plan['before']
    require(plan['job_id'] == task['task_id'] and plan['session_id'] == task['session_id']
            and plan['root'] == task['root'] and plan['delivery_root'] == task['delivery_root']
            and plan['output_mode'] == 'images' and frozen['product'] == task['product']
            and frozen['catalog_version'] == task['catalog_version'],
            '已生成图片与本批的原输出计划不一致，请重新预览并核对 ASIN')
    require_output_outside_sources(plan['output_root'], plan['root'], plan.get('allowed_roots', ()))
    state, selected_ids = reviewed_product_state(pipeline, task, plan, slot_export, frozen)
    if not (current_output_preview(pipeline, plan)
            or (plan.get('tool_version') == task.get('version') in RETAINED_OUTPUT_VERSIONS
                and plan.get('output_preview_revision') == pipeline.output_preview_revision)):
        exact_excel = False
        mapping_state = state
        if slot_export:
            pinned = pipeline.sessions.workspace / 'catalogs' / str(task['catalog_version']) / 'catalog.json'
            if local_input_path(plan['catalog_file']) != local_input_path(pinned):
                # Old slot plans did not record exact-product evidence. The
                # original draft revision can still supply it if it exists.
                try:
                    draft = read_draft_record(pipeline.sessions.file(task['session_id']))
                except DraftUnavailable:
                    draft = {}
                if all(draft.get(key) == frozen[key] for key in ('root', 'product', 'catalog_version', 'revision')):
                    mapping_state = draft
                else:
                    exact_excel = True
        pipeline.validate_previous_mapping(plan, mapping_state, exact_excel=exact_excel)
    conflicts = state.get('drop_product_conflicts') or (state.get('product_proof') or {}).get('drop_product_conflicts')
    if conflicts:
        products = '、'.join(sorted({item['product'] for item in conflicts}, key=str.casefold))
        raise InputError(f'补图来源款号与当前款号不同（{products}），请核对款号后重新生成 ASIN 图片')
    pipeline.product_provenance.check_retry_product(state, plan.get('created_at') or task.get('created_at'),
                                                    selected_ids=selected_ids)


def reviewed_product_state(pipeline, task, plan, slot_export, frozen):
    if not slot_export:
        state = task.get('export_snapshot', frozen)
        return state, {row['id'] for row in plan['summary'] if row.get('slot')}

    state = {**frozen, 'files': plan['source_files'], 'extra_colors': [],
             'archive_roots': plan['allowed_roots'][1:]}
    selected_ids = {row['id'] for row in state['files']}
    if 'review_product_evidence' in plan:
        state.update(plan['review_product_evidence'])
        return state, selected_ids

    # Retained slot plans already bind the selected rows. Recover an older
    # manual choice only if it predates the plan and covers these same photos.
    try:
        old = read_draft_record(pipeline.sessions.file(task['session_id']))
    except DraftUnavailable:
        old = {}
    if all(old.get(key) == state[key] for key in ('root', 'product', 'catalog_version')):
        proof = old.get('product_proof')
        if proof and proof['kind'] == 'manual' and proof['confirmed_at'] <= plan['created_at']:
            accepted = {(tuple(row['file_id']), row['size'], row['sha256']) for row in proof['files']}
            if all((tuple(row['file_id']), row['size'], row['sha256']) in accepted for row in state['files']):
                state['product_proof'] = proof
        if old.get('exact_product_catalog_version'):
            state['exact_product_catalog_version'] = old['exact_product_catalog_version']
    return state, selected_ids


def selected_asins(sessions, state, mapping, rows, scope, *, temporary, previous_plan=None):
    """Use the same scoped mapping for previews, delivery targets and legacy rechecks."""
    by_color = {}
    for row in rows:
        by_color.setdefault(row['color'], []).append(row['id'])
    groups = [{'label': label, 'order': ids} for label, ids in by_color.items()]
    if hasattr(sessions, 'check_mapping_colors'):
        sessions.check_mapping_colors(state, mapping, list(by_color), '临时映射' if temporary else '商品报告')
    normalized = scopes.normalize_mapping(mapping, groups, scope)
    if previous_plan is not None:
        approved = scopes.normalize_mapping(previous_plan['mapping'], groups, scope)
        require({c: set(asins) for c, asins in approved.items()} == {c: set(asins) for c, asins in normalized.items()},
                '原批次的 ASIN 与重新核对结果不同')
    selected = {color: normalized[image_zip.color_key(color)] for color in by_color}
    asin_ownership.require_saved_ownership(sessions.workspace, state['catalog_version'], state['product'], selected)
    if not temporary:
        return selected, []
    catalog = sessions.catalog(state['catalog_version'])
    return selected, catalog_data.require_temporary_asin_ownership(catalog, state['product'], selected)


def validate_previous_mapping(pipeline, plan, state, *, exact_excel=False):
    if current_output_preview(pipeline, plan):
        return
    sessions = pipeline.sessions
    provenance = sessions if isinstance(sessions, ProvenanceSessions) else ProvenanceSessions(sessions.workspace)
    try:
        slot_export = plan.get('operation') == 'export-only'
        rows = plan['source_files'] if slot_export else [row for row in plan['summary'] if row.get('slot')]
        colors = list(dict.fromkeys(row['color'] for row in rows))
        require(colors, '批次没有可核对的颜色')
        scope = {'mode': 'colors', 'colors': colors} if slot_export else plan.get('scope', scopes.ALL)
        frozen = plan.get('before', state)
        product = plan.get('product', frozen['product'])
        version = plan.get('catalog_version', frozen['catalog_version'])
        path = local_input_path(plan['catalog_file'])
        require(image_zip.local_input_digest(path) == plan['mapping_sha256'], '映射数据发生变化')
        pinned = sessions.workspace / 'catalogs' / str(version) / 'catalog.json'
        is_pinned_report = path == local_input_path(pinned)
        if is_pinned_report:
            mapping = scopes.mapping_for(sessions.catalog(version), product, scope, colors)
        elif path.suffix.lower() == '.xlsx':
            exact, known = True, ()
            if version:
                catalog = sessions.catalog(version)
                approved_state = {**frozen, 'product': product, 'catalog_version': version}
                product, exact = provenance.excel_mapping_product(approved_state, catalog)
                if not exact and state['product'] == product and state['catalog_version'] == version:
                    _, exact = provenance.excel_mapping_product(state, catalog)
                known = catalog['products']
            mapping = image_zip.read_mapping(path, product, sheet=plan.get('mapping_sheet'),
                                             exact_product=exact or exact_excel, colors=colors,
                                             known_products=known)
        else:
            mapping = image_zip.read_mapping(path)
        selected_asins(provenance, {**frozen, 'product': product, 'catalog_version': version}, mapping, rows, scope,
                       temporary=not is_pinned_report, previous_plan=plan)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError(f'旧批次的 ASIN 映射无法核验（{exc}），请用当前版本重新预览；已整理的图片可按位置生成') from exc
