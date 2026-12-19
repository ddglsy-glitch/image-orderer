"""Test installation, native Shell drops and CLI handoff with synthetic files on Windows."""

import argparse
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from PIL import Image

from probe_desktop import run_isolated


PROJECT = Path(__file__).resolve().parents[1]
INSTALL = "安装图序.cmd"
LAUNCH = "启动图序.cmd"
CLI = "图序CLI.cmd"
HOST_FILES = (
    "ImageOrderer.exe", "Microsoft.Web.WebView2.Core.dll",
    "Microsoft.Web.WebView2.WinForms.dll", "WebView2Loader.dll",
)


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_entry(project, name, *args, expect=0):
    cmd = str(Path(os.environ["WINDIR"]) / "System32/cmd.exe")
    inner = subprocess.list2cmdline([str(project / name), *map(str, args)])
    env = dict(os.environ, IMAGE_ORDERER_TEST_STATE_ROOT=str(project / ".local/test-coordination"),
               PYTHONHOME=str(project / "unrelated-python"), PYTHONPATH=str(project / "unrelated-packages"))
    completed = subprocess.run(
        f'"{cmd}" /d /s /c "{inner}"', executable=cmd, cwd=project.parent,
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
        errors="replace", env=env, timeout=150,
    )
    if expect is None:
        check(completed.returncode != 0, f"{name} should fail when its prerequisite is missing")
    else:
        check(completed.returncode == expect, f"{name} returned {completed.returncode}\n"
              f"{completed.stdout}\n{completed.stderr}")
    return completed


def cli(project, *args):
    return json.loads(run_entry(project, CLI, *args).stdout)


def clean_copy(destination):
    copy_ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "runtime", ".local", ".venv")
    for name in ("app", "host", "tests"):
        shutil.copytree(PROJECT / name, destination / name, ignore=copy_ignore)
    for name in (INSTALL, LAUNCH, CLI, "setup.ps1", "start.ps1", "requirements.txt"):
        shutil.copy2(PROJECT / name, destination / name)


def installed_host(project):
    versions = project / ".local/runtime/host"
    candidates = [folder for folder in versions.iterdir() if (folder / "build.json").is_file()
                  and all((folder / name).is_file() for name in HOST_FILES)]
    check(len(candidates) == 1, "Setup did not create a single reusable WebView2 host")
    return candidates[0]


def install_with_shadowed_python(project):
    # Use real CPython launchers with local probe markers. Keep the machine's py.exe off PATH.
    fixtures = project.parent / "Python lookup"
    alias_env = fixtures / "Microsoft"
    rejected_env = fixtures / "without Tk"
    for folder in (alias_env, rejected_env):
        venv.create(folder, with_pip=False)
        (folder / "Lib/site-packages/probe.pth").write_text(
            f"import pathlib, sys; pathlib.Path({str(folder)!r}, 'used' if '-m' in sys.orig_argv else 'probed').touch(); "
            "sys.modules['tkinter'] = None\n",
            encoding="utf-8",
        )
    alias = alias_env / "WindowsApps"
    (alias_env / "Scripts").rename(alias)
    rejected = rejected_env / "Scripts/python.exe"
    # CPython reports an unsupported -0p on stderr, just as an unusable launcher can.
    shutil.copy2(rejected, rejected.with_name("py.exe"))
    powershell = Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0"
    path = os.pathsep.join(map(str, (alias, rejected.parent, Path(sys.executable).parent, powershell)))
    with patch.dict(os.environ, PATH=path):
        run_entry(project, INSTALL, "-NonInteractive")
        check(not (alias_env / "probed").exists(), "Setup launched the WindowsApps alias")
        check((rejected_env / "probed").is_file() and not (rejected_env / "used").exists(),
              "Setup should test the interpreter without Tk, then use the later working CPython")
        explicit = run_entry(project, INSTALL, "-PythonPath", rejected, "-NonInteractive", expect=None)
        check("Tcl/Tk" in explicit.stdout + explicit.stderr, "An explicit Python without Tk must fail")


