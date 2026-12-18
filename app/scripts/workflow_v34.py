"""Current CLI. Folder resumes use the same saved-file checks as desktop drops."""
from drops_v34 import Drops
from image_zip import require
from local_app_v34 import serve
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from workflow_v33 import main as run


def open_folder(sessions, pipeline, args):
    if not args.resume:
        return sessions.open_user_folder(args.root, confirmation=args.confirm_reorder)
    drops = Drops(sessions, pending_job=pipeline.pending_job)
    plan = drops.preview([str(sessions.source_directory(args.root))])
    require(plan['kind'] == 'resume', '该目录没有可继续的草稿，请去掉 --resume 新建排图')
    resumed = drops.apply(plan['preview_id'], 'resume')
    return {**resumed['session'], 'added_count': resumed['added_count'],
            'deferred_count': resumed.get('deferred_count', 0)}


def main():
    return run(Sessions, Pipeline, serve, allow_direct_catalog=False, folder_opener=open_folder, enable_liquidation=True)


if __name__ == '__main__':
    raise SystemExit(main())
