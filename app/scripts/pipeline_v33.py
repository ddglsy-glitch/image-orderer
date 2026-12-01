"""3.3 dispatcher; ordinary organizing keeps the retained 3.2 transaction semantics."""
from zipfile import BadZipFile

from image_zip import load_json, require
from rename_files import durable_json
from pipeline_v3 import INTERRUPTED_ORGANIZE_ERROR, batch_is_running, legacy_worker_active
from pipeline_v32 import Pipeline as BasePipeline
from export_v33 import SLOT_WORKER, SlotExport, without_unpublished_delivery
from task_journal import compare_and_write, worker_active


class Pipeline(BasePipeline):
    version = '3.3.1'
    supported_versions = {'3.2.0', '3.2.1', '3.3.0', '3.3.1'}
    slot_export_type = SlotExport

    def __init__(self, sessions):
        super().__init__(sessions)
        self.exports = self.slot_export_type(self)

    def task(self, job_id):
        path = self.task_path(job_id) / 'task.json'
        recovered = self.organize_startup.reconcile(path, durable_json)
        if recovered is not None:
            return recovered
        recovered = self.exports.reconcile_startup(path)
        if recovered is not None:
            return recovered
        if path.exists():
            task = load_json(path)
            if task.get('stage') == 'reviewed-packaging' or task.get('pack_preview_id'):
                return super().task(job_id)
            if task.get('operation') == 'export-only':
                running = batch_is_running(task)
                misclassified = (
                    task.get('status') == 'organize-failed' and task.get('stage') == 'exporting'
                    and task.get('recovery_status') == 'prepared' and task.get('error') == INTERRUPTED_ORGANIZE_ERROR
                    and not path.with_name('organize-record.json').exists()
                )
                if not (running or misclassified or task.get('status') == 'package-failed'):
                    return task
                active = (worker_active(path, SLOT_WORKER) if task.get('slot_worker_claim')
                          else (running or misclassified) and legacy_worker_active(path, task))
                if active:
                    return without_unpublished_delivery(task) if task.get('status') == 'package-failed' else task
                error = '上次输出未保存完成状态，可以按原范围重试；已发布成品会核验后沿用'
                try:
                    complete = self.exports.recover_published(path, task, repair_legacy_status=misclassified)
                    if misclassified and complete is None:
                        self.exports._frozen_publication_plan(path, task)
                except (OSError, ValueError, KeyError, TypeError, RuntimeError, EOFError, BadZipFile) as exc:
                    if misclassified:
                        return without_unpublished_delivery(task)
                    complete = None
                    error = '已有成品无法核验，文件已保留：' + str(exc)
                if complete is not None:
                    return without_unpublished_delivery(complete) if complete.get('status') == 'package-failed' else complete
                if not (running or misclassified):
                    return without_unpublished_delivery(task)
                failed = dict(without_unpublished_delivery(task), status='package-failed', error=error)
                if misclassified:
                    failed.pop('recovery_status', None)
                # A retry must first record a new attempt, so the journal CAS
                # can resolve concurrent reads without acquiring a worker lease.
                _, current = compare_and_write(path, task, failed, durable_json)
                return without_unpublished_delivery(current) if current.get('status') == 'package-failed' else current
        return super().task(job_id)

    def start(self, preview_id, *, background=True):
        if self.preview(preview_id).get('operation') == 'export-only':
            return self.exports.start(preview_id, background=background)
        return super().start(preview_id, background=background)

    def retry_package(self, job_id, *, background=True):
        if self.task(job_id).get('operation') == 'export-only':
            return self.exports.retry(job_id, background=background)
        return super().retry_package(job_id, background=background)

    def undo(self, job_id):
        require(self.task(job_id).get('operation') != 'export-only', '本批只生成成品，没有原图命名需要撤销')
        return super().undo(job_id)