def install_twice(project):
    missing = run_entry(project, INSTALL, "-PythonPath", project / "missing Python.exe",
                        "-NonInteractive", expect=None)
    check("CPython" in missing.stdout + missing.stderr or "Python" in missing.stdout + missing.stderr,
          "Setup should explain the missing Python dependency")
    check(not (project / ".venv").exists(), "Missing prerequisite should not create a partial environment")
    install_with_shadowed_python(project)
    venv = project / ".venv"
    check((venv / "Scripts/python.exe").is_file(), "Setup did not create project-local Python")
    config = venv / "pyvenv.cfg"
    original = config.read_text("utf8")
    inherited = original.replace("include-system-site-packages = false", "include-system-site-packages = true")
    check(inherited != original, "Clean setup should use an isolated environment")
    config.write_text(inherited, encoding="utf8")
    run_entry(project, INSTALL, "-NonInteractive")
    check("include-system-site-packages = false" in config.read_text("utf8"),
          "Reinstalling should repair an environment that inherited global packages")
    host = installed_host(project)
    first = sha256(host / "ImageOrderer.exe")
    windowed = venv / "Scripts/pythonw.exe"
    windowed.unlink()
    run_entry(project, INSTALL, "-NonInteractive")
    check(windowed.is_file(), "Repeating setup should repair the default desktop interpreter")
    check(installed_host(project) == host and sha256(host / "ImageOrderer.exe") == first,
          "Repeating setup should reuse the built host")
    print("PASS missing-Python check, clean installation and repeat installation", flush=True)


def fixture(base):
    original, extra = base / "ME1 合成商品图", base / "ME1 补图"
    original.mkdir()
    extra.mkdir()
    samples = {
        original / "Blue-1.jpg": (20, 40, 160),
        original / "Red-1.jpg": (120, 20, 40),
        original / "Red-2.jpg": (210, 60, 30),
        extra / "Green-1.jpg": (20, 180, 70),
    }
    for position in range(2, 10):
        samples[original / f"Blue-{position}.jpg"] = (20, 40, 160 + 8 * position)
    for path, color in samples.items():
        Image.new("RGB", (28, 22), color).save(path)
    report = base / "合成商品报告.xlsx"
    sheet = Workbook()
    sheet.active.append(["seller-sku", "asin1"])
    for pair in [
        ("ME1", "B012345688"),
        ("ME1-Red-S", "B012345678"), ("ME1-Red-M", "B087654321"),
        ("ME1-Blue-S", "B012345679"), ("ME1-Green-S", "B012345670"),
        ("ME2", "B000000020"), ("ME2-Red-S", "B000000021"),
        ("ME2-Red-M-T01", "B000000022"), ("ME2-Red-M-T02", "B000000023"),
        ("ME2-Red-M-T02-MFN", "B000000023"),
        ("ME3", "B000000030"), ("ME3-Blue-S", "B000000031"),
        ("ME3-A-Blue-S", "B000000032"), ("ME3-G-Blue-S", "B000000033"),
        ("ME3-Blue-S-MFN", "B000000031"),
    ]:
        sheet.active.append(pair)
    sheet.save(report)
    hashes = {
        "B012345679.MAIN.jpg": sha256(original / "Blue-1.jpg"),
        "B012345670.MAIN.jpg": sha256(extra / "Green-1.jpg"),
    }
    for position in range(2, 10):
        hashes[f"B012345679.PT{position-1:02d}.jpg"] = sha256(original / f"Blue-{position}.jpg")
    for asin in ("B012345678", "B087654321"):
        hashes[f"{asin}.MAIN.jpg"] = sha256(original / "Red-2.jpg")
        hashes[f"{asin}.PT01.jpg"] = sha256(original / "Red-1.jpg")
    return original, extra, report, hashes


