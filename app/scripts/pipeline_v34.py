from catalog_data import color_spelling
from export_v33 import SlotExport
from image_zip import load_json, require
from pipeline_v33 import Pipeline as PreviousPipeline
from scope_v32 import includes, signature
from session_v34 import VERSION


COLOR_RETRY_VERSIONS = {'3.3.1', '3.4.0', '3.4.1'}


class CompatibleSlotExport(SlotExport):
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
        '3.4.2', '3.4.3', '3.4.4', '3.4.5', '3.4.6', '3.4.7', VERSION,
    }
    slot_export_type = CompatibleSlotExport

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            if (plan.get('operation') != 'export-only' and plan['action'] != 'organize'
                    and not (self.task_path(plan['job_id']) / 'task.json').exists()):
                self.sessions.check_product(self.sessions.load(plan['session_id']))
            return super().start(preview_id, background=background)

    def retry_inputs(self, state, plan, task):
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
