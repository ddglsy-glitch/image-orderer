"""Build the x64 WebView2 host with Windows .NET Framework and a pinned local SDK."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.request import urlopen
from uuid import uuid4
import zipfile


HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parent / ".local" / "runtime"
SDK_MANIFEST = HERE / "sdk.json"
PARTS = {
    "Microsoft.Web.WebView2.Core.dll": "lib/net462/Microsoft.Web.WebView2.Core.dll",
    "Microsoft.Web.WebView2.WinForms.dll": "lib/net462/Microsoft.Web.WebView2.WinForms.dll",
    "WebView2Loader.dll": "runtimes/win-x64/native/WebView2Loader.dll",
    "LICENSE-WebView2.txt": "LICENSE.txt",
}
EXECUTABLE = "ImageOrderer.exe"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def current_build(path, signature):
    if path.resolve() != path:
        raise ValueError(f"图序构建缓存需使用项目内的普通文件夹。请检查 {path}")
    try:
        saved = json.loads((path / "build.json").read_text("utf-8"))
        return saved["inputs"] == signature and all(
            (path / name).is_file() and digest(path / name) == saved["outputs"][name]
            for name in [*PARTS, EXECUTABLE]
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def prepare_sdk(sdk, work, fetch):
    name = f"microsoft.web.webview2.{sdk['version']}.nupkg"
    package = RUNTIME / "sdk" / name
    if package.is_file() and digest(package) == sdk["sha256"]:
        return package
    if not fetch:
        raise RuntimeError("WebView2 SDK 缓存缺失或校验失败，请重新运行「安装图序.cmd」。")

    staged = work / name
    with urlopen(sdk["download"], timeout=45) as response, staged.open("wb") as output:
        shutil.copyfileobj(response, output)
    if digest(staged) != sdk["sha256"]:
        raise ValueError("下载的 Microsoft WebView2 SDK 校验失败。")
    package.parent.mkdir(exist_ok=True)
    os.replace(staged, package)
    return package


def build(fetch=False):
    sdk = json.loads(SDK_MANIFEST.read_text("utf-8"))
    versions = RUNTIME / "host"
    for directory in (RUNTIME.parent, RUNTIME, versions, RUNTIME / "sdk"):
        if directory.resolve() != directory:
            raise ValueError(f"图序构建缓存需使用项目内的普通文件夹。请检查 {directory}")
    source = HERE / "ImageOrderer.cs"
    signature = [digest(source), digest(Path(__file__)), digest(SDK_MANIFEST)]
    key = hashlib.sha256("".join(signature).encode("ascii")).hexdigest()[:24]
    dest = versions / key
    for candidate in (dest, *sorted(versions.glob(key + "-*"))):
        if current_build(candidate, signature):
            return candidate / EXECUTABLE

    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        raise RuntimeError("缺少 Windows x64 的 .NET Framework C# 编译器，请先运行「安装图序.cmd」。")
    versions.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=versions) as temp:
        work = Path(temp)
        package = prepare_sdk(sdk, work, fetch)
        with zipfile.ZipFile(package) as archive:
            for name, member in PARTS.items():
                component = work / name
                component.write_bytes(archive.read(member))
                if digest(component) != sdk["runtime_artifacts"][name]:
                    raise ValueError(f"WebView2 组件校验失败。{name}")

        refs = [
            "System.Windows.Forms.dll", "System.Drawing.dll", "System.Web.Extensions.dll",
            "Microsoft.Web.WebView2.Core.dll", "Microsoft.Web.WebView2.WinForms.dll",
        ]
        result = subprocess.run(
            [str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
             "/codepage:65001", "/out:" + EXECUTABLE,
             *["/reference:" + ref for ref in refs], str(source)],
            cwd=work,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode:
            detail = (result.stdout + result.stderr).decode("mbcs", errors="replace")
            raise RuntimeError(f"WebView2 桌面窗口编译失败。{detail}")

        outputs = {name: digest(work / name) for name in [*PARTS, EXECUTABLE]}
        (work / "build.json").write_text(json.dumps({"inputs": signature, "outputs": outputs}, indent=2), "utf-8")
        try:
            work.rename(dest)
        except OSError:
            if not dest.exists():
                raise
            if current_build(dest, signature):
                return dest / EXECUTABLE
            # Windows may have an earlier executable or DLL mapped even in a damaged cache.
            dest = versions / (key + "-" + uuid4().hex[:12])
            work.rename(dest)
    return dest / EXECUTABLE


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="download the pinned official NuGet SDK if unavailable")
    try:
        print(build(parser.parse_args().fetch))
    except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"WebView2 窗口准备失败。{exc}\n")