def drop_scenarios(original, extra, report):
    idle = "typeof mayReceiveDrop==='function' && mayReceiveDrop()"
    ready = "!nativeDrop.busy && S.files.length===13 && S.files.filter(f=>f.position===null).length===2"
    row_visible = """(() => {
        const row = document.querySelector('.board .slot-scroll');
        const images = row?.querySelectorAll('.slot img');
        if (scrollY || images?.length !== 9 || row.scrollWidth > row.clientWidth) return false;
        const footer = $('footer').getBoundingClientRect();
        return footer.top < innerHeight && [...images].every(image => {
            const photo = image.getBoundingClientRect();
            const slot = image.closest('.slot').getBoundingClientRect();
            return image.naturalWidth > 0 && photo.width >= 60 && photo.height >= 60 &&
                   slot.left >= 0 && slot.right <= document.documentElement.clientWidth &&
                   slot.top >= 0 && slot.bottom <= footer.top;
        });
    })()"""
    return [
        {"label": "WEBVIEW_IMPORT_SYNTHETIC_XLSX", "paths": [],
         "before": idle + " && !S.session && Object.keys(S.catalog.products).length===0",
         "after": "!S.session",
         "advance": "$('report-button').click(); $('report-path').value="
                    + json.dumps(str(report)) + "; $('report-preview').click();",
         "done": "!$('report-apply').disabled",
         "next": "$('report-apply').click()"},
        {"label": "SHELL_FOLDER_TO_DRAFT", "paths": [str(original)],
         "before": idle + " && !S.session && !!S.catalog.products.ME1",
         "after": "S.files.length===11 && S.session.product==='ME1' && S.files.every(f=>f.position!==null)"},
        *[{"label": f"WEBVIEW_NINE_VISIBLE_{width}x{height}", "paths": [], "viewport": [width, height],
           "before": idle, "after": row_visible} for width, height in [(1366, 768), (1280, 680)]],
        {"label": "SHELL_REPEAT_DOES_NOT_DUPLICATE", "paths": [str(original)],
         "before": idle + " && S.files.length===11",
         "after": "S.files.length===11 && $('notice').textContent.includes('没有新图片')",
         "add_fixture": [str(original / "Red-1.jpg"), str(original / "Red-99.jpg")]},
        {"label": "SHELL_FOLDER_ADDS_NEW_IMAGE", "paths": [str(original)],
         "before": idle + " && S.files.length===11",
         "after": "S.files.length===12 && S.files.filter(f=>f.position===null).length===1 && !nativeDrop.busy"},
        {"label": "SHELL_SUPPLEMENT_PREVIEW_AND_CONFIRM", "paths": [str(extra)],
         "before": idle + " && S.files.length===12",
         "after": "document.getElementById('drop-dialog').open", "advance": "$('drop-apply').click()",
         "done": ready},
        {"label": "WEBVIEW_ORGANIZE_SCOPE_AND_ARCHIVE", "paths": [],
         "before": idle, "after": ready,
         "advance": "setScope({mode:'colors',colors:['Red']}).then(()=>$('organize-package').click())",
         "done": """$('preview-dialog').open && $('preview-rows').children.length===1 &&
                    $('preview-rows').querySelector('img')?.naturalWidth>0 &&
                    $('preview-rows').textContent.includes('Red-1.jpg') &&
                    $('preview-rows').textContent.includes('B087654321') &&
                    $('preview-rows').textContent.includes('移入备用目录 1 张')""",
         "next": "$('preview-dialog').close()"},
        {"label": "WEBVIEW_SLOT_DEFAULT_AND_MISSING_MAIN", "paths": [],
         "before": idle, "after": ready,
         "advance": "$('slot-button').click()",
         "done": """$('slot-dialog').open && $('export-color-mode').value==='colors' &&
                    $('export-colors').querySelector('input:checked')?.value==='Red' &&
                    $('export-colors').querySelectorAll('input:checked').length===1""",
         "next": "$('export-color-mode').value='all'; $('export-color-mode').onchange(); $('slot-zip').click()"},
        {"label": "WEBVIEW_SLOT_CONFIRMATION_AND_SCOPE_SHORTCUT", "paths": [],
         "before": "$('slot-preview-dialog').open",
         "after": """$('slot-scope-warning').textContent.includes('Blue') &&
                     $('slot-preview-summary').textContent.includes('Green 缺 MAIN') &&
                     $('slot-preview-rows').children.length===3 &&
                     $('slot-preview-rows').querySelectorAll('img').length===2""",
         "advance": "$('slot-preview-dialog').close(); $('use-task-scope').click(); $('slot-zip').click()",
         "done": """$('slot-preview-dialog').open && $('slot-scope-warning').hidden &&
                    $('slot-preview-rows').children.length===1 &&
                    $('slot-preview-rows').querySelector('img')?.naturalWidth>0 &&
                    $('slot-preview-rows').textContent.includes('Red-1.jpg') &&
                    T33.slotPreview.colors.join()==='Red' && S.scope.colors.join()==='Red'""",
         "next": "$('slot-preview-dialog').close(); $('slot-dialog').close(); setScope({mode:'all',colors:[]})"},
        {"label": "WEBVIEW_SAVE_REORDERED_DRAFT_AND_END", "paths": [],
         "before": ready + " && S.scope.mode==='all' && S.saved===S.dirty",
         "after": ready,
         "advance": """change(()=>{const rows=M.clone(S.files);
            const named=Object.fromEntries(rows.map(f=>[f.source_path.split(/[\\\\/]/).pop(),f]));
            named['Red-1.jpg'].position=2;
            named['Red-2.jpg'].position=1;
            named['Green-1.jpg'].position=1;
            return rows;}); $('end-session').click();""",
         "done": "!S.session && !nativeDrop.busy && $('notice').textContent.includes('本次已保存')"},
        {"label": "WEBVIEW_REORDER_REQUIRES_REVIEW", "paths": [str(original)],
         "before": idle + " && !S.session",
         "after": "$('drop-dialog').open && !$('drop-new').hidden && !nativeDrop.busy",
         "advance": "$('drop-new').click()",
         "done": """$('drop-dialog').open && !nativeDrop.busy && $('drop-new').disabled &&
                    $('drop-title').textContent.includes('主图') &&
                    $('drop-conflicts').textContent.includes('Red-2.jpg') &&
                    $('drop-conflicts').textContent.includes('Red-1.jpg') &&
                    !$('confirm-reorder').checked && !S.session""",
         "next": "$('confirm-reorder').click()"},
        {"label": "WEBVIEW_RESUME_PRESERVES_POSITIONS", "paths": [],
         "before": "$('drop-dialog').open && !$('drop-new').disabled",
         "after": "!S.session", "advance": "$('drop-resume').click()",
         "done": """!$('drop-dialog').open && !nativeDrop.busy && S.files.length===13 &&
                    S.files.find(f=>f.source_path.endsWith('Red-2.jpg')).position===1 &&
                    S.files.find(f=>f.source_path.endsWith('Red-1.jpg')).position===2 &&
                    S.files.find(f=>f.source_path.endsWith('Red-99.jpg')).position===null""",
         "next": "$('end-session').click()"},
        {"label": "WEBVIEW_END_RESUMED_DRAFT", "paths": [],
         "before": idle, "after": "!S.session && $('notice').textContent.includes('本次已保存')"},
    ]


