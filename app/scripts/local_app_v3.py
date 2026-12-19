"""Authenticated loopback-only GUI bridge. No arbitrary path or command endpoint."""
from __future__ import annotations

import argparse
import copy
from contextlib import contextmanager, nullcontext
from functools import cache
from hashlib import sha256
import hmac
import json
import mimetypes
import os
import re
import secrets
from stat import S_ISREG
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import SpooledTemporaryFile
from urllib.parse import parse_qs, quote, urlsplit

from PIL import Image

from image_validation import FORMAT_SUFFIXES
from image_zip import InputError, load_json, require
from launch_support import default_directory_ids, remove_registration, require_private_registration, runtime_process_fields
from pipeline_v3 import Pipeline
from path_identity import local_input_path
from rename_files import create_owned_json, durable_json
from session_v3 import Sessions, VERSION, generated_component
from task_journal import transaction

ASSETS = Path(__file__).resolve().parent.parent / "assets"
MAX_REQUEST_BYTES = 32 * 1024 * 1024
SNAPSHOT_MEMORY_BYTES = 8 * 1024 * 1024


def historical_zip_evidence(job, task, path):
    """Recognize the original approval files for a historical internal ordinary ZIP."""
    folder = path.parent
    if (job is None or task.get('output_root') or task.get('action') != 'package'
            or folder.parent != job / 'packages'
            or not re.fullmatch(r'image-zip-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}', folder.name)):
        return False
    approval = (job / 'plan-v3.json', job / 'package-order-v2.json',
                *(folder / name for name in ('order.json', 'mapping.json', 'plan.json', 'report.json')))
    require(local_input_path(folder) == folder and all(local_input_path(file) == file for file in approval),
            '历史 ZIP 校验记录路径已变化')
    return all(file.is_file() for file in approval)


@cache
def windows_image_io():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    return create, close


