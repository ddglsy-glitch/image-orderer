from pathlib import Path

import catalog_data
import image_zip
import scope_v32 as scopes
from catalog_data import color_spelling
from export_v33 import SlotExport
from image_zip import InputError, load_json, require, sha256
from pipeline_v33 import Pipeline as PreviousPipeline
from scope_v32 import includes, signature
from session_v31 import content_signature as legacy_signature
from session_v34 import VERSION


COLOR_RETRY_VERSIONS = {'3.3.1', '3.4.0', '3.4.1'}


class CompatibleSlotExport(SlotExport):
    def validate(self, plan, *, retry=False):
        state = super().validate(plan, retry=retry)
        if retry:
            self.pipeline.validate_previous_mapping(plan, state)
        return state

    def retry_state(self, state, plan):
        if plan.get('tool_version') not in COLOR_RETRY_VERSIONS:
            return state
        require(state['root'] == plan['root'], '原图目录已变化，请重新预览')
        # Even aliases on unselected slots affect the selection's color-ambiguity check.
        labels = {color_spelling(label): label for label in plan['colors']}
        rows = [
            {**row, 'color': labels.get(color_spelling(row['color']), row['color'])} if row['color'] else row
            for row in state['files']
        ]
        return {**state, 'files': rows}


class Pipeline(PreviousPipeline):
    version = VERSION
    supported_versions = PreviousPipeline.supported_versions | COLOR_RETRY_VERSIONS | {
        '3.4.2', '3.4.3', '3.4.4', '3.4.5', '3.4.6', '3.4.7', '3.4.8', VERSION,
    }
    slot_export_type = CompatibleSlotExport

    def _older(self):
        legacy = super()._older()
        legacy.retry_mapping_guard = self.validate_previous_mapping
        return legacy

    def session_batch_links(self, session_id):
        links = super().session_batch_links(session_id)
        job_id = links['retry_job']
        if job_id:
            try:
                task = self.task(job_id)
                state = self.sessions.load(session_id)
                if not self._retry_matches_layout(task, state):
                    links['retry_job'] = None
            except OSError:
                # The batch links and the draft remain usable without a retry decision.
                links.update(retry_job=None, retry_status_unavailable=True)
        return links

    def _retry_matches_layout(self, task, state):
        """Check the saved selection cheaply. Execution still verifies file bytes."""
        if task['status'] != 'package-failed':
            return False
        job = self.task_path(task['task_id'])
        try:
            if task.get('operation') == 'export-only':
                plan = load_json(job / 'plan-v33.json')
                require(plan['operation'] == 'export-only' and plan['job_id'] == task['task_id']
                        and plan['session_id'] == task['session_id'], '本批按位置输出记录不匹配')
                self.exports.validate_selection(state, plan, retry=True)
                return True
            plan = load_json(job / 'plan-v3.json')
            if task.get('version') in self.supported_versions:
                candidate, expected = self.retry_inputs(state, plan, task)
                if expected:
                    return signature(candidate, plan['scope']) == expected
            elif task.get('export_signature'):
                return legacy_signature(state) == task['export_signature']
            return state['last_job'] == task['task_id'] and state['revision'] == task['revision_after']
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return False

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            if plan['action'] != 'organize' and not (self.task_path(plan['job_id']) / 'task.json').exists():
                require(plan.get('tool_version') == self.version,
                        '旧版本的输出预览尚未执行，请用当前版本重新预览并核对 ASIN')
                if plan.get('operation') != 'export-only':
                    state = plan['before'] if 'draft_before' in plan else self.sessions.load(plan['session_id'])
                    self.sessions.check_product(state)
            return super().start(preview_id, background=background)

    def validate_previous_mapping(self, plan, state):
        if plan.get('tool_version') == self.version:
            return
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
            pinned = self.sessions.workspace / 'catalogs' / str(version) / 'catalog.json'
            if path == pinned.resolve():
                mapping = scopes.mapping_for(self.sessions.catalog(version), product, scope, colors)
                source = '商品报告'
            elif path.suffix.lower() == '.xlsx':
                require(version, '未记录临时 Excel 所属报告')
                catalog = self.sessions.catalog(version)
                product = catalog_data.resolve_product(catalog, product)
                contested = any(other != product and other.casefold() == product.casefold() for other in catalog['products'])
                mapping = image_zip.read_mapping(path, product, exact_product=contested)
                source = '临时映射'
            else:
                mapping = image_zip.read_mapping(path)
                source = '临时映射'
            self.sessions.check_mapping_colors({**frozen, 'product': product, 'catalog_version': version},
                                               mapping, colors, source)
            groups = [{'label': color, 'order': [row['id'] for row in rows if row['color'] == color]} for color in colors]
            approved = scopes.normalize_mapping(plan['mapping'], groups, scope)
            rechecked = scopes.normalize_mapping(mapping, groups, scope)
            require({c: set(asins) for c, asins in approved.items()} == {c: set(asins) for c, asins in rechecked.items()},
                    '原批次的 ASIN 与重新核对结果不同')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise InputError(f'旧批次的 ASIN 映射无法核验（{exc}），请用当前版本重新预览；已整理的图片可按位置生成') from exc

    def _package(self, plan, state, task):
        self.validate_previous_mapping(plan, state)
        return super()._package(plan, state, task)

    def retry_inputs(self, state, plan, task):
        self._check_retry_product(state, plan, task)
        expected = task.get('export_signature')
        if task.get('version') not in COLOR_RETRY_VERSIONS:
            return state, expected
        scope = plan['scope']
        if expected and signature(state, scope) == expected:
            return state, expected
        require(state['root'] == plan['root'], '原图目录已变化，请重新预览')
        snapshot = task.get('export_snapshot')
        if snapshot is None:
            # A failure writing the first output journal may only leave the organized order.
            job = self.task_path(task['task_id'])
            order = job / 'order-after-organize-v3.json'
            if not order.is_file():
                return state, expected
            snapshot = load_json(order)
            require(snapshot.get('kind') == 'confirmed' and snapshot.get('task_id') == plan['session_id']
                    and snapshot.get('source_root') == plan['root'], '本批整理后的清单不匹配，请重新预览')
            if not expected:
                record = load_json(job / 'organize-record.json')
                require(state['last_job'] == task['task_id'] and record.get('status') == 'applied'
                        and record.get('session_id') == plan['session_id'] and record.get('root') == plan['root'],
                        '本批没有可确认的整理结果，请重新预览')
                before = plan['before']
                expected_rows = [
                    {**row, 'source_path': plan['desired'].get(row['id'], row['source_path'])}
                    for row in before['files']
                ]
                expected = signature({**before, 'files': expected_rows}, scope)
        require(signature(snapshot, scope) == expected, '本批原有输出记录不匹配，请重新预览')
        prior_labels = {
            row['id']: row['color'] for row in snapshot['files']
            if row['color'] and includes(scope, row['color'])
        }
        rows = []
        for row in state['files']:
            current, prior = row['color'], prior_labels.get(row['id'])
            if current and prior and color_spelling(current) == color_spelling(prior):
                row = {**row, 'color': prior}
            rows.append(row)
        # The base pipeline still checks the exact old digest and verifies the current files.
        return {**state, 'files': rows}, expected