def sku_review_scenarios(folder):
    return [
        {"label": "WEBVIEW_REVIEW_T02", "paths": [str(folder)],
         "before": "!S.session && mayReceiveDrop()", "after": "S.session?.product==='ME2' && !nativeDrop.busy",
         "advance": "$('organize-package').click()",
         "done": """$('sku-review-dialog').open && $('sku-review-list').children.length===1 &&
                    $('sku-review-list').textContent.includes('ME2-Red-M-T02')""",
         "next": "$('sku-review-ok').click()"},
        {"label": "WEBVIEW_PARTIAL_EXPORT", "paths": [],
         "before": "$('preview-dialog').open", "after": "S.preview.pending_count===1 && S.preview.asin_count===1",
         "advance": "$('execute').click()",
         "done": """S.job?.status==='packaged' && !S.working &&
                     $('result').querySelector('[data-job-action="resume-mapping"]')?.disabled===false""",
         "next": """$('result').querySelector('[data-job-action="resume-mapping"]').click()"""},
        {"label": "WEBVIEW_SUPPLEMENT_T02", "paths": [],
         "before": "$('sku-review-dialog').open", "after": "$('sku-review-list').children.length===1",
         "advance": """const select=$('sku-review-list').querySelector('select');
                     select.value='B000000023'; select.onchange(); $('sku-review-ok').click()""",
         "done": """$('slot-preview-dialog').open && T33.slotPreview.entries.length===1 &&
                    T33.slotPreview.entries[0].asin==='B000000023'""",
         "next": "$('slot-execute').click()"},
        {"label": "WEBVIEW_SUPPLEMENT_COMPLETE", "paths": [],
         "before": "S.job?.operation==='export-only' && S.job.status==='packaged' && !S.working",
         "after": "S.job.pending_count===0 && S.job.asin_count===1",
         "advance": "$('end-session').click()", "done": "!S.session && mayReceiveDrop()"},
    ]


