"""3.2 sessions and manifests: explicit color scope, fail-closed partial orders."""
from __future__ import annotations
import copy

import catalog_data
from image_zip import load_json, require, color_key
from session_v3 import Sessions as LegacySessions, path_key, slot
from session_v31 import Sessions as BaseSessions
import scope_v32 as scope_rules

VERSION = '3.2.1'


def retain_unselected_layout(data, state, scope):
    current = {path_key(row['source_path']): row for row in state['files']}
    incoming = {path_key(row['source_path']): row for row in data['files']}
    if len(incoming) != len(data['files']):
        return  # The inventory validator reports duplicate entries.
    untouched = {}
    for key, row in incoming.items():
        saved = current.get(key)
        if saved and not scope_rules.includes(scope, saved['color']) and not scope_rules.includes(scope, row.get('color')):
            row.update(color=saved['color'], position=saved['position'])
            untouched[key] = row
    ordered = iter(untouched[key] for key in current if key in untouched)
    # Replace only the positions used by out-of-scope rows, retaining their current relative order.
    data['files'] = [next(ordered) if key in untouched else row for key, row in incoming.items()]


class Sessions(BaseSessions):
    def load(self, session_id):
        state = super().load(session_id)
        state.setdefault('scope', copy.deepcopy(scope_rules.ALL))
        return state

    def layout_payload(self, state, payload):
        return payload

    def version_for_update(self, state, payload):
        return payload.get('catalog_version', state['catalog_version'])

    def update_product(self, state, payload, version):
        product = payload.get('product', state['product'])
        if product and product != state['product']:
            product = catalog_data.resolve_product(self.catalog(version), product)
        elif product and version != state['catalog_version']:
            old = self.catalog(state['catalog_version']) if state['catalog_version'] else {}
            product = catalog_data.product_for_catalog_switch(old, self.catalog(version), product)
        return product

    def persist(self, state):
        path = self.file(state['session_id'])
        old = load_json(path) if path.exists() else None
        state['scope'] = scope_rules.normalize(state.get('scope'), state)
        changed = old is None or scope_rules.signature(old) != scope_rules.signature(state)
        state['content_revision'] = (old.get('content_revision',old['revision']) if old else -1) + int(changed)
        state['tool_version'] = VERSION
        state.setdefault('drag_behavior','insert')
        LegacySessions.persist(self,state)

    def update(self, session_id, payload, *, preserve_scope=False, save=True):
        with self.lock, self.lock_session(session_id):
            require(session_id not in self.busy, '该任务正在执行，请稍候')
            state = self.load(session_id)
            require(payload.get('revision') == state['revision'], '页面数据已过期，请重新载入任务')
            payload = self.layout_payload(state, payload)
            rows = payload.get('layout')
            require(isinstance(rows,list) and len(rows) == len(state['files']), '图片布局不完整')
            candidate = {**state, 'extra_colors':payload.get('extra_colors',state['extra_colors'])}
            scope = scope_rules.normalize(payload.get('scope',state['scope']), candidate)
            scope_rules.check_layout(state['files'],rows,scope)
            if scope['mode'] == 'colors':
                readonly = [r['id'] for r in state['files'] if not scope_rules.includes(scope,r['color'])]
                readonly_set = set(readonly)
                require([r.get('id') for r in rows if r.get('id') in readonly_set] == readonly,
                        '未选颜色顺序只读，不能重排范围外图片')
            original = {r['id']:r for r in state['files']}
            seen,occupied = set(),set()
            for row in rows:
                uid,color,n = row.get('id'),row.get('color'),row.get('position')
                require(uid in original and uid not in seen,'图片重复或不属于当前任务')
                seen.add(uid)
                require(color is None or isinstance(color,str) and color_key(color),'颜色名称无效')
                if n is not None:
                    slot(n)
                    require(color and original[uid]['supported'],'图片缺少颜色或格式无法用于槽位')
                    key = catalog_data.color_spelling(color),n
                    require(key not in occupied,'同色同位置有多张图片')
                    occupied.add(key)
                original[uid].update(color=color,position=n)
            version = self.version_for_update(state, payload)
            if version:self.catalog(version)
            product = self.update_product(state, payload, version)
            extra = payload.get('extra_colors',state['extra_colors'])
            require(isinstance(extra,list) and all(isinstance(c,str) and color_key(c) for c in extra),'新增颜色无效')
            if preserve_scope:
                scope = state['scope']
                assigned = {catalog_data.color_spelling(r['color']) for r in original.values() if r['color']}
                extra = [*state['extra_colors'], *extra,
                         *(c for c in scope['colors'] if catalog_data.color_spelling(c) not in assigned)]
            behavior = payload.get('drag_behavior',state['drag_behavior'])
            require(behavior in {'insert','swap'},'未知拖动方式')
            state.update(files=[original[r['id']] for r in rows],
                         scope=scope, product=product,catalog_version=version,extra_colors=list(dict.fromkeys(extra)),
                         drag_behavior=behavior,
                         mode='click' if payload.get('mode')=='click' else 'drag',
                         display='slots' if payload.get('display')=='slots' else 'numbers',
                         active_color=payload.get('active_color',state.get('active_color')))
            if save:
                state['revision'] += 1
                self.persist(state)
            return state

    def export(self, state, *, confirmed=False):
        value = super().export(state,confirmed=confirmed)
        scope = scope_rules.normalize(state.get('scope'),state,nonempty=confirmed)
        value.update(tool_version=VERSION,scope=scope,format_version=4 if scope['mode']=='colors' else 3)
        value['groups'] = [g for g in value['groups'] if scope_rules.includes(scope,g['label'])]
        value['extra_files'] = [r['id'] for r in state['files'] if r['position'] is None and scope_rules.includes(scope,r['color'])]
        value['untouched_files'] = [r['id'] for r in state['files'] if not scope_rules.includes(scope,r['color'])]
        return value

    def import_order(self, session_id, data, *, preserve_scope=False, save=True):
        version = data.get('format_version')
        require(version in {1,2,3,4},'不支持的清单格式')
        scope = scope_rules.normalize(data.get('scope'))
        require(version==4 or scope['mode']=='all','局部清单必须使用第4版格式，旧格式不能声明局部范围')
        if version==4:
            require(scope['mode']=='colors','第4版清单必须明确指定颜色范围')
        adapted = copy.deepcopy(data)
        adapted['scope'] = scope
        adapted.setdefault('ui',{})['scope'] = scope
        if version==4:
            adapted['format_version']=3
            source_id = adapted.get('task_id')
            if preserve_scope and source_id and source_id != session_id:
                with self.lock, self.lock_session(session_id):
                    if not self.file(source_id).is_file():
                        retain_unselected_layout(adapted, self.load(session_id), scope)
                    return super().import_order(session_id,adapted,preserve_scope=preserve_scope,save=save)
        return super().import_order(session_id,adapted,preserve_scope=preserve_scope,save=save)
