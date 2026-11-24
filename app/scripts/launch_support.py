"""Start and identify the local service for this checkout."""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

from image_zip import InputError, require


def read_runtime(path, workspace, version):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        require(isinstance(value, dict), "运行配置无效")
        require(value.get("workspace") == str(Path(workspace).resolve()) and value.get("version") == version, "运行配置不匹配")
        token = value.get("token")
        require(type(value.get("port")) is int and 1 <= value["port"] <= 65535
                and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{64}", token), "运行配置无效")
        with closing(http.client.HTTPConnection("127.0.0.1", value["port"], timeout=1)) as connection:
            connection.request("GET", "/api/health", headers={"X-Glassbox-Token": token})
            response = connection.getresponse()
            health = json.loads(response.read())
            require(response.status == 200 and isinstance(health, dict)
                    and health.get("workspace") == value["workspace"] and health.get("version") == version, "不是本机图序服务")
        return value
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return None


@contextmanager
def startup_lock(workspace):
    """Serialize simultaneous double-clicks without retaining a stale lock."""
    workspace = Path(workspace)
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

def ensure_service(workspace, runtime_directory, version):
    workspace, runtime_directory = Path(workspace).resolve(), Path(runtime_directory).resolve()
    runtime_directory.mkdir(parents=True, exist_ok=True)
    runtime = runtime_directory / "server.json"
    info = read_runtime(runtime, workspace, version) if runtime.exists() else None
    if info is None:
        executable = Path(sys.executable).with_name("python.exe") if os.name == "nt" else Path(sys.executable)
        command = [str(executable), "-B", "-X", "utf8", str(Path(__file__).with_name("local_app_v34.py")),
                   "--workspace", str(workspace), "--runtime", str(runtime)]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        with (runtime_directory / "server.log").open("ab") as log:
            child = subprocess.Popen(command, stdout=log, stderr=log, creationflags=flags)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if runtime.exists():
                info = read_runtime(runtime, workspace, version)
                if info:
                    break
            if child.poll() is not None:
                raise InputError("本机服务未能启动，详细原因见：" + str(runtime_directory / "server.log"))
            time.sleep(0.1)
        if info is None:
            child.terminate()  # Only the helper process just created by this launcher.
            raise InputError("本机服务启动超时，详细原因见：" + str(runtime_directory / "server.log"))
    return info
