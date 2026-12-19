"""Explicit SKU choices, scoped to a report and frozen before an output preview."""
from copy import deepcopy
import hashlib
import json
import re

import catalog_data
import image_zip
import scope_v32 as scopes
from image_zip import color_key, color_spelling, load_json, require
from path_identity import local_input_path
from rename_files import create_owned_json, durable_json, valid_name
from session_v3 import empty_catalog, slot
from task_journal import claim_transition, read_task, transaction


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def saved_path(workspace, version, product):
    return local_input_path(workspace / 'sku-mappings' / (_digest([version, product]) + '.json'))


def saved_mapping(workspace, catalog, product):
    path = saved_path(workspace, catalog['version'], product)
    if not path.exists():
        return None
    value = load_json(path)
    require(value['product'] == product and value['version'] == catalog['version']
            and value['checksum'] == _digest({k: v for k, v in value.items() if k != 'checksum'}),
            '已保存的 ASIN 对应表有变化，请重新核对')
    return value


def _asin(value):
    require(isinstance(value, str) and re.fullmatch(r'[0-9a-zA-Z]{10}', value.strip()),
            f'ASIN 需要 10 位英文字母或数字：{value}')
    return value.strip().upper()


def group_items(items):
    """T02 alternatives are one decision. Unknown-size SKUs remain distinct."""
    groups = {}
    for item in items:
        color, size = item.get('color') or '', item.get('size') or ''
        key = (color_spelling(color), size.upper(), '' if color and size else item['seller_sku'])
        group = groups.setdefault(key, {'id': _digest(key), 'color': color, 'size': size,
                                        'reason': item['reason'], 'candidates': []})
        candidate = {'sku': item['seller_sku'], 'asin': item['asin']}
        if item.get('shared_child'):
            candidate['covered'] = True
        if candidate not in group['candidates']:
            group['candidates'].append(candidate)
    return list(groups.values())


def _parent(catalog, product):
    rows = [row for row in catalog.get('records', ()) if row['seller_sku'] == product
            and row.get('sku_role') in (None, 'parent') and not row['spu']]
    asins = {row['asin'] for row in rows}
    if catalog.get('source', {}).get('mode') == 'incremental':
        asins.update(item['asin'] for item in catalog['issues'] if item.get('seller_sku') == product)
    if rows and len(asins) == 1 and all(row['usable'] for row in rows):
        return next(iter(asins))
    return None


def product_data(workspace, catalog, product):
    saved = saved_mapping(workspace, catalog, product)
    if saved:
        return saved
    if catalog['version'] and catalog.get('cleaner_schema', 0) < catalog_data.SKU_RULES_SCHEMA:
        # An older snapshot can still use its original validated workflow.
        return None
    mapping = catalog_data.confirmed_mapping(catalog, product) if catalog['version'] else {}
    pending = group_items(catalog_data.review_items(catalog, product)) if catalog['version'] else []
    return {'version': catalog['version'], 'product': product, 'mapping': mapping,
            'pending': pending, 'parent_asin': _parent(catalog, product)}


def _draft(pipeline, data):
    sessions = pipeline.sessions
    state = sessions.load(data['session_id'])
    require(state['session_id'] not in sessions.busy and state['revision'] == data['revision'],
            '任务正在处理或排图已变化，请重新打开核对')
    return state


def _photo_selection(pipeline, state, data):
    if 'slots' in data:
        _, _, photos, _ = pipeline.exports.selection(state, data.get('colors'), data['slots'])
    else:
        scope = scopes.normalize(data.get('scope', state['scope']), state, nonempty=True)
        photos = [r for r in state['files'] if r['position'] and scopes.includes(scope, r['color'])]
    return [{'id': r['id'], 'color': r['color'], 'slot': slot(r['position']), 'sha256': r['sha256'],
             'file_id': r['file_id']} for r in photos if r['color']]