def open_image_source(path):
    if os.name != 'nt':
        return path.open('rb')
    import ctypes
    import msvcrt

    name = str(path)
    if not name.startswith(('\\\\?\\', '\\\\.\\')):
        name = '\\\\?\\UNC\\' + name[2:] if name.startswith('\\\\') else '\\\\?\\' + name
    create, close = windows_image_io()
    generic_read, open_existing, sequential = 0x80000000, 3, 0x08000000
    share_read, share_write, share_delete = 1, 2, 4
    # The handle continues to refer to this original after a concurrent rename.
    handle = create(name, generic_read, share_read | share_write | share_delete, None, open_existing, sequential, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    try:
        return os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise


def copy_verified_snapshot(source, snapshot, size, expected_sha256, error):
    digest = sha256()
    remaining = size
    while remaining and (chunk := source.read(min(remaining, 1024 * 1024))):
        remaining -= len(chunk)
        digest.update(chunk)
        snapshot.write(chunk)
    require(not remaining and not source.read(1) and digest.hexdigest() == expected_sha256, error)
    snapshot.seek(0)


def native_picker():
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    executable = Path(sys.executable).with_name("python.exe") if os.name == "nt" else Path(sys.executable)
    result = subprocess.run([str(executable), "-I", "-B", "-X", "utf8", str(Path(__file__).with_name("folder_picker_v3.py"))],
                            capture_output=True, text=True, encoding="utf-8", creationflags=flags)
    require(result.returncode == 0, "选择目录失败：" + result.stderr[-800:])
    return json.loads(result.stdout)["path"]


class LocalServer(ThreadingHTTPServer):
    version = VERSION
    daemon_threads = True
    stopping = False
    active_requests = 0
    desktop_windows = None
    desktop_exit_guard = None

    def __init__(self, workspace, *, port=0, picker=None, token=None):
        self.sessions = Sessions(workspace)
        self.pipeline = Pipeline(self.sessions)
        self.picker = picker or native_picker
        self.token = token or secrets.token_hex(32)
        self.picker_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"

    @property
    def read_token(self):
        return hmac.digest(self.token.encode(), b'imageorderer/read-cookie/v1', 'sha256').hex()

    @property
    def start_url(self):
        return self.origin + "/?key=" + self.token

    def accept_operation(self, operation, *args):
        with self.pipeline.guard:
            require(not self.stopping, '本机服务正在退出，请重新启动后执行')
            return operation(*args)

    @contextmanager
    def shutdown_protected_request(self):
        with self.pipeline.guard:
            require(not self.stopping, '本机服务正在退出，请重新启动后执行')
            self.active_requests += 1
        try:
            yield
        finally:
            with self.pipeline.guard:
                self.active_requests -= 1

    def has_active_work(self):
        # Read under pipeline.guard so no new write can race a shutdown decision.
        return bool(self.active_requests or self.sessions.busy or self.pipeline.reviewed_pack_jobs)

    def other_desktop_window_open(self, current_window):
        if self.desktop_windows is None:
            return False
        try:
            for path in self.desktop_windows.iterdir():
                if not re.fullmatch(r"[0-9a-f]{32}\.lock", path.name) or path.stem == current_window:
                    continue
                try:
                    # The native window opens its lifetime file with FileShare.None.
                    with path.open("rb"):
                        pass
                except FileNotFoundError:
                    continue
                except OSError:
                    return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise InputError("暂时无法核对其他图序窗口。可从标题栏关闭当前窗口。") from exc
        return False


PREVIEW_FORMATS = {suffix: fmt for fmt, suffixes in FORMAT_SUFFIXES.items() for suffix in suffixes}


class Handler(BaseHTTPRequestHandler):
    server: LocalServer
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass  # Never log URLs containing the bootstrap token or image paths.

    @property
    def auth_cookie_name(self):
        # Browsers share cookies between loopback ports.
        return f'glassbox_{self.server.server_port}'

    def send_page(self, template, version, **options):
        may_write = self.authenticate(bootstrap=True)
        nonce = secrets.token_hex(24)
        try:
            options.update(self.desktop_resume())
        except (OSError, ValueError, TypeError, KeyError):
            options.update(lastSession=None, resumeWarning='上次打开的草稿记录暂时无法读取，可从最近任务继续。')
        boot = json.dumps(dict(token=self.server.token if may_write else None, version=version, **options)).replace("<", "\\u003c")
        script = f'<script nonce="{nonce}">window.BOOT={boot};</script><script src="/assets/desktop-session.js"></script>'
        self.send_data(template.replace("<!--BOOT-->", script), content_type="text/html; charset=utf-8",
                       cookie=True, script_nonce=nonce)

    def desktop_resume(self, change=None):
        sessions = self.server.sessions
        family = self.server.version.rsplit('.', 1)[0]
        path = sessions.workspace / 'desktop-resume' / (family + '.json')

        def read():
            for version in (family, *getattr(self.server, 'resume_fallbacks', ())):
                try:
                    saved = load_json(path.with_name(version + '.json'))['session_id']
                except FileNotFoundError:
                    continue
                if saved is not None:
                    sessions.file(saved)
                # A saved null means the user ended the session. Never resurrect it.
                return {'lastSession': saved}
            return {}

        if change is None:
            return read()
        ending = change.get('end', False)
        require(type(ending) is bool, '草稿导航请求无效')
        sid = change['session_id']
        draft = sessions.file(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with transaction(path):
            if ending:
                # Closing an older window must not clear a newer window's selection.
                current = read()
                if current.get('lastSession') not in (sid, None):
                    return current
            else:
                require(draft.is_file(), '找不到这个任务，请从最近任务重新选择')
            value = None if ending else sid
            durable_json(path, {'session_id': value})
            return {'lastSession': value}

    def send_data(self, value, code=200, content_type="application/json; charset=utf-8", *, filename=None, cookie=False,
                  script_nonce=None):
        if code == 200 and filename is None and isinstance(value, dict) and value.get('zip_files') and value.get('task_id'):
            value = {**value, 'zip_unverified': self.unverified_zips(value)}
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False).encode("utf-8")
        elif isinstance(value, str):
            value = value.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(value)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        scripts = "script-src 'self'" + (f" 'nonce-{script_nonce}'" if script_nonce else "")
        self.send_header("Content-Security-Policy", f"default-src 'none'; {scripts}; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' blob: data:; connect-src 'self'; base-uri 'none'; object-src 'none'; "
                         "frame-ancestors 'none'; form-action 'none'")
        if cookie:
            self.send_header("Set-Cookie", f"{self.auth_cookie_name}={self.server.read_token}; HttpOnly; SameSite=Strict; Path=/")
        if filename:
            self.send_header("Content-Disposition", "attachment; filename=order.json; filename*=UTF-8''" + quote(filename))
        self.end_headers()
        self.wfile.write(value)
        if code >= 400 and self.command == "POST" and not getattr(self, "_body_started", False):
            self.discard_rejected_body()

    def discard_rejected_body(self):
        # Closing with incoming POST bytes can reset the connection before the client sees the error.
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]):
            return
        remaining = int(lengths[0])
        if not 0 < remaining <= MAX_REQUEST_BYTES:
            return
        deadline = time.monotonic() + .5
        try:
            while remaining:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    break
                self.connection.settimeout(wait)
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass  # The denial has already been sent. The connection is closing.

    def send_order(self, value, state, label):
        directory = self.server.sessions.file(state["session_id"]).parent / "exports"
        directory.mkdir(exist_ok=True)
        stem = Path(state["root"]).name
        archive_name = generated_component(stem, f"-{label}-{secrets.token_hex(4)}.json")
        durable_json(directory / archive_name, value)
        self.send_data(value, filename=generated_component(stem, f"-{label}.json"))

    def unverified_zips(self, task):
        if (task.get('packages') or task.get('ordinary_receipt_version') or task.get('pack_receipt_version')
                or task.get('operation') == 'export-only'):
            return []
        try:
            job = local_input_path(self.server.pipeline.task_path(task['task_id']))
        except (OSError, ValueError, TypeError):
            return []
        unverified = []
        for index, name in enumerate(task['zip_files']):
            try:
                path = Path(name)
                version = re.fullmatch(r'ZIP-([0-9a-f]{12})', path.parent.name)
                if version and any(job.glob('pack-' + version[1] + '*.json')):
                    continue
                if historical_zip_evidence(job, task, path):
                    continue
            except (OSError, ValueError, TypeError):
                pass
            unverified.append(index)
        return unverified

    @staticmethod
    def zip_receipt(task, path, index, job=None):
        error = '找不到该 ZIP 的交付校验记录'
        packages = task.get('packages')
        if not packages:
            require(not task.get('ordinary_receipt_version') and not task.get('pack_receipt_version'), error)
            if historical_zip_evidence(job, task, path):
                return Pipeline.verify_historical_zip(job, task, path, index)
            return None
        matched = next((item for item in packages if item['name'] == path.name), None)
        # Some older versions recorded staging names in delivery order.
        if matched is None and len(packages) == len(task['zip_files']):
            matched = packages[index]
        require(matched is not None, error)
        return matched

    def send_file(self, path, *, download=False, expected=None, on_started=None):
        path = local_input_path(path)
        require(path.is_file(), "文件找不到")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        filename = path.name if download else None
        if expected is None:
            with path.open("rb") as stream:
                self.send_stream(stream, os.fstat(stream.fileno()).st_size, mime, filename=filename, on_started=on_started)
            return

        error = 'ZIP 已变化，请核对本批成果或重新打包'
        with SpooledTemporaryFile(max_size=SNAPSHOT_MEMORY_BYTES) as snapshot:
            with path.open("rb") as source:
                stat = os.fstat(source.fileno())
                require(S_ISREG(stat.st_mode) and stat.st_size == expected['bytes'], error)
                copy_verified_snapshot(source, snapshot, stat.st_size, expected['sha256'], error)
            self.send_stream(snapshot, stat.st_size, mime, filename=filename, on_started=on_started)

    def send_stream(self, stream, size, content_type, *, filename=None, on_started=None):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if filename:
            self.send_header("Content-Disposition", "attachment; filename=images.zip; filename*=UTF-8''" + quote(filename))
        self.end_headers()
        if on_started is not None:
            on_started()
        while chunk := stream.read(1024 * 1024):
            self.wfile.write(chunk)

    @staticmethod
    def read_image_snapshot(path, row, snapshot):
        with open_image_source(path) as source:
            stat = os.fstat(source.fileno())
            require(S_ISREG(stat.st_mode) and [stat.st_dev, stat.st_ino] == row["file_id"], "图片缺失或被替换")
            error = "图片内容已变化，请重新核对"
            require(stat.st_size == row["size"], error)
            copy_verified_snapshot(source, snapshot, row["size"], row["sha256"], error)

    def authenticate(self, *, write=False, bootstrap=False):
        require(self.headers.get("Host") == self.server.origin.removeprefix("http://"), "请求主机不合法")
        origin = self.headers.get("Origin")
        require(origin is None or origin == self.server.origin, "不接受其他网页发起的请求")
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except Exception:
            pass
        cookie = cookies.get(self.auth_cookie_name)
        token = self.headers.get("X-Glassbox-Token", "")
        authorized = hmac.compare_digest(token.encode(), self.server.token.encode())
        if bootstrap:
            key = parse_qs(urlsplit(self.path).query).get("key", [""])[0]
            authorized = authorized or hmac.compare_digest(key.encode(), self.server.token.encode())
        read_only = bool(cookie) and hmac.compare_digest(cookie.value.encode(), self.server.read_token.encode())
        require(authorized or (not write and read_only), "本机会话已失效，请通过启动器重新打开")
        return authorized

    def body(self):
        self._body_started = True
        length = int(self.headers.get("Content-Length", "0"))
        require(0 <= length <= MAX_REQUEST_BYTES, "请求数据过大")
        value = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        require(isinstance(value, dict), "请求格式无效")
        return value

    def send_persistent(self, operation, *args):
        with self.server.shutdown_protected_request():
            self.send_data(operation(*args))

    def draft_for_export(self, data):
        state = self.server.sessions.load(data["session_id"])
        if "revision" in data:
            revision = data["revision"]
            require(type(revision) is int and revision == state["revision"], "页面数据已过期，请重新载入任务")
        return state

    def preview_draft(self, data, prepare, **options):
        session_id = data['session_id']
        action = data.get('action', 'package')
        if 'revision' not in data:
            return prepare(session_id, action, **options)
        sessions = self.server.sessions
        with sessions.lock, sessions.lock_session(session_id):
            revision = data['revision']
            require(type(revision) is int and sessions.load(session_id)['revision'] == revision,
                    '页面数据已过期，请重新载入任务')
            return prepare(session_id, action, **options)

    def save_draft(self, data):
        result = self.server.sessions.update(data["session_id"], data)
        if data.get("include_retry_job") is True:
            try:
                links = self.server.pipeline.session_batch_links(result["session_id"])
                if links.get("retry_status_unavailable"):
                    result["retry_status_unavailable"] = True
                else:
                    result["retry_job"] = links["retry_job"]
                    result["undo_job"] = links["undo_job"]
                    if "undo_kind" in links:
                        result["undo_kind"] = links["undo_kind"]
            except (OSError, ValueError, KeyError, TypeError):
                # Draft persistence has succeeded even if a batch record cannot be read.
                result["retry_status_unavailable"] = True
        return result

    def do_GET(self):
        try:
            url = urlsplit(self.path)
            if url.path == "/":
                template = (ASSETS / "image-orderer-v3.html").read_text(encoding="utf-8")
                self.send_page(template, VERSION)
                return
            self.authenticate()
            if url.path in {"/assets/order-model-v3.js", "/assets/app-v3.js", "/assets/desktop-session.js"}:
                self.send_data((ASSETS / Path(url.path).name).read_bytes(), content_type="text/javascript; charset=utf-8")
            elif url.path == "/api/health":
                self.send_data({"version": VERSION, "workspace": str(self.server.sessions.workspace), "status": "ok"})
            elif url.path == "/api/catalog":
                self.send_data(self.server.sessions.catalog_public(parse_qs(url.query).get("version", [None])[0]))
            elif url.path == "/api/recent":
                warnings = []
                drafts = self.server.sessions.recent(warnings=warnings)
                self.send_data({'drafts': drafts, 'warnings': warnings} if parse_qs(url.query).get('details') == ['1'] else drafts)
            elif url.path.startswith("/api/session/"):
                state = self.server.sessions.load(url.path.split("/")[-1])
                state.update(self.server.pipeline.session_batch_links(state["session_id"]))
                self.send_data(state)
            elif url.path.startswith("/api/task/"):
                self.send_data(self.server.pipeline.task(url.path.split("/")[-1]))
            elif url.path.startswith("/api/image/"):
                with SpooledTemporaryFile(max_size=SNAPSHOT_MEMORY_BYTES) as snapshot:
                    parts = url.path.split("/")
                    require(len(parts) == 5, "图片标识无效")
                    sessions = self.server.sessions
                    if lookup := getattr(sessions, "image_source", None):
                        row, allowed = lookup(parts[3], parts[4])
                    else:
                        with sessions.lock:
                            state = sessions.load(parts[3])
                            row = next((f for f in state["files"] if f["id"] == parts[4]), None)
                            require(row is not None, "图片不属于该任务")
                            allowed = sessions.allowed(state)
                    path = Path(row["source_path"])
                    resolved = path.resolve()
                    require(any(resolved.is_relative_to(base) for base in allowed), "图片超出任务范围")
                    image_format = PREVIEW_FORMATS.get(path.suffix.lower())
                    require(row.get("supported") is True and image_format, "此文件不支持图片预览")
                    self.read_image_snapshot(resolved, row, snapshot)
                    try:
                        # Registration verified the pixels; the hash and this header bind those bytes to their MIME type.
                        with Image.open(snapshot, formats=(image_format,)) as image:
                            require(image.format == image_format, "图片格式与扩展名不一致")
                    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
                        raise InputError("图片格式与扩展名不一致或无法识别") from exc
                    snapshot.seek(0)
                    self.send_stream(snapshot, row["size"], "image/" + image_format.lower())
            elif url.path.startswith("/api/download/"):
                with self.server.shutdown_protected_request():
                    parts = url.path.split("/")
                    require(len(parts) == 5 and parts[4].isdigit(), "无效下载标识")
                    task = self.server.pipeline.task(parts[3])
                    require(task["status"] == "packaged", "这个批次没有可用的当前 ZIP")
                    index = int(parts[4])
                    require(0 <= index < len(task["zip_files"]), "ZIP 不存在")
                    path = local_input_path(task["zip_files"][index])
                    job = local_input_path(self.server.pipeline.task_path(task["task_id"]))
                    require(path.is_relative_to(job), "ZIP 超出任务输出目录")
                    self.send_file(path, download=True, expected=self.zip_receipt(task, path, index, job))
            else:
                self.send_data({"error": "找不到此入口"}, 404)
        except ConnectionError:
            pass
        except (InputError, KeyError, ValueError, OSError, TypeError) as exc:
            self.send_data({"error": str(exc)}, 403 if isinstance(exc, InputError) else 400)

    def do_POST(self):
        try:
            self.authenticate(write=True)
            data = self.body()
            path = urlsplit(self.path).path
            if path == "/api/desktop-session":
                return self.send_persistent(self.desktop_resume, data)
            if path == "/api/open-folder":
                require(not self.server.sessions.busy, "请等待当前文件操作结束再选择目录")
                require(self.server.picker_lock.acquire(blocking=False), "目录选择窗口已经打开")
                try:
                    root = self.server.picker()
                    if root:
                        return self.send_persistent(self.server.sessions.open_user_folder, root)
                    result = {"cancelled": True}
                finally:
                    self.server.picker_lock.release()
            elif path == "/api/save":
                return self.send_persistent(self.save_draft, data)
            elif path == "/api/import":
                return self.send_persistent(self.server.sessions.restore_order, data["session_id"], data["order"],
                                            data.get("revision"))
            elif path == "/api/preview":
                plan = self.preview_draft(data, self.server.pipeline.prepare,
                                          operation=data.get("operation", "organize"), targets=data.get("targets"))
                result = {k: plan[k] for k in ("preview_id", "job_id", "revision", "action", "operation", "root", "archive_root", "summary", "output_count", "asin_count")}
            elif path == "/api/export":
                state = self.draft_for_export(data)
                confirmed = data.get("kind") == "confirmed"
                if confirmed:
                    plan = self.server.pipeline.preview(data["preview_id"])
                    require(plan["session_id"] == state["session_id"] and plan["revision"] == state["revision"], "预览已过期")
                result = self.server.sessions.export(state, confirmed=confirmed)
                if confirmed:
                    result.update(operation=plan["operation"], action=plan["action"])
                    if plan["operation"] == "rename-only":
                        result["rename_targets"] = [{"id": r["id"], "name": Path(r["new"]).name} for r in plan["summary"]]
                self.send_order(result, state, "确认清单" if confirmed else "草稿")
                return
            elif path == "/api/run":
                result = self.server.accept_operation(self.server.pipeline.start, data["preview_id"])
            elif path == "/api/retry":
                result = self.server.accept_operation(self.server.pipeline.retry_package, data["job_id"])
            elif path == "/api/undo":
                result = self.server.accept_operation(self.server.pipeline.undo, data["job_id"])
            elif path == "/api/open-output":
                task = self.server.pipeline.task(data["job_id"])
                job_root = self.server.pipeline.task_path(task["task_id"])
                directory = local_input_path(task.get("zip_output") or job_root)
                require(directory.is_relative_to(local_input_path(job_root)), "输出目录超出该批次范围")
                require(directory.is_dir(), "输出目录不存在")
                if os.name == "nt":
                    os.startfile(str(directory))
                result = {"path": str(directory)}
            elif path == "/api/exit":
                guard = self.server.pipeline.guard
                busy_message = '任务正在运行，结束后再退出'
                require(guard.acquire(blocking=False), busy_message)
                try:
                    with self.server.desktop_exit_guard or nullcontext():
                        require(not self.server.other_desktop_window_open(data.get("window_id")),
                                "还有其他图序窗口在使用后台。可从标题栏关闭当前窗口，或关闭其他窗口后再退出后台。")
                        require(not self.server.has_active_work(), busy_message)
                        self.send_data({"status": "stopping"})
                        self.server.stopping = True
                finally:
                    guard.release()
                # This handler runs on its own HTTP request thread.
                self.server.shutdown()
                return
            else:
                self.send_data({"error": "不支持的操作"}, 404)
                return
            self.send_data(result)
        except (InputError, KeyError, ValueError, OSError, TypeError) as exc:
            self.send_data({"error": str(exc)}, 400)


def announce_server(server):
    print(f"图序本机入口 {server.origin}/?key={server.token}", flush=True)


@contextmanager
def service_registration(path, value):
    path = Path(path).absolute()
    require_private_registration(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    require_private_registration(path)
    require(not os.path.lexists(path), '图序后台登记位置已存在，请使用空闲路径：' + str(path))
    if ids := default_directory_ids(path, value['workspace']):
        value = {**value, 'default_directory_ids': ids}
    try:
        receipt = create_owned_json(path, value)
    except FileExistsError as exc:
        raise InputError('图序后台登记位置已存在，请使用空闲路径：' + str(path)) from exc
    try:
        yield
    finally:
        remove_registration(path, receipt)


def serve(workspace, *, port=0, runtime=None, server_type=LocalServer):
    with server_type(workspace, port=port) as server:
        if runtime is None:
            announce_server(server)
            server.serve_forever(poll_interval=.2)
        else:
            registration = {'port': server.server_port, 'token': server.token, **runtime_process_fields(),
                            'workspace': str(server.sessions.workspace), 'version': server.version}
            with service_registration(runtime, registration):
                server.serve_forever(poll_interval=.2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--runtime")
    args = parser.parse_args()
    serve(args.workspace, port=args.port, runtime=args.runtime)
