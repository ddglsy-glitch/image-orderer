"""3.1 local bridge, with explicit input/output registration and no account access."""
from __future__ import annotations

import argparse
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

import local_app_v3 as legacy
from catalog_v31 import Reports
from image_zip import InputError, load_json, require
from launch_support import runtime_process_fields
from local_app_v32 import Handler as VersionedZipHandler
from pipeline_v31 import Pipeline
from rename_files import durable_json
from session_v31 import Sessions, VERSION

ASSETS = Path(__file__).resolve().parent.parent / "assets"


def native_picker(kind="images"):
    executable = Path(sys.executable).with_name("python.exe") if os.name == "nt" else Path(sys.executable)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run([str(executable), "-I", "-B", "-X", "utf8", str(Path(__file__).with_name("picker_v31.py")), kind],
                            capture_output=True, text=True, encoding="utf-8", creationflags=flags)
    require(result.returncode == 0, "选择文件或目录失败：" + result.stderr[-500:])
    return json.loads(result.stdout)["path"]


class LocalServer(legacy.LocalServer):
    version = VERSION
    def __init__(self, workspace, *, port=0, picker=None, token=None):
        self.sessions = Sessions(workspace)
        self.pipeline = Pipeline(self.sessions)
        self.reports = Reports(self.sessions)
        self.pick = picker or native_picker
        self.picker = lambda: self.pick("images")
        self.token = token or secrets.token_hex(32)
        self.picker_lock = threading.Lock()
        legacy.ThreadingHTTPServer.__init__(self, ("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(legacy.Handler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path not in {"/", "/api/health", "/api/settings", "/assets/app-v31.js", "/assets/order-model-v31.js"} and not url.path.startswith("/api/download/"):
            return super().do_GET()
        try:
            if url.path == "/":
                require(self.headers.get("Host") == self.server.origin.removeprefix("http://"), "请求主机不合法")
                key = parse_qs(url.query).get("key", [""])[0]
                if not hmac.compare_digest(key, self.server.token):
                    self.authenticate()
                template = (ASSETS / "image-orderer-v31.html").read_text(encoding="utf-8")
                self.send_page(template, VERSION)
                return
            self.authenticate()
            if url.path.startswith("/assets/"):
                self.send_data((ASSETS / Path(url.path).name).read_bytes(), content_type="text/javascript; charset=utf-8")
            elif url.path == "/api/health":
                self.send_data({"version": VERSION, "workspace": str(self.server.sessions.workspace), "status": "ok"})
            elif url.path == "/api/settings":
                self.send_data(self.server.sessions.settings())
            else:
                with self.server.shutdown_protected_request():
                    parts = url.path.split("/")
                    require(len(parts) == 5 and parts[4].isdigit(), "无效下载标识")
                    task = self.server.pipeline.task(parts[3])
                    index = int(parts[4])
                    version = parse_qs(url.query).get('version', [None])[0]
                    expected = None
                    if version:
                        folder, receipt = VersionedZipHandler.zip_delivery(self, task, version)
                        if receipt is not None or task.get('packages'):
                            path, expected = VersionedZipHandler.zip_package(task, folder, receipt, index)
                            require(path.resolve() == path and path.is_file(), "该版本的 ZIP 已缺失或不在原交付位置")
                    if expected is None:
                        # Old links and historical ordinary jobs can lack a ZIP receipt.
                        require(0 <= index < len(task.get("zip_files", [])), "本批没有该 ZIP")
                        path = Path(task["zip_files"][index]).resolve()
                        expected = self.zip_receipt(task, path, index)
                    roots = [self.server.pipeline.task_path(task["task_id"]).resolve()]
                    if task.get("delivery_root"):
                        roots.append(Path(task["delivery_root"]).resolve())
                    require(any(path.is_relative_to(root) for root in roots), "ZIP 超出登记输出范围")
                    self.send_file(path, download=True, expected=expected)
        except ConnectionError:
            pass
        except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
            self.send_data({"error": str(exc)}, 400)

    def do_POST(self):
        path = urlsplit(self.path).path
        routes = {"/api/open-path", "/api/select", "/api/output-root", "/api/report/preview", "/api/report/apply",
                  "/api/catalog-switch/preview", "/api/catalog-switch/apply", "/api/output/preview", "/api/output/package", "/api/open-output", "/api/preview", "/api/export"}
        if path not in routes:
            return super().do_POST()
        try:
            self.authenticate(write=True)
            data = self.body()
            if path == "/api/preview":
                plan = self.preview_draft(data, self.server.pipeline.prepare,
                    operation=data.get("operation", "organize"), targets=data.get("targets"))
                result = {k: plan[k] for k in ("preview_id", "job_id", "revision", "action", "operation", "root", "archive_root", "summary", "output_count", "asin_count", "output_mode")}
                result["delivery_root"] = plan.get("delivery_root")
            elif path == "/api/export":
                state = self.draft_for_export(data)
                confirmed = data.get("kind") == "confirmed"
                plan = self.server.pipeline.preview(data["preview_id"]) if confirmed else None
                if confirmed:
                    require(plan["session_id"] == state["session_id"] and plan["revision"] == state["revision"], "预览已过期")
                result = self.server.sessions.export(state, confirmed=confirmed)
                if plan:
                    result.update(operation=plan["operation"], action="images" if plan.get("output_mode") == "images" else plan["action"], output_root=plan.get("output_root"))
                    if plan["operation"] == "rename-only":
                        result["rename_targets"] = [{"id": row["id"], "name": Path(row["new"]).name} for row in plan["summary"]]
                self.send_order(result, state, "确认清单" if confirmed else "草稿")
                return
            elif path == "/api/open-path":
                require(not self.server.sessions.busy, "请等待文件操作完成")
                root = str(data["path"]).strip().strip('"')
                require(root, "请输入图片文件夹的完整路径")
                return self.send_persistent(self.server.sessions.open_root, root)
            elif path == "/api/select":
                kind = data.get("kind")
                require(kind in {"images", "output", "report"}, "选择类型无效")
                require(not self.server.sessions.busy, "请等待文件操作完成")
                require(self.server.picker_lock.acquire(blocking=False), "选择窗口已经打开")
                try:
                    value = self.server.pick(kind)
                finally:
                    self.server.picker_lock.release()
                result = {"path": value}
            elif path == "/api/output-root":
                return self.send_persistent(self.server.sessions.set_output, data["path"])
            elif path == "/api/report/preview":
                result = self.server.reports.preview(data["path"], sheet=data.get("sheet"), sku_column=data.get("sku_column"), asin_column=data.get("asin_column"))
            elif path == "/api/report/apply":
                return self.send_persistent(self.server.reports.apply, data["preview_id"])
            elif path == "/api/catalog-switch/preview":
                result = self.server.sessions.switch_preview(data["session_id"])
            elif path == "/api/catalog-switch/apply":
                return self.send_persistent(self.server.sessions.switch_catalog, data["session_id"], data["version"], data["revision"])
            elif path == "/api/output/preview":
                result = self.server.pipeline.preview_output(data["job_id"])
            elif path == "/api/output/package":
                result = self.server.accept_operation(self.server.pipeline.pack_output, data["preview_id"])
            else:
                task = self.server.pipeline.task(data["job_id"])
                job = self.server.pipeline.task_path(task["task_id"]).resolve()
                if data.get("which") == "images":
                    destination = Path(task["images_dir"]).resolve()
                elif data.get("version"):
                    destination, _ = VersionedZipHandler.zip_delivery(self, task, data["version"])
                else:
                    destination = Path(task.get("zip_output") or task.get("delivery_root") or job).resolve()
                allowed = [job] + ([Path(task["delivery_root"]).resolve()] if task.get("delivery_root") else [])
                require(destination.is_dir() and any(destination.is_relative_to(p) for p in allowed), "输出目录不存在或超出本批范围")
                if os.name == "nt":
                    os.startfile(str(destination))
                result = {"path": str(destination)}
            self.send_data(result)
        except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
            self.send_data({"error": str(exc)}, 400)


def serve(workspace, *, port=0, runtime=None):
    server = LocalServer(workspace, port=port)
    if runtime:
        runtime = Path(runtime)
        runtime.parent.mkdir(parents=True, exist_ok=True)
        durable_json(runtime, {"port": server.server_port, "token": server.token, **runtime_process_fields(),
                               "workspace": str(server.sessions.workspace), "version": VERSION})
    try:
        if not runtime:
            legacy.announce_server(server)
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        if runtime and runtime.exists() and load_json(runtime).get("pid") == os.getpid():
            runtime.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--runtime")
    args = parser.parse_args()
    serve(args.workspace, port=args.port, runtime=args.runtime)