def _continuation(pipeline, state, task_id):
    require(task_id == state.get('last_output_job'), '已有新的出图批次，请从最近成果继续')
    task = pipeline.task(task_id)
    require(task['session_id'] == state['session_id'] and task['status'] in ('packaged', 'images-ready')
            and task.get('pending_count') and task['product'] == state['product']
            and task['catalog_version'] == state['catalog_version'], '本批次无法直接补生成，请核对款号和报告')
    name = 'plan-v33.json' if task.get('operation') == 'export-only' else 'plan-v3.json'
    plan = load_json(pipeline.task_path(task_id) / name)
    require(plan['job_id'] == task_id and plan['session_id'] == state['session_id'], '原批次记录不一致')
    previous = plan['sku_review']
    actual = _photo_selection(pipeline, state, {'scope': scopes.ALL})
    require(all(photo in actual for photo in previous['photos']), '原批次图片、颜色或位置已变更，请重新预览出图')
    return previous


def _without_delivered(mapping, delivered):
    return {label: [asin for asin in asins if asin not in delivered]
            for label, asins in mapping.items() if any(a not in delivered for a in asins)}


def _context(pipeline, data):
    sessions = pipeline.sessions
    state = _draft(pipeline, data) if data.get('session_id') else None
    if state:
        product = state['product'] or data.get('product', '').strip()
        catalog = sessions.catalog(state['catalog_version']) if state['catalog_version'] else empty_catalog()
    else:
        product = data['product'].strip()
        catalog = sessions.catalog()
        require(catalog.get('version'), '请先导入商品报告')
    require(isinstance(product, str) and product, '请输入款号，再点「调整 ASIN」')
    if state and not state['product'] and any(code.casefold() == product.casefold() for code in catalog['products']):
        product = catalog_data.resolve_product(catalog, product)
    valid_name(product)
    base = product_data(sessions.workspace, catalog, product)
    if base is None:
        require(not data.get('manual') and state, '该任务使用旧版商品报告，请重新导入并切换报告后调整 ASIN')
        return state, catalog, None
    photos = []
    delivered = []
    if state:
        if data.get('resume_task'):
            prior = _continuation(pipeline, state, data['resume_task'])
            photos, delivered = prior['photos'], prior['delivered']
            if base.get('checksum') == prior.get('saved_checksum'):
                base = {**prior['selection'], 'checksum': base.get('checksum')}
        else:
            photos = _photo_selection(pipeline, state, data)
    colors = list(dict.fromkeys(row['color'] for row in photos))
    mapping = base['mapping']
    pending = list(base['pending'])
    known = {color_spelling(c) for c in mapping} | {color_spelling(row['color']) for row in pending}
    for color in colors:
        if color_spelling(color) not in known:
            pending.append({'id': _digest(['empty', color]), 'color': color, 'size': '',
                            'reason': '该颜色尚无可用 ASIN', 'candidates': []})
    # Always surface exceptions elsewhere on this style, without adding any photos to the selection.
    result = {**base, 'colors': colors, 'photos': photos, 'pending': pending, 'delivered': delivered,
              'saved_checksum': base.get('checksum'), 'session_id': state['session_id'] if state else None,
              'revision': state['revision'] if state else None}
    result['token'] = _digest(result)
    return state, catalog, result


def inspect(pipeline, data):
    with pipeline.sessions.lock:
        _, _, context = _context(pipeline, data)
        if context is None:
            return {'needed': False}
        return {'needed': bool(context['pending'] or data.get('manual') or data.get('resume_task')),
                'saved': bool(context.get('saved_checksum')),
                **{key: context[key] for key in ('token', 'product', 'colors', 'pending', 'parent_asin', 'mapping',
                                                'version', 'delivered')}}


def _validate_parent(catalog, product, parent):
    for row in catalog.get('records', ()):
        if row['asin'] == parent and row.get('sku_role') in {'parent', 'child'}:
            require(row['seller_sku'] == product and not row['spu'], f'父 ASIN {parent} 已关联其他 SKU，请核对')
    require(not any(row['asin'] == parent for row in catalog.get('sku_conflict_asin_claims', ())),
            '父 ASIN 与其他子体存在冲突')