def manual_color_scenarios(folder):
    return [
        {"label": "WEBVIEW_MANUAL_STYLE", "paths": [str(folder)],
         "before": "!S.session && mayReceiveDrop()", "after": "S.session?.product==='ME3' && !nativeDrop.busy",
         "advance": "$('organize-package').click()",
         "done": """$('sku-review-dialog').open && $('sku-review-title').textContent.includes('需要手动映射')
             && $('sku-entry').open && $('sku-existing').hidden && !$('sku-source').hidden &&
             $('sku-source-rows').children.length===3 && $('sku-source-rows').textContent.includes('ME3-G-Blue-S')"""},
        {"label": "WEBVIEW_MANUAL_REJECT_TYPO", "paths": [],
         "before": "$('sku-review-dialog').open", "after": "$('sku-review-list').children.length===0",
         "advance": "$('sku-paste').value='Bleu, B000000032'; $('sku-review-ok').click()",
         "done": "!$('sku-review-error').hidden && $('sku-review-error').textContent.includes('Bleu')"},
        {"label": "WEBVIEW_MANUAL_EXCEL_PASTE", "paths": [],
         "before": "$('sku-review-dialog').open", "after": "!$('sku-review-ok').disabled",
         "advance": r"""$('sku-paste').value='图片颜色\tASIN\nBlue\tB000000032\nBlue\tB000000033';
             $('sku-save').checked=true; $('sku-review-ok').click()""",
         "done": """$('preview-dialog').open && S.preview.asin_count===2 &&
             S.preview.asin_by_color.Blue.join(',')==='B000000032,B000000033'""",
         "next": "$('execute').click()"},
        {"label": "WEBVIEW_MANUAL_COMPLETE", "paths": [],
         "before": "S.job?.status==='packaged' && !S.working",
         "after": "S.job.asin_count===2 && S.job.pending_count===0",
         "advance": "$('end-session').click()", "done": "!S.session && mayReceiveDrop()"},
    ]


def liquidation_scenarios(custom):
    show_default = """$('liquidation-dialog').open && $('liquidation-status').hidden &&
        $('liquidation-slots').querySelectorAll('input:checked').length===9 &&
        $('liquidation-mode').querySelector('[value="asin"]').checked &&
        $('liquidation-input-tip').textContent.includes('父 ASIN') &&
        $('liquidation-template-name').textContent==='默认纯白图' &&
        $('liquidation-template-details').textContent==='1244 × 1610 · JPEG' &&
        $('liquidation-thumbnail').naturalWidth>0"""
    show_custom = """$('liquidation-dialog').open && $('liquidation-status').hidden &&
        $('liquidation-template-name').textContent===""" + json.dumps(custom.name) + """
        && $('liquidation-thumbnail').naturalWidth===19 && !S.session"""
    def enter(values):
        return """(() => {
          const field=$('liquidation-input');
          field.value=""" + json.dumps(values) + """;
          field.dispatchEvent(new Event('input'));
          $('liquidation-preview').click();
        })()"""
    return [
        {"label": "WEBVIEW_LIQUIDATION_DEFAULT", "paths": [],
         "before": "!S.session && typeof externalFiles==='function'", "after": "!S.session",
         "advance": "$('liquidation-button').click()", "done": show_default},
        {"label": "WEBVIEW_LIQUIDATION_BLOCKS_UNKNOWN_PRODUCT", "paths": [],
         "before": show_default, "after": show_default,
         "advance": """$('liquidation-mode').querySelector('[value="product"]').click();""" + enter("ME1\nUNKNOWN"),
         "done": """!$('liquidation-review').hidden && !$('liquidation-problems').hidden &&
             $('liquidation-problem-list').textContent.includes('UNKNOWN') && $('liquidation-run').disabled""",
         "next": "$('liquidation-back').click()"},
        {"label": "WEBVIEW_LIQUIDATION_BATCH_REVIEW", "paths": [],
         "before": "!$('liquidation-setup').hidden", "after": "!$('liquidation-setup').hidden",
         "advance": enter("ME1， ME1"),
         "done": """!$('liquidation-run').disabled && $('liquidation-review-summary').textContent.includes('45 张图片') &&
             $('liquidation-review-summary').textContent.includes('1 个父 ASIN，4 个子 ASIN') &&
             $('liquidation-review-summary').textContent.includes('去重 1 项') &&
             $('liquidation-groups').textContent.includes('父 ASIN B012345688') &&
             $('liquidation-groups').textContent.includes('B087654321')""",
         "next": "$('liquidation-run').click()"},
        {"label": "WEBVIEW_LIQUIDATION_DEFAULT_ZIP", "paths": [],
         "before": "!$('liquidation-result').hidden", "after": "$('liquidation-archives').children.length===1",
         "advance": "$('liquidation-close').click(); $('liquidation-button').click()",
         "done": show_default},
        {"label": "SHELL_LIQUIDATION_CUSTOM_TEMPLATE", "paths": [str(custom)],
         "drop_target": "liquidation-template", "before": show_default, "after": show_custom,
         "advance": "$('liquidation-default-template').click()", "done": show_default},
        {"label": "WEBVIEW_LIQUIDATION_CUSTOM_ASIN_ZIP", "paths": [str(custom)],
         "drop_target": "liquidation-template", "before": show_default, "after": show_custom,
         "advance": """$('liquidation-mode').querySelector('[value="asin"]').click();
             $('liquidation-slots-none').click();
             for (const slot of ['PT06','PT03']) $('liquidation-slots').querySelector('[value='+slot+']').click();"""
                    + enter("B000000001 \t b000000002"),
         "done": """!$('liquidation-run').disabled && $('liquidation-review-summary').textContent.includes('4 张图片') &&
             $('liquidation-review-summary').textContent.includes('PT03') &&
             $('liquidation-review-summary').textContent.includes('PT06') &&
             $('liquidation-groups').textContent.includes('B000000002')""",
         "next": "$('liquidation-back').click()"},
        {"label": "WEBVIEW_LIQUIDATION_RETAIN_SELECTED", "paths": [],
         "before": "!$('liquidation-setup').hidden", "after": "$('liquidation-slots').querySelectorAll('input:checked').length===2",
         "advance": "$('liquidation-preview').click()",
         "done": "!$('liquidation-run').disabled && $('liquidation-review-summary').textContent.includes('4 张图片')",
         "next": "$('liquidation-run').click()"},
        {"label": "WEBVIEW_LIQUIDATION_ARCHIVES_AND_RESET", "paths": [],
         "before": "!$('liquidation-result').hidden", "after": "$('liquidation-archives').children.length===1",
         "advance": "$('liquidation-close').click(); $('liquidation-button').click()", "done": show_default,
         "next": "$('liquidation-close').click()"},
    ]


