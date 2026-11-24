"""3.3 dispatcher; ordinary organizing keeps the retained 3.2 transaction semantics."""
from image_zip import JSON_IO_LOCK, load_json, require
from rename_files import durable_json
from pipeline_v3 import batch_is_running, process_alive
from pipeline_v32 import Pipeline as BasePipeline
from export_v33 import SlotExport


class Pipeline(BasePipeline):
    version = '3.3.1'
    supported_versions = {'3.2.0', '3.2.1', '3.3.0', '3.3.1'}
    slot_export_type = SlotExport

    def __init__(self, sessions):
        super().__init__(sessions)
        self.exports = self.slot_export_type(self)

    def task(self, job_id):
        path = self.task_path(job_id) / 'task.json'
        if path.exists():
            task = load_json(path)
            if task.get('stage') == 'reviewed-packaging' or task.get('pack_preview_id'):
                return super().task(job_id)
            if task.get('operation') == 'export-only':
                if batch_is_running(task) and not process_alive(task.get('worker_pid')):
                    with JSON_IO_LOCK:
                        latest = load_json(path)
                        if latest != task:
                            return latest
                        task.update(status='package-failed', error='上次输出中断，可以按原范围重试；原图未改动')
                        durable_json(path, task)
                return task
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
