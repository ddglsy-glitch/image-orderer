"""Versioned output admission and verification of older frozen ASIN mappings."""

from pathlib import Path

import image_zip
import scope_v32 as scopes
from image_zip import InputError, load_json, require, sha256
from session_v3 import DraftUnavailable, read_draft_record
from session_v33 import Sessions as ProvenanceSessions


OUTPUT_PREVIEW_REVISION = 6
RETAINED_OUTPUT_VERSIONS = {'3.1.0', '3.2.1'}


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
    if (current_output_preview(pipeline, plan)
            or (plan.get('tool_version') == task.get('version') in RETAINED_OUTPUT_VERSIONS
                and plan.get('output_preview_revision') == pipeline.output_preview_revision)):
        return
    state = task.get('export_snapshot', frozen)
    exact_excel = False
    if slot_export:
        state = {**state, 'files': plan['source_files'], 'extra_colors': []}
        pinned = pipeline.sessions.workspace / 'catalogs' / str(task['catalog_version']) / 'catalog.json'
        if Path(plan['catalog_file']).resolve() != pinned.resolve():
            # Old slot plans did not record exact-product evidence. The
            # original draft revision can still supply it if it exists.
            try:
                draft = read_draft_record(pipeline.sessions.file(task['session_id']))
            except DraftUnavailable:
                draft = {}
            if all(draft.get(key) == frozen[key] for key in ('root', 'product', 'catalog_version', 'revision')):
                state = draft
            else:
                exact_excel = True
    pipeline.validate_previous_mapping(plan, state, exact_excel=exact_excel)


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
        path = Path(plan['catalog_file']).resolve()
        require(sha256(path) == plan['mapping_sha256'], '映射数据发生变化')
        pinned = sessions.workspace / 'catalogs' / str(version) / 'catalog.json'
        if path == pinned.resolve():
            mapping = scopes.mapping_for(sessions.catalog(version), product, scope, colors)
            source = '商品报告'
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
            source = '临时映射'
        else:
            mapping = image_zip.read_mapping(path)
            source = '临时映射'
        provenance.check_mapping_colors({**frozen, 'product': product, 'catalog_version': version},
                                        mapping, colors, source)
        groups = [{'label': color, 'order': [row['id'] for row in rows if row['color'] == color]} for color in colors]
        approved = scopes.normalize_mapping(plan['mapping'], groups, scope)
        rechecked = scopes.normalize_mapping(mapping, groups, scope)
        require({c: set(asins) for c, asins in approved.items()} == {c: set(asins) for c, asins in rechecked.items()},
                '原批次的 ASIN 与重新核对结果不同')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError(f'旧批次的 ASIN 映射无法核验（{exc}），请用当前版本重新预览；已整理的图片可按位置生成') from exc
