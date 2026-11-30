"""Start the local image-ordering service and its own WebView2 window."""
import argparse
import ctypes
from importlib import import_module
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

from image_zip import require
from launch_support import OutdatedService, desktop_window_directory, ensure_service, read_runtime, startup_lock
from project_paths import DEFAULT_RUNTIME, DEFAULT_WORKSPACE, PROJECT_ROOT


def launch(workspace, runtime_directory, *, open_browser=True, replace_outdated=None, reopen_outdated=None):
    try:
        for dependency in ("PIL.Image", "openpyxl", "et_xmlfile"):
            import_module(dependency)
    except (ImportError, OSError) as exc:
        raise RuntimeError(f"图序的 Python 依赖缺失或无法加载（{dependency}）。请重新运行「安装图序.cmd」。") from exc
    from session_v34 import VERSION

    with startup_lock(workspace):
        host = runpy.run_path(str(PROJECT_ROOT / "host/build.py"))["build"]() if open_browser else None
        if reopen_outdated is None:
            info = ensure_service(workspace, runtime_directory, VERSION, replace_outdated=replace_outdated)
        else:
            active = read_runtime(Path(runtime_directory) / "server.json", workspace)
            require(host and active and active[0] == reopen_outdated,
                    "旧后台已退出或身份发生变化。请重新双击启动图序。")
            info = active[0]
        if host:
            url = "http://127.0.0.1:{port}/?key={token}".format(**info)
            profile = Path(runtime_directory).resolve() / "webview-profile"
            windows = desktop_window_directory(runtime_directory, info["token"])
            subprocess.Popen([str(host), url, str(profile), str(windows)], cwd=host.parent)
        return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    parser.add_argument("--runtime", default=str(DEFAULT_RUNTIME))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        try:
            result = launch(args.workspace, args.runtime, open_browser=not args.no_browser)
        except OutdatedService as exc:
            if os.name != "nt" or args.no_browser:
                raise
            question = ("如果旧窗口已关闭，是否请求已核对的旧后台退出后再启动？" if exc.can_exit else
                        "如果旧窗口已关闭，是否重新打开旧窗口核对批次并退出？请在旧窗口等检查后打包完成，再退出。")
            choice = ctypes.windll.user32.MessageBoxW(
                None, f"{exc}\n\n{question}",
                "图序需要重新启动后台", 0x124,  # Yes/No, question, default No.
            )
            if choice != 6:
                sys.exit(2)
            if exc.can_exit:
                result = launch(args.workspace, args.runtime, replace_outdated=exc.info)
            else:
                launch(args.workspace, args.runtime, reopen_outdated=exc.info)
                sys.exit(0)
        if sys.stdout:
            print(json.dumps({"status": "started", "port": result["port"]}))
    except Exception as exc:
        if os.name == "nt" and not args.no_browser:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "图序启动失败", 0x10)
        elif sys.stderr:
            print(str(exc), file=sys.stderr)
        sys.exit(2)
