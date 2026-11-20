"""Start the local image-ordering service and its own WebView2 window."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

from launch_support import ensure_service, startup_lock
from project_paths import DEFAULT_RUNTIME, DEFAULT_WORKSPACE, PROJECT_ROOT
from session_v34 import VERSION


def launch(workspace, runtime_directory, *, open_browser=True):
    with startup_lock(workspace):
        host = runpy.run_path(str(PROJECT_ROOT / "host/build.py"))["build"]() if open_browser else None
        info = ensure_service(workspace, runtime_directory, VERSION)
        if host:
            url = "http://127.0.0.1:{port}/?key={token}".format(**info)
            subprocess.Popen([str(host), url, str(Path(runtime_directory).resolve() / "webview-profile")],
                             cwd=host.parent)
        return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    parser.add_argument("--runtime", default=str(DEFAULT_RUNTIME))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        result = launch(args.workspace, args.runtime, open_browser=not args.no_browser)
        if sys.stdout:
            print(json.dumps({"status": "started", "port": result["port"]}))
    except Exception as exc:
        if os.name == "nt" and not args.no_browser:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "图序启动失败", 0x10)
        elif sys.stderr:
            print(str(exc), file=sys.stderr)
        sys.exit(2)
