"""One explicit scope for layout edits, original-file operations and delivery."""
from __future__ import annotations
import copy
import hashlib
import json

import catalog_data
import image_zip
from image_zip import color_key, require

ALL = {"mode": "all", "colors": []}


def normalize(value=None, state=None, *, nonempty=False):
    value = copy.deepcopy(ALL if value is None else value)
    require(isinstance(value, dict) and value.get('mode') in {'all', 'colors'}, '处理范围无效')
    colors = value.get('colors', [])
    require(isinstance(colors, list) and all(isinstance(c, str) and color_key(c) for c in colors), '处理颜色列表无效')
    if value['mode'] == 'all':
        require(not colors, '全部颜色模式不应同时指定颜色')
        return copy.deepcopy(ALL)
    keys = [catalog_data.color_spelling(c) for c in colors]
    require(len(keys) == len(set(keys)), '处理颜色重复或标准化后有歧义')
    if state is not None:
        known = {}
        for color in [r.get('color') for r in state['files']] + state.get('extra_colors', []):
            if color:
                known.setdefault(catalog_data.color_spelling(color), color)
        resolved = []
        for color, key in zip(colors, keys):
            require(key in known, '本任务找不到唯一颜色：' + color)
            resolved.append(known[key])
        colors = resolved
    require(not nonempty or colors, '请至少选择一个处理颜色')
    return {'mode': 'colors', 'colors': colors}


def includes(scope, color):
    return (scope['mode'] == 'all' or bool(color)
            and catalog_data.color_spelling(color) in {catalog_data.color_spelling(c) for c in scope['colors']})


def untouched_ids(files, scope):
    if scope['mode'] == 'all':
        return []
    colors = {catalog_data.color_spelling(c) for c in scope['colors']}
    return [row['id'] for row in files if not row['color'] or catalog_data.color_spelling(row['color']) not in colors]


def require_assignments(rows):
    # Missing fields must never have the same effect as a deliberate null
    # assignment. An unassigned photo may be moved to the archive on execution.
    require(isinstance(rows, list) and all(isinstance(row, dict) and 'color' in row and 'position' in row
                                           for row in rows), '图片布局不完整，请明确每张图的颜色和位置')


def manifest_scope(data):
    version = data.get('format_version')
    declared = data.get('scope')
    if version in {4, 6}:
        require(isinstance(declared, dict) and 'colors' in declared, '清单缺少明确的处理范围，请重新导出')
    scope = normalize(declared, nonempty=data.get('kind') == 'confirmed')
    require(version in {4, 6} or scope['mode'] == 'all', '局部清单必须使用第4版格式，旧格式不能声明局部范围')
    if version == 4:
        require(scope['mode'] == 'colors', '第4版清单必须明确指定颜色范围')
    if version in {3, 4, 6}:
        require_assignments(data.get('files'))
    if version in {4, 6}:
        files, untouched = data.get('files'), data.get('untouched_files')
        require(isinstance(files, list) and all(isinstance(row, dict) and isinstance(row.get('id'), str)
                and row['id'] and 'color' in row and (row['color'] is None or isinstance(row['color'], str))
                for row in files), '清单图片标识或颜色无效')
        require(len({row['id'] for row in files}) == len(files), '清单图片标识重复')
        require(isinstance(untouched, list) and all(isinstance(uid, str) for uid in untouched)
                and len(set(untouched)) == len(untouched) and set(untouched) == set(untouched_ids(files, scope)),
                '清单的范围外图片与处理范围不一致，请核对图片标识后重新导出')
    elif version == 3 and 'untouched_files' in data:
        require(data['untouched_files'] == [], '全量清单的范围外图片与处理范围不一致')
    return scope


def check_layout(before, rows, scope):
    original = {r['id']: r for r in before}
    for row in rows:
        old = original.get(row.get('id'))
        if old and (old['color'], old['position']) != (row.get('color'), row.get('position')):
            require(includes(scope, old['color']) and includes(scope, row.get('color')), '未选颜色只读；请先将来源和目标颜色都加入本次范围')


def signature(state, scope=None):
    scope = normalize(scope if scope is not None else state.get('scope'))
    value = {'scope': scope, 'product': state.get('product'), 'catalog_version': state.get('catalog_version'),
             'files': [{k: r.get(k) for k in ('id','source_path','file_id','size','sha256','color','position')}
                       for r in sorted(state['files'], key=lambda r:r['id']) if includes(scope,r['color'])]}
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def mapping_for(catalog, product, scope, colors):
    if scope['mode'] == 'all':
        return catalog_data.mapping_for(catalog, product, colors=colors)
    product = catalog_data.resolve_product(catalog, product)
    catalog_data.require_output_catalog(catalog, product, colors=colors)
    rows = [r for r in catalog['records'] if r['spu'] == product]
    conflicting_columns = catalog_data.conflicting_column_rows(rows, catalog.get('issues', ()),
                                                              catalog.get('source', {}).get('sha256'))
    mapping = mapping_for_colors(rows, product, colors, conflicting_columns=conflicting_columns)
    catalog_data.check_output_asins(catalog, mapping, colors)
    return mapping


def mapping_for_colors(rows, product, colors, *, conflicting_columns=()):
    spelling = catalog_data.color_spelling
    wanted = {spelling(color) for color in colors}
    selected = [row for row in rows if spelling(row['color']) in wanted]
    if not selected:
        known_keys = {color_key(row['color']) for row in rows}
        for color in colors:
            require(color_key(color) not in known_keys, '商品报告的颜色存在标点冲突，请按实际名称填写：' + color)
    require(not any(not r['usable'] for r in selected), '所选颜色的 SKU/ASIN 存在无效数据或冲突，请核对报告')
    index = catalog_data.build_index(selected)
    require(product in index['products'], '所选颜色缺少 ASIN 映射')
    mapping = catalog_data.mapping_for(index, product)
    asins = {a for values in mapping.values() for a in values}
    # A failed column comparison stores one arbitrarily chosen value for diagnostics.
    require(not any(id(row) not in conflicting_columns and row['asin'] in asins
                    and spelling(row['color']) not in wanted for row in rows),
            '所选 ASIN 同时对应范围外颜色，须先核对冲突')
    return mapping


def normalize_mapping(mapping, groups, scope):
    require(len({color_key(group['label']) for group in groups}) == len(groups),
            '所选颜色标准化后冲突，请先核对颜色，再生成图片或 ZIP')
    other = '范围外颜色' if scope['mode'] == 'colors' else '本次未输出的颜色'
    return image_zip.normalize_mapping(mapping, groups, other=other)
