from catalog_data import color_spelling
from export_v33 import SlotExport
from image_zip import load_json, require
from output_mapping import OUTPUT_PREVIEW_REVISION
from pipeline_v3 import read_organize_plan
from pipeline_v31 import legacy_retry_signature
from pipeline_v33 import Pipeline as PreviousPipeline
from scope_v32 import includes, signature
from session_v31 import content_signature as legacy_signature
from session_v34 import VERSION
import sku_review


COLOR_RETRY_VERSIONS = {'3.3.1', '3.4.0', '3.4.1'}
ORDINARY_COLOR_RETRY_VERSIONS = COLOR_RETRY_VERSIONS | {'3.2.1'}


class CompatibleSlotExport(SlotExport):
    def prepare(self, session_id, action='package', **options):
        with self.sessions.lock:
            sku_review.use_saved(self.pipeline, session_id, options, by_slot=True)
            return super().prepare(session_id, action, **options)

    def validate(self, plan, *, retry=False):
        sku_review.validate_review(self.sessions, plan, retry=retry, pipeline=self.pipeline)
        return super().validate(plan, retry=retry)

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
    output_preview_revision = OUTPUT_PREVIEW_REVISION
    # The current pipeline reports mapping failures from _package in the
    # accepted retry's journal, rather than failing layout checks at admission.
    retry_mapping_guard = None
    supported_versions = PreviousPipeline.supported_versions | COLOR_RETRY_VERSIONS | {
        '3.4.2', '3.4.3', '3.4.4', '3.4.5', '3.4.6', '3.4.7', '3.4.8', '3.4.9', '3.5.0', VERSION,
    }
    slot_export_type = CompatibleSlotExport

    def prepare(self, session_id, action='package', **options):
        with self.sessions.lock:
            if action != 'organize':
                sku_review.use_saved(self, session_id, options)
            return super().prepare(session_id, action, **options)

    def _older(self):
        legacy = super()._older()
        legacy.retry_mapping_guard = self.validate_previous_mapping
        return legacy

    def session_batch_links(self, session_id, *, recent_tasks=None):
        links = super().session_batch_links(session_id, recent_tasks=recent_tasks)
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
            plan = read_organize_plan(job, task)
            if task.get('version') in self.supported_versions:
                candidate, expected = self.retry_inputs(state, plan, task)
                return signature(candidate, plan['scope']) == expected
            elif task.get('version') in {'3.0.0', '3.1.0'} or task.get('export_signature'):
                return legacy_signature(state) == legacy_retry_signature(job, state, plan, task)
            return state['last_job'] == task['task_id'] and state['revision'] == task['revision_after']
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return False

    def start(self, preview_id, *, background=True):
        with self.guard, self.sessions.lock:
            plan = self.preview(preview_id)
            if not (self.task_path(plan['job_id']) / 'task.json').exists():
                if plan['action'] != 'organize':
                    self.require_current_output_preview(plan)
                    if plan.get('operation') != 'export-only':
                        sku_review.validate_review(self.sessions, plan)
                if plan.get('operation') != 'export-only':
                    state = plan['before'] if 'draft_before' in plan else self.sessions.load(plan['session_id'])
                    self.sessions.require_unique_layout(state)
                    if plan['action'] != 'organize':
                        selected_ids = {row['id'] for row in plan['summary'] if row.get('slot')}
                        self.sessions.check_product(state, selected_ids=selected_ids)
            return super().start(preview_id, background=background)

    def _package(self, plan, state, task, *, retry=False):
        sku_review.validate_review(self.sessions, plan, retry=retry)
        self.validate_previous_mapping(plan, state)
        return super()._package(plan, state, task, retry=retry)

    def retry_inputs(self, state, plan, task):
        self._check_retry_product(state, plan, task)
        state, expected = super().retry_inputs(state, plan, task)
        if task.get('version') not in ORDINARY_COLOR_RETRY_VERSIONS:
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