def _answers(catalog, context, data):
    choices = data.get('answers', {})
    require(isinstance(choices, dict) and choices.keys() <= {r['id'] for r in context['pending']},
            '待确认 SKU 已变化，请重新预览')
    product = context['product']
    mapping = deepcopy(context['mapping'])
    removed = data.get('remove', [])
    require(isinstance(removed, list) and set(removed) <= {a for values in mapping.values() for a in values},
            '待调整的 ASIN 列表已经变化，请重新核对')
    if removed:
        mapping = _without_delivered(mapping, set(removed))
    parent = context['parent_asin']
    if data.get('parent_asin'):
        proposed = _asin(data['parent_asin'])
        require(not parent or proposed == parent, '父 ASIN 与当前商品报告不符')
        _validate_parent(catalog, product, proposed)
        parent = proposed
    remaining = []
    require(isinstance(data.get('extra', []), list), '请核对补录格式')
    additions = list(data.get('extra', []))
    for row in context['pending']:
        answer = choices.get(row['id'])
        require(answer is None or isinstance(answer, dict), '请核对该项的选择')
        if not answer:
            remaining.append(row)
        elif answer.get('skip') is True:
            continue
        else:
            additions.append({**answer, 'size': row['size']})
    labels = {color_spelling(c): c for c in [*context['colors'], *mapping]}
    sizes = {}
    for row in catalog.get('records', ()):
        if row.get('size') and (row['spu'] or row.get('variant_product')) == product:
            sizes.setdefault(row['asin'], set()).add(row['size'].upper())
    submitted_sizes = {}
    for addition in additions:
        require(isinstance(addition, dict) and isinstance(addition.get('color'), str), '请为子体填写颜色')
        raw = addition['color'].strip()
        require(color_key(raw), '请选择或填写对应颜色')
        color = labels.setdefault(color_spelling(raw), raw)
        asin = _asin(addition['asin'])
        require(isinstance(addition.get('size', ''), str), '尺码格式无效')
        size = addition.get('size', '').strip().upper()
        require(not size or asin not in sizes or size in sizes[asin], f'ASIN {asin} 对应的尺码与 {size} 不符')
        if size:
            require(submitted_sizes.setdefault((color, size), asin) == asin,
                    f'{color} / {size} 同时填写了不同 ASIN，请保留一个')
        require(asin != parent, '父 ASIN 不能用作子体')
        values = mapping.setdefault(color, [])
        if asin not in values:
            values.append(asin)
    remaining = [r for r in remaining if r['candidates'] or not any(
        color_spelling(label) == color_spelling(r['color']) for label in mapping)]
    seen = {}
    for color, asins in mapping.items():
        for asin in asins:
            require(asin != parent, '父 ASIN 不能用作子体')
            require(seen.setdefault(asin, color) == color, f'同一 ASIN {asin} 不能分配到多个颜色')
    catalog_data.require_temporary_asin_ownership(catalog, product, mapping)
    return {'version': context['version'], 'product': product, 'parent_asin': parent,
            'mapping': mapping, 'pending': remaining}


def _store(workspace, context, selection):
    path = saved_path(workspace, selection['version'], selection['product'])
    path.parent.mkdir(parents=True, exist_ok=True)
    with transaction(path):
        old = load_json(path) if path.exists() else {}
        require(old.get('checksum') == context.get('saved_checksum'), '其他窗口已调整 ASIN，请重新核对')
        checksum = _digest(selection)
        durable_json(path, {**selection, 'checksum': checksum})
    return checksum


