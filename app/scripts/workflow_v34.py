"""图序 3.4 CLI：使用本机当前任务，可续做选图清单。"""
from local_app_v34 import serve
from pipeline_v34 import Pipeline
from session_v34 import Sessions
from workflow_v33 import main as run


def main():
    return run(Sessions, Pipeline, serve, allow_direct_catalog=False)


if __name__ == '__main__':
    raise SystemExit(main())