def native_probe(project, work, origin, token, scenarios):
    scenario = work / "scenarios.json"
    scenario.write_text(json.dumps(scenarios, ensure_ascii=False), encoding="utf-8")
    bin_dir = work / "probe"
    bin_dir.mkdir()
    built = installed_host(project)
    for member in HOST_FILES:
        shutil.copy2(built / member, bin_dir / member)
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    references = [
        *HOST_FILES[:3], "System.Windows.Forms.dll", "System.Drawing.dll",
        "Microsoft.CSharp.dll", "System.Web.Extensions.dll",
    ]
    executable = bin_dir / "NativeDropProbe.exe"
    subprocess.run([str(compiler), "/nologo", "/target:exe", "/platform:x64", "/out:" + executable.name,
                    *("/reference:" + name for name in references), str(project / "tests/NativeDropProbe.cs")],
                   check=True, cwd=bin_dir, creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
    output = work / "probe.txt"
    windows = work / "window-registration"
    while len(str(windows / ("a" * 32 + ".lock"))) <= 260:
        windows /= "nested-registration"
    result = run_isolated([str(executable), f"http://{origin}/?key={token}", str(work / "profile"),
                           str(scenario), "ole", str(output), str(windows)], bin_dir)
    log = output.read_text(encoding="utf-8-sig") if output.exists() else ""
    print(log.rstrip(), flush=True)
    check(result == 0 and log.count(" PASS") == len(scenarios), "Native Shell probe did not finish all scenarios")
    check(windows.is_dir() and not any(windows.glob("*.lock")), "The deep-path window registration was not released")
    # This second window uses the real desktop registry of the isolated service.
    windows = project / ".local/runtime/desktop-windows" / hashlib.sha256(token.encode("ascii")).hexdigest()
    scenario.write_text("[]", encoding="utf-8")
    result = run_isolated([str(executable), f"http://{origin}/?key={token}", str(work / "exit-profile"),
                           str(scenario), "exit", str(output), str(windows)], bin_dir)
    log = output.read_text(encoding="utf-8-sig") if output.exists() else ""
    print(log.rstrip(), flush=True)
    check(result == 0 and "WEBVIEW_EXIT_BUTTON PASS" in log, "Exit did not close the registered desktop window")


def verify_zip(task, expected, output):
    check(task["status"] == "packaged" and task["image_count"] == len(expected),
          "CLI did not package the expected number of images")
    found = {}
    for file in task["zip_files"]:
        path = Path(file).resolve()
        check(path.is_relative_to(output), "ZIP was written outside the test output directory")
        with zipfile.ZipFile(path) as archive:
            check(archive.testzip() is None, "ZIP CRC check failed")
            for name in archive.namelist():
                check(name not in found, f"Duplicate ZIP member: {name}")
                found[name] = hashlib.sha256(archive.read(name)).hexdigest()
    check(found == expected, f"ZIP names or SHA-256 values differ: {found}")


def run_workflow(project):
    workspace = (project / ".local/workspace").resolve()
    runtime = project / ".local/runtime/server.json"
    check(not runtime.exists(), "Smoke test requires a fresh local server")
    check(not workspace.exists() or not any(workspace.iterdir()), "Smoke test requires an empty workspace")
    override = project / ".local/templates/amazon_white_1244x1610_v02.jpg"
    check(not override.exists(), "Smoke test requires an empty local template location")
    default = project / "app/assets/liquidation-white-1244x1610.jpg"
    check(default.is_file(), "Clean copy is missing the bundled white template")
    work = Path(tempfile.mkdtemp(prefix="合成验收 ", dir=project / ".local"))
    original, extra, report, expected = fixture(work)
    special = work / "ME2"
    special.mkdir()
    Image.new("RGB", (28, 22), "red").save(special / "Red-1.jpg")
    manual = work / "ME3"
    manual.mkdir()
    Image.new("RGB", (28, 22), "blue").save(manual / "Blue-1.jpg")
    output = (work / "输出 ZIP").resolve()
    output.mkdir()
    custom = work / "合成粉图.png"
    Image.new("RGB", (19, 21), "pink").save(custom)
    cli(project, "settings", "--output-root", output)
    run_entry(project, LAUNCH, "--no-browser")
    server = json.loads(runtime.read_text(encoding="utf-8"))
    check(Path(server["workspace"]).resolve() == workspace, "Launcher selected a different workspace")
    origin = f"127.0.0.1:{server['port']}"
    connection = http.client.HTTPConnection("127.0.0.1", server["port"], timeout=5)
    try:
        run_entry(project, LAUNCH, "--no-browser")
        check(json.loads(runtime.read_text(encoding="utf-8")) == server, "Repeated launcher should reuse its own service")
        native_probe(project, work, origin, server["token"],
                     drop_scenarios(original, extra, report) + sku_review_scenarios(special)
                     + manual_color_scenarios(manual) + liquidation_scenarios(custom))
        for _ in range(50):
            if not runtime.exists():
                break
            time.sleep(.1)
        check(not runtime.exists(), "Last registered window left the desktop backend running")
        print("PASS last registered window stopped its local backend")
    except Exception:
        service_log = runtime.with_name("server.log")
        if service_log.exists():
            print(service_log.read_text(encoding="utf-8", errors="replace")
                  .replace(server["token"], "<local token>")[-4000:], flush=True)
        raise
    finally:
        try:
            if runtime.exists():
                connection.request("POST", "/api/exit", body=b"{}", headers={
                    "Origin": "http://" + origin, "Content-Type": "application/json",
                    "X-Glassbox-Token": server["token"],
                })
                response = connection.getresponse()
                response.read()
                check(response.status == 200, "Could not stop the synthetic workspace's service")
        finally:
            connection.close()
        for _ in range(40):
            if not runtime.exists():
                break
            time.sleep(0.1)
        check(not runtime.exists(), "Synthetic workspace's service did not stop")
        # The service unregisters before Python releases the redirected log.
        for _ in range(40):
            try:
                runtime.with_name("server.log").unlink(missing_ok=True)
                break
            except PermissionError:
                time.sleep(.1)

    liquidation_files = list(output.glob("清算图包-*/*.zip"))
    check(len(liquidation_files) == 2, "The desktop should publish two distinct liquidation ZIPs")
    by_count = {}
    for path in liquidation_files:
        with zipfile.ZipFile(path) as archive:
            by_count[len(archive.namelist())] = path
    slots = ["MAIN", *(f"PT{number:02d}" for number in range(1, 9))]
    for asins, template, selected_slots in [
        (["B012345688", "B012345678", "B087654321", "B012345679", "B012345670"], default, slots),
        (["B000000001", "B000000002"], custom, ["PT03", "PT06"]),
    ]:
        expected_liquidation = {
            f"{asin}.{slot}{template.suffix}": sha256(template) for asin in asins for slot in selected_slots
        }
        size = len(expected_liquidation)
        check(size in by_count, f"Missing liquidation ZIP with {size} images")
        verify_zip({"status": "packaged", "image_count": size, "zip_files": [by_count[size]]},
                   expected_liquidation, output)
    print("PASS verified the bundled white and Shell-dropped custom liquidation ZIPs")

    status = cli(project, "status")
    check(status["catalog"]["version"] and "ME1" in status["catalog"]["products"], "CLI could not read the GUI report")
    sessions = [row for row in status["recent_sessions"] if Path(row["root"]).resolve() == original.resolve()]
    check(len(sessions) == 1, "CLI could not read exactly one draft from the desktop")
    sid = sessions[0]["session_id"]
    draft = cli(project, "export", "--session", sid, "--output", work / "桌面草稿.json")
    check(draft["catalog_version"] == status["catalog"]["version"], "Draft report version differs from the imported report")
    preview = cli(project, "preview", "--session", sid, "--action", "package", "--output-root", output)
    check(preview["output_count"] == len(expected), "Unexpected number of ZIP members in CLI preview")
    saved_hashes = {Path(row["source_path"]): row["sha256"] for row in draft["files"]}
    check(all(sha256(path) == checksum for path, checksum in saved_hashes.items()),
          "Read-only CLI preview modified the saved draft's files")
    task = cli(project, "run", "--preview-id", preview["preview_id"])
    receipt = cli(project, "status", "--task", task["task_id"], "--session", sid)
    check(receipt["task_id"] == task["task_id"] and receipt["status"] == "packaged",
          "CLI status did not return the requested batch")
    verify_zip(task, expected, output)
    check(sha256(extra / "Green-1.jpg") == expected["B012345670.MAIN.jpg"], "External source was modified")
    restored = cli(project, "undo", "--task", task["task_id"])
    restored_by_id = {row["id"]: row for row in restored["files"]}
    for row in draft["files"]:
        path = Path(restored_by_id[row["id"]]["source_path"]).resolve()
        old = Path(row["source_path"]).resolve()
        check(path.name == old.name and sha256(path) == row["sha256"], "Undo did not restore name and bytes")
        if row["position"] is not None:
            check(path == old, "A selected image was not restored at its original path")
        else:
            archive = Path(preview["archive_root"]).resolve().parent
            check(path.is_relative_to(archive), "The unselected image should stay in the archive after filename undo")
    verify_zip(task, expected, output)
    check((project / ".local/test-coordination/root-locks-v1").is_dir(),
          "The synthetic workflow should coordinate its transactions inside the test project")
    print(f"PASS CLI read the GUI draft, previewed, verified {len(expected)} ZIP names and SHA-256 values, and undid file renaming")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepared", action="store_true",
                      help="run only the workflow in this already-initialized empty test copy")
    mode.add_argument("--demo", action="store_true", help="create a local synthetic report and photos for manual use")
    args = parser.parse_args()
    if args.demo:
        directory = PROJECT / ".local"
        directory.mkdir(exist_ok=True)
        sample = Path(tempfile.mkdtemp(prefix="图序样例 ", dir=directory))
        original, extra, report, _ = fixture(sample)
        print(f"商品报告 {report}\n拖入主图文件夹 {original}\n可选补图文件夹 {extra}")
        return
    if args.prepared:
        run_workflow(PROJECT)
        return
    temp_root = Path(tempfile.gettempdir()).resolve()
    with tempfile.TemporaryDirectory(prefix="ImageOrderer-Smoke-", dir=temp_root) as folder:
        scratch = Path(folder).resolve()
        check(scratch.parent == temp_root and scratch.name.startswith("ImageOrderer-Smoke-"),
              "Unexpected temporary directory")
        destination = scratch / "图序 独立验收"
        destination.mkdir()
        clean_copy(destination)
        install_twice(destination)
        run_workflow(destination)


if __name__ == "__main__":
    main()