def _stage(workspace, context, selection, saved_checksum):
    # An immutable choice is separate from a reusable mapping, which can be edited later.
    receipt = {key: context[key] for key in ('session_id', 'revision', 'photos', 'delivered')}
    receipt.update(selection=selection, saved_checksum=saved_checksum)
    review_id = _digest(receipt)
    path = local_input_path(workspace / 'sku-reviews' / (review_id + '.json'))
    path.parent.mkdir(parents=True, exist_ok=True)
    with transaction(path):
        if path.exists():
            require(load_json(path) == receipt, '本次 ASIN 记录已变化，请重新核对')
        else:
            create_owned_json(path, receipt)
    return review_id


def choose(pipeline, data):
    sessions = pipeline.sessions
    with sessions.lock:
        state, catalog, context = _context(pipeline, data)
        require(context and data.get('token') == context['token'], '报告、排图或已保存的 ASIN 已变化，请重新核对')
        selection = _answers(catalog, context, data)
        require(selection['mapping'], '请至少确认一个子 ASIN')
        if data.get('resume_task'):
            require(state, '补生成需要原任务')
            colors = {color_spelling(label) for label in context['colors']}
            outstanding = [r for r in selection['pending'] if not r['color'] or color_spelling(r['color']) in colors]
            has_new = any(color_spelling(label) in colors for label in
                          _without_delivered(selection['mapping'], context['delivered']))
            require(has_new or not outstanding, '请先为待补项选择 ASIN，或明确选择忽略')
        checksum = context['saved_checksum']
        if data.get('save') is True:
            checksum = _store(sessions.workspace, context, selection)
        if not state:
            require(data.get('save') is True, '请先保存该款 ASIN')
            return {'saved': True, 'pending_count': len(selection['pending'])}
        if data.get('resume_task') and not has_new:
            # All remaining rows were explicitly dismissed or already covered.
            path = pipeline.task_path(data['resume_task']) / 'task.json'
            task = read_task(path)
            require(task['session_id'] == state['session_id'] and task['status'] in ('packaged', 'images-ready'),
                    '原批次状态已变化，请刷新')
            claim_transition(path, task, {**task, 'pending_count': 0}, durable_json)
            return {'complete': True, 'pending_count': 0}
        if not state['product']:
            state = sessions.confirm_review_product(state, selection['product'])
            context['revision'] = state['revision']
        review_id = _stage(sessions.workspace, context, selection, checksum)
        return {'review_id': review_id, 'revision': state['revision'], 'product': state['product'],
                'pending_count': len(selection['pending'])}


def reviewed_output(pipeline, data, options):
    """Resolve a user's explicit choices before the original scope is used for any image operation."""
    state = _draft(pipeline, data)
    code = data['review_id']
    require(isinstance(code, str) and re.fullmatch('[0-9a-f]{64}', code), '无效的 ASIN 核对编号')
    workspace = pipeline.sessions.workspace
    path = local_input_path(workspace / 'sku-reviews' / (code + '.json'))
    receipt = load_json(path)
    selection = receipt['selection']
    require(_digest(receipt) == code and receipt['session_id'] == state['session_id']
            and receipt['revision'] == state['revision'] and selection['version'] == state['catalog_version']
            and selection['product'] == state['product'], '排图或商品报告已变化，请重新核对 ASIN')
    if data.get('resume_task'):
        prior = _continuation(pipeline, state, data['resume_task'])
        require(prior['photos'] == receipt['photos'] and prior['delivered'] == receipt['delivered'], '补生成范围已变化')
        receipt['resume_task'] = data['resume_task']
    else:
        selection_photos = _photo_selection(pipeline, state, data)
        require(not receipt['delivered'] and all(row in receipt['photos'] for row in selection_photos),
                '生成范围已变化，请重新核对 ASIN')
        receipt['photos'] = selection_photos
    mapping = _without_delivered(selection['mapping'], receipt['delivered'])
    labels = {color_spelling(c) for c in mapping}
    selected = list(dict.fromkeys(r['color'] for r in receipt['photos'] if color_spelling(r['color']) in labels))
    require(selected, '本次范围没有新的可出图 ASIN，请核对颜色或补填对应 ASIN')
    if 'slots' in options:
        if data.get('resume_task'):
            options['colors'] = selected
        else:
            chosen, _, _, _ = pipeline.exports.selection(state, options.get('colors'), options['slots'])
            skipped = {row['color'] for row in receipt['photos']} - set(selected)
            options['colors'] = [color for color in chosen if color not in skipped]
    elif len(selected) != len({r['color'] for r in receipt['photos']}):
        options['scope'] = {'mode': 'colors', 'colors': selected}
    mapping_path = path.with_name(_digest(mapping) + '.mapping.json')
    with transaction(mapping_path):
        if not mapping_path.exists():
            create_owned_json(mapping_path, mapping)
        digest = image_zip.local_input_digest(mapping_path)
        require(load_json(mapping_path) == mapping, '已核对的映射文件发生变化，请重新核对')
    options.update(mapping_override=mapping, mapping_path=mapping_path, expected_mapping_sha256=digest,
                   sku_review=receipt)


