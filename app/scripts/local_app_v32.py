"""3.2 local bridge, with explicit input/output registration and no account access."""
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
import archive_stage
import image_zip
from catalog_v31 import Reports
from image_zip import InputError, load_json, require
from pipeline_v32 import Pipeline
from rename_files import durable_json
from session_v32 import Sessions, VERSION

ASSETS = Path(__file__).resolve().parent.parent / "assets"


def native_picker(kind="images"):
    executable = Path(sys.executable).with_name("python.exe") if os.name == "nt" else Path(sys.executable)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run([str(executable), "-X", "utf8", str(Path(__file__).with_name("picker_v31.py")), kind],
                            capture_output=True, text=True, encoding="utf-8", creationflags=flags)
    require(result.returncode == 0, "选择文件或目录失败：" + result.stderr[-500:])
    return json.loads(result.stdout)["path"]


class ZipDownloadStatus:
    """Keep bounded per-window results for native attachment requests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.results = {}

    def record(self, request_id, result):
        with self.lock:
            self.results[request_id] = result
            if len(self.results) > 128:
                self.results.pop(next(iter(self.results)))

    def read(self, request_id):
        with self.lock:
            return self.results.get(request_id, {"status": "pending"})


class LocalServer(legacy.LocalServer):
    def __init__(self, workspace, *, port=0, picker=None, token=None):
        self.sessions = Sessions(workspace)
        self.pipeline = Pipeline(self.sessions)
        self.reports = Reports(self.sessions)
        self.pick = picker or native_picker
        self.picker = lambda: self.pick("images")
        self.token = token or secrets.token_hex(32)
        self.picker_lock = threading.Lock()
        self.zip_downloads = ZipDownloadStatus()
        legacy.ThreadingHTTPServer.__init__(self, ("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(legacy.Handler):
    def zip_delivery(self, task, version):
        job = self.server.pipeline.task_path(task["task_id"]).resolve()
        parent = Path(task.get("delivery_root") or job).resolve()
        current = Path(task.get("zip_output") or parent)
        version = version or current.name

        # Reviewed ZIPs publish in distinct folders. The matching saved
        # confirmation belongs to this job and survives later packaging.
        match = re.fullmatch(r"ZIP-([0-9a-f]{12})", version)
        if not match:
            require(version == current.name, "成果版本已变化，请刷新批次")
            return current.resolve(), None
        prefix = match[1]
        receipts = [file for file in job.glob(f'pack-{prefix}*.json')
                    if re.fullmatch(r'pack-[0-9a-f]{32}', file.stem)]
        require(len(receipts) == 1, "找不到该版本的成果记录，请刷新批次")
        preview_id = receipts[0].stem.removeprefix('pack-')
        receipt = load_json(receipts[0])
        require(receipt.get('preview_id') == preview_id and receipt.get('task_id') == task['task_id'],
                "成果版本与当前批次不匹配")
        folder = parent / version
        require(folder.is_dir() and folder.resolve() == folder, "该版本的 ZIP 目录不存在")
        return folder, receipt

    @staticmethod
    def zip_package(task, folder, receipt, index):
        if receipt is None:
            files = task.get('zip_files', [])
            require(0 <= index < len(files), "本批没有该 ZIP")
            path = Path(files[index])
            packages = task.get('packages', [])
            matched = next((item for item in packages if item['name'] == path.name), None)
            # Some older versions kept the staging names in delivery order.
            if matched is None and len(packages) == len(files):
                matched = packages[index]
            require(matched is not None, '找不到该 ZIP 的交付校验记录')
            return path, matched
        packages = receipt.get('packages')
        if packages is None:
            # Older reviewed receipts saved the approved image inventory only.
            entries = list(receipt['files'].values())
            for split in (archive_stage.split_entries, image_zip.split_entries):
                try:
                    batches = split(entries)
                    names = archive_stage.archive_names(task['product'], len(batches))
                    packages = archive_stage.verified_delivery(folder, dict(zip(names, batches)))
                    break
                except (OSError, ValueError):
                    continue
            require(packages is not None, '该版本的 ZIP 与原交付图片清单不同')
        require(0 <= index < len(packages), "本批没有该 ZIP")
        return folder / packages[index]['name'], packages[index]

    def do_GET(self):
        url = urlsplit(self.path)
        downloading = url.path.startswith("/api/download/")
        download_status = url.path.startswith("/api/download-status/")
        if url.path not in {"/", "/api/health", "/api/settings", "/assets/app-v32.js", "/assets/order-model-v32.js"} and not (downloading or download_status):
            return super().do_GET()
        request_id = None
        started = False
        try:
            if url.path == "/":
                require(self.headers.get("Host") == self.server.origin.removeprefix("http://"), "请求主机不合法")
                key = parse_qs(url.query).get("key", [""])[0]
                if not hmac.compare_digest(key, self.server.token):
                    self.authenticate()
                template = (ASSETS / "image-orderer-v32.html").read_text(encoding="utf-8")
                boot = json.dumps({"token": self.server.token, "version": VERSION}).replace("<", "\\u003c")
                template = template.replace("<!--BOOT-->", '<script nonce="' + self.server.token + '">window.BOOT=' + boot + ';</script>')
                self.send_data(template, content_type="text/html; charset=utf-8", cookie=True)
                return
            self.authenticate()
            if url.path.startswith("/assets/"):
                self.send_data((ASSETS / Path(url.path).name).read_bytes(), content_type="text/javascript; charset=utf-8")
            elif url.path == "/api/health":
                self.send_data({"version": VERSION, "workspace": str(self.server.sessions.workspace), "status": "ok"})
            elif url.path == "/api/settings":
                self.send_data(self.server.sessions.settings())
            elif download_status:
                request_id = url.path.rsplit("/", 1)[1]
                require(re.fullmatch(r"[0-9a-f]{32}", request_id), "无效下载请求")
                self.send_data(self.server.zip_downloads.read(request_id))
            else:
                params = parse_qs(url.query)
                attempt = params.get("request", [None])[0]
                if attempt is not None:
                    require(re.fullmatch(r"[0-9a-f]{32}", attempt), "无效下载请求")
                    request_id = attempt
                def attachment_started():
                    nonlocal started
                    started = True
                    if request_id is not None:
                        self.server.zip_downloads.record(request_id, {"status": "started"})

                with self.server.shutdown_protected_request():
                    parts = url.path.split("/")
                    require(len(parts) == 5 and parts[4].isdigit(), "无效下载标识")
                    task = self.server.pipeline.task(parts[3])
                    index = int(parts[4])
                    folder, receipt = self.zip_delivery(task, params.get('version', [None])[0])
                    path, expected = self.zip_package(task, folder, receipt, index)
                    require(path.resolve() == path and path.is_file(), "该版本的 ZIP 已缺失或不在原交付位置")
                    roots = [self.server.pipeline.task_path(task["task_id"]).resolve()]
                    if task.get("delivery_root"):
                        roots.append(Path(task["delivery_root"]).resolve())
                    require(any(path.is_relative_to(root) for root in roots), "ZIP 超出登记输出范围")
                    self.send_file(path, download=True, expected=expected, on_started=attachment_started)
        except ConnectionError:
            pass
        except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
            if started:
                self.close_connection = True
            elif downloading and request_id is not None:
                self.server.zip_downloads.record(request_id, {"status": "failed", "error": str(exc)})
                self.send_data(b"", 204)
            else:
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
                plan = self.server.pipeline.prepare(data["session_id"], data.get("action", "package"),
                    operation=data.get("operation", "organize"), targets=data.get("targets"), scope=data.get("scope"))
                result = {k: plan[k] for k in ("preview_id", "job_id", "revision", "action", "operation", "root", "archive_root", "summary", "output_count", "asin_count", "output_mode", "scope", "handled_colors", "untouched_colors", "untouched_ids")}
                result["delivery_root"] = plan.get("delivery_root")
                result["asin_by_color"] = plan.get("asin_by_color", {})
            elif path == "/api/export":
                state = self.server.sessions.load(data["session_id"])
                confirmed = data.get("kind") == "confirmed"
                plan = self.server.pipeline.preview(data["preview_id"]) if confirmed else None
                if confirmed:
                    require(plan["session_id"] == state["session_id"] and plan["revision"] == state["revision"], "预览已过期")
                    state["scope"] = plan["scope"]
                result = self.server.sessions.export(state, confirmed=confirmed)
                if plan:
                    result.update(operation=plan["operation"], action="images" if plan.get("output_mode") == "images" else plan["action"], output_root=plan.get("output_root"))
                    if plan["operation"] == "rename-only":
                        result["rename_targets"] = [{"id": row["id"], "name": Path(row["new"]).name} for row in plan["summary"]]
                directory = self.server.sessions.file(state["session_id"]).parent / "exports"
                directory.mkdir(exist_ok=True)
                name = Path(state["root"]).name + ("-确认清单-" if confirmed else "-草稿-") + secrets.token_hex(4) + ".json"
                durable_json(directory / name, result)
                self.send_data(result, filename=name)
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
                    destination = Path(task.get("images_dir")).resolve()
                else:
                    destination, _ = self.zip_delivery(task, data.get('version'))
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
        durable_json(runtime, {"port": server.server_port, "token": server.token, "pid": os.getpid(),
                               "workspace": str(server.sessions.workspace), "version": VERSION})
    try:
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
