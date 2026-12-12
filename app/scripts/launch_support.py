"""Start and identify the local service for this checkout."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from image_zip import InputError, require
from picture_move import open_stable_reader, remove_file_verified
from path_identity import local_input_path, location_key
from project_paths import DEFAULT_RUNTIME, DEFAULT_WORKSPACE, PROJECT_ROOT, require_private_output


SAFE_EXIT_PROTOCOL = "guarded-tasks-downloads-and-windows-v3"
PROCESS_CREATION_FIELD = "process_created_filetime"


class OutdatedService(InputError):
    def __init__(self, info, can_exit):
        super().__init__("此工作区仍在使用更新前的图序后台。请等待旧窗口的整理、生成与检查后打包全部完成，"
                         "并确认 ZIP 已下载完成。保存草稿后点击「退出」，再启动新版。")
        self.info = info
        self.can_exit = can_exit


class WindowAdmissionError(InputError):
    def __init__(self, message, *, stopping=False):
        super().__init__(message)
        self.stopping = stopping


def source_fingerprint(root=PROJECT_ROOT):
    root = Path(root)
    files = [root / "requirements.txt"]
    files.extend(path for path in (root / "app" / "scripts").rglob("*.py") if path.is_file())
    files.extend(path for path in (root / "app" / "assets").rglob("*")
                 if path.suffix in {".css", ".html", ".js"} and path.is_file())
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def service_request(info, method, endpoint):
    with closing(http.client.HTTPConnection("127.0.0.1", info["port"], timeout=1)) as connection:
        connection.request(method, endpoint, headers={"X-Glassbox-Token": info["token"]})
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def windows_process_state(pid):
    """Read exit status and creation FILETIME through one Windows process handle."""
    if pid > 0xffffffff:
        return None, None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    filetime_pointer = ctypes.POINTER(wintypes.FILETIME)
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, filetime_pointer, filetime_pointer, filetime_pointer, filetime_pointer]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return (True, None) if ctypes.get_last_error() == 87 else (None, None)  # ERROR_INVALID_PARAMETER: no such PID
    try:
        code = wintypes.DWORD()
        exited = (code.value != 259) if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) else None
        created, ended, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(ended),
                                  ctypes.byref(kernel_time), ctypes.byref(user_time)):
            creation_time = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return exited, creation_time or None
        return exited, None
    finally:
        kernel.CloseHandle(handle)


def runtime_process_fields():
    pid = os.getpid()
    fields = {"pid": pid}
    if os.name == "nt":
        _, creation_time = windows_process_state(pid)
        if creation_time is not None:
            fields[PROCESS_CREATION_FIELD] = creation_time
    return fields


def registered_process_exited(info):
    """Return None when the operating system cannot confirm process state."""
    pid = info["pid"]
    if os.name == "nt":
        exited, actual_creation = windows_process_state(pid)
        registered_creation = info.get(PROCESS_CREATION_FIELD)
        if registered_creation is not None and actual_creation is not None and registered_creation != actual_creation:
            return True
        return exited
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return None
    return False


def default_directory_ids(path, workspace):
    """Bind relocated launch records to the same physical pair of project directories."""
    if Path(path).absolute() != DEFAULT_RUNTIME / 'server.json' or Path(workspace).absolute() != DEFAULT_WORKSPACE:
        return None
    ids = {}
    try:
        for directory in (DEFAULT_WORKSPACE, DEFAULT_RUNTIME):
            if directory.resolve() != directory:
                return None
            key = location_key(directory)
            if len(key) != 3 or key[0] != 'file':
                return None
            ids[directory.name] = list(key[1:])
    except OSError:
        return None
    return ids


def read_registration_text(path):
    # Windows briefly denies ordinary text opens while server.json is atomically replaced.
    for attempt in range(5):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if os.name != "nt" or attempt == 4:
                raise
            time.sleep(.025 * (attempt + 1))


def remove_registration(path, receipt):
    for attempt in range(5):
        try:
            remove_file_verified(path, receipt)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if os.name != 'nt' or attempt == 4:
                raise
            time.sleep(.025 * (attempt + 1))
        except InputError as exc:
            raise InputError('图序后台登记已变化，现有文件已保留：' + str(path)) from exc


def exited_registration(path, text, info, original=None):
    if registered_process_exited(info) is not True:
        return False
    try:
        current = read_registration_text(path)
    except FileNotFoundError:
        return True
    except (OSError, UnicodeError) as exc:
        raise InputError("无法复核图序后台登记。请稍后再重新启动。") from exc
    require(current == text, "图序后台登记已变化。请重新启动以核对当前后台。")
    if original is not None:
        try:
            with open_stable_reader(path) as stream:
                stat = os.fstat(stream.fileno())
                raw = stream.read()
                require(os.path.samestat(original, stat) and
                        raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n') == text,
                        "图序后台登记已变化。请重新启动以核对当前后台。")
        except FileNotFoundError:
            return True
        remove_registration(path, {'file_id': [stat.st_dev, stat.st_ino], 'size': len(raw),
                                   'sha256': hashlib.sha256(raw).hexdigest()})
    return True


def desktop_window_directory(runtime_directory, token):
    key = hashlib.sha256(token.encode("ascii")).hexdigest()
    return local_input_path(runtime_directory) / "desktop-windows" / key


@contextmanager
def reserve_desktop_window(directory):
    """Keep one window registration open until the host inherits its handle."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    absolute = str(directory)
    if absolute.startswith("\\\\?\\"):
        native_directory = Path(absolute)
    elif absolute.startswith("\\\\"):
        native_directory = Path("\\\\?\\UNC\\" + absolute[2:])
    else:
        native_directory = Path("\\\\?\\" + absolute)
    native_directory.mkdir(parents=True, exist_ok=True)
    window_id = uuid.uuid4().hex
    marker = native_directory / (window_id + ".lock")
    # GENERIC_WRITE, no sharing, CREATE_NEW, FILE_ATTRIBUTE_NORMAL.
    handle = create(str(marker), 0x40000000, 0, None, 1, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        os.set_handle_inheritable(handle, True)
        yield window_id, handle
    finally:
        kernel.CloseHandle(handle)
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            # A child that inherited the registration owns the live marker.
            # An unlocked leftover does not prevent a later shutdown.
            pass


def verify_window_admission(info, *, allow_legacy=False):
    try:
        status, response = service_request(info, "POST", "/api/window/ready")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise WindowAdmissionError("本机后台未能确认新窗口，请重新双击启动图序。") from exc
    if status == 404 and allow_legacy:
        return False
    reported = response.get("status") if isinstance(response, dict) else None
    if status == 200 and reported == "ready":
        return True
    reason = response.get("error") if isinstance(response, dict) else None
    raise WindowAdmissionError(reason or "本机后台未能确认新窗口，请重新双击启动图序。",
                               stopping=status == 409 and reported == "stopping")


def wait_for_backend_exit(runtime, info, *, stopping):
    deadline = time.monotonic() + 2
    while True:
        if registered_process_exited(info) is True or (stopping and not runtime.exists()):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(.05)


def read_runtime(path, workspace, *, retire_exited=False):
    path = Path(path)
    restore = ("请先在原窗口完成批次并退出。"
               f"若已确认原后台退出，可将登记文件「{path}」移到其他位置，再重试。")
    try:
        original = path.lstat() if retire_exited else None
        text = read_registration_text(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InputError(f"无法读取图序后台登记文件。「{path}」可能没有读取权限。{restore}") from exc
    except UnicodeError as exc:
        raise InputError("图序后台登记文件内容损坏。" + restore) from exc
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise InputError("图序后台登记文件内容损坏。" + restore) from exc
    require(isinstance(value, dict), "图序后台登记文件内容无效。" + restore)
    token = value.get("token")
    creation_time = value.get(PROCESS_CREATION_FIELD)
    require(isinstance(value.get("workspace"), str) and isinstance(value.get("version"), str)
            and type(value.get("pid")) is int and value["pid"] > 0
            and type(value.get("port")) is int and 1 <= value["port"] <= 65535
            and (PROCESS_CREATION_FIELD not in value or type(creation_time) is int and 0 < creation_time <= 0xffffffffffffffff)
            and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{64}", token),
            "图序后台登记文件内容无效。" + restore)
    if value["workspace"] != str(Path(workspace).resolve()):
        prior_dirs = value.get('default_directory_ids')
        if (prior_dirs and prior_dirs == default_directory_ids(path, workspace)
                and exited_registration(path, text, value, original)):
            return None
        raise InputError(f"图序后台登记属于另一工作区「{value['workspace']}」。请核对所用的运行目录。"
                         "若已搬动或复制项目，请先确认原后台已退出，"
                         f"再把当前项目的登记文件「{path}」移到其他位置，重新启动。")
    if exited_registration(path, text, value, original):
        return None
    try:
        status, health = service_request(value, "GET", "/api/health")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        if exited_registration(path, text, value, original):
            return None
        raise InputError("无法核对已登记的图序后台。请等待原后台回应，或在原窗口结束批次后退出。") from exc
    if not (status == 200 and isinstance(health, dict) and health.get("status") == "ok"
            and health.get("workspace") == value["workspace"] and health.get("version") == value["version"]):
        if exited_registration(path, text, value, original):
            return None
        raise InputError("无法核对已登记的图序后台身份。请在原窗口结束批次后退出。")
    return value, health


def supports_safe_exit(info, health):
    pid = info.get("pid")
    return (health.get("shutdown_protocol") == SAFE_EXIT_PROTOCOL
            and type(pid) is int and pid > 0 and health.get("pid") == pid)


def stop_verified_service(runtime, info):
    active = read_runtime(runtime, info["workspace"])
    require(active and active[0] == info and supports_safe_exit(*active),
            "无法核对旧后台身份或安全退出能力。请在旧窗口等待批次完成后手动退出。")
    try:
        status, response = service_request(info, "POST", "/api/exit")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise InputError("无法请求旧图序后台退出。请在旧窗口点击「退出」，再重试。") from exc
    if status != 200 or not isinstance(response, dict) or response.get("status") != "stopping":
        reason = response.get("error") if isinstance(response, dict) else None
        raise InputError(reason or "旧图序后台没有确认退出。请在旧窗口点击「退出」，再重试。")
    deadline = time.monotonic() + 5
    while runtime.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    require(not runtime.exists(), "旧图序后台正在退出。请稍等片刻，再重新启动。")


@contextmanager
def startup_lock(workspace):
    """Serialize simultaneous double-clicks without retaining a stale lock."""
    workspace = local_input_path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    with (workspace / ".launcher.lock").open("a+b") as stream:
        if stream.seek(0, 2) == 0:
            stream.write(b"0")
            stream.flush()
        deadline = time.monotonic() + 15
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                require(time.monotonic() < deadline, "已有启动器正在启动，请稍后重试")
                time.sleep(0.1)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def require_private_registration(path):
    require_private_output(local_input_path(path), '服务登记文件', '.image-orderer-runtime.json')


def ensure_service(workspace, runtime_directory, version, *, replace_outdated=None):
    workspace, runtime_directory = local_input_path(workspace), local_input_path(runtime_directory)
    runtime = runtime_directory / "server.json"
    require_private_registration(runtime)
    runtime_directory.mkdir(parents=True, exist_ok=True)
    fingerprint = source_fingerprint()
    active = read_runtime(runtime, workspace, retire_exited=True)
    if active:
        info, health = active
        if health["version"] == version and health.get("source_fingerprint") == fingerprint:
            return info
        can_exit = supports_safe_exit(info, health)
        if not can_exit or replace_outdated != info:
            raise OutdatedService(info, can_exit)
        stop_verified_service(runtime, info)

    executable = Path(sys.executable).with_name("python.exe") if os.name == "nt" else Path(sys.executable)
    command = [str(executable), "-E", "-s", "-B", "-X", "utf8", str(Path(__file__).with_name("local_app_v34.py")),
               "--workspace", str(workspace), "--runtime", str(runtime)]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    log_path = runtime_directory / "server.log"
    with log_path.open("ab") as log:
        child = subprocess.Popen(command, stdout=log, stderr=log, creationflags=flags)
    deadline = time.monotonic() + 12
    try:
        while time.monotonic() < deadline:
            active = read_runtime(runtime, workspace)
            if active:
                info, health = active
                require(health["version"] == version and health.get("source_fingerprint") == fingerprint,
                        "本机后台与当前源码不一致。请完成更新并退出旧后台后重试。")
                return info
            if child.poll() is not None:
                raise InputError("本机服务未能启动，详细原因见：" + str(log_path))
            time.sleep(0.1)
        raise InputError("本机服务启动超时，详细原因见：" + str(log_path))
    except InputError:
        if child.poll() is None:
            child.terminate()
        raise