def use_saved(pipeline, session_id, options, *, by_slot=False):
    """Apply explicit product choices to both desktop and command-line previews."""
    sessions = pipeline.sessions
    if (options.get('mapping_override') is not None or options.get('approved_state') is not None
            or not (sessions.workspace / 'sku-mappings').is_dir()):
        return
    state = sessions.load(session_id)
    if not state['product']:
        return
    catalog = sessions.catalog(state['catalog_version']) if state['catalog_version'] else empty_catalog()
    saved = saved_mapping(sessions.workspace, catalog, state['product'])
    if not saved:
        return
    data = {'session_id': session_id, 'revision': state['revision']}
    if by_slot:
        data.update(colors=options.get('colors'), slots=options.get('slots'))
        options.setdefault('slots', None)
    else:
        data['scope'] = options.get('scope') or state['scope']
    _, _, context = _context(pipeline, data)
    require(not context['pending'], '本款有待确认的 SKU，请在桌面核对后生成，或指定本次映射')
    data['review_id'] = _stage(sessions.workspace, context, saved, saved['checksum'])
    reviewed_output(pipeline, data, options)


def task_review(plan, receipt, asin_by_color):
    delivered = set(receipt['delivered'])
    delivered.update(a for values in asin_by_color.values() for a in values)
    plan['sku_review'] = {**receipt, 'delivered': sorted(delivered)}
    colors = {color_spelling(p['color']) for p in receipt['photos']}
    plan['pending_count'] = sum(not item['color'] or color_spelling(item['color']) in colors
                                for item in receipt['selection']['pending'])


def validate_review(sessions, plan):
    receipt = plan.get('sku_review')
    if not receipt:
        return
    selection = receipt['selection']
    version, product = selection['version'], selection['product']
    catalog = sessions.catalog(version) if version else empty_catalog()
    current = saved_mapping(sessions.workspace, catalog, product)
    require((current or {}).get('checksum') == receipt['saved_checksum'],
            '该款的 ASIN 对应表已更改，请重新预览')
    if previous := receipt.get('resume_task'):
        state = sessions.load(plan['session_id'])
        require(state.get('last_output_job') == previous, '已经有新的出图批次，请重新选择补生成范围')


def resume_preview(pipeline, data):
    with pipeline.sessions.lock:
        state = _draft(pipeline, data)
        prior = _continuation(pipeline, state, data['resume_task'])
        task = pipeline.task(data['resume_task'])
        options = {'slots': list(dict.fromkeys(row['slot'] for row in prior['photos']))}
        reviewed_output(pipeline, data, options)
        # Only the original photo positions can be reused. Do not add newly filled empty slots.
        _, _, selected, _ = pipeline.exports.selection(state, options['colors'], options['slots'])
        require({row['id'] for row in selected} <= {row['id'] for row in prior['photos']},
                '原空位已有新图，请重新选择位置并预览')
        action = 'images' if task['output_mode'] == 'images' else 'package'
        return pipeline.exports.prepare(state['session_id'], action, output_root=task['output_root'],
                                        expected_output_id=task.get('output_root_id'), **options)
