"""Validate dependency errors and local backend identity without opening a desktop window."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from queue import Empty, Queue
import runpy
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

SCRIPTS = Path(__file__).resolve().parents[1] / 'app' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

from image_zip import InputError
from launch_support import (PROCESS_CREATION_FIELD, OutdatedService, WindowAdmissionError, ensure_service, read_runtime,
                            registered_process_exited, reserve_desktop_window,
                            runtime_process_fields, service_request, source_fingerprint, verify_window_admission,
                            windows_process_state)
from launch_v34 import launch
from local_app_v3 import service_registration
from local_app_v34 import LocalServer, VERSION


class DesktopLaunchTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory(prefix='image-orderer-launch-'))
        self.base = Path(temp).resolve()
        self.enterContext(patch.dict(os.environ, {'IMAGE_ORDERER_TEST_STATE_ROOT': str(self.base / 'locks')}))
        self.workspace = self.base / 'workspace'
        self.runtime_directory = self.base / 'runtime'
        self.runtime_directory.mkdir()
        self.runtime = self.runtime_directory / 'server.json'

    def test_custom_service_registration_in_checkout_requires_a_private_filename(self):
        project = self.base / 'project'
        project.mkdir()
        shutil.copyfile(SCRIPTS.parents[1] / '.gitignore', project / '.gitignore')
        git_env = dict(os.environ)
        subprocess.run(['git', 'init', '-q', str(project)], env=git_env, check=True)
        value = {'workspace': str(self.workspace), 'token': '0' * 64}
        unsafe = project / 'unignored' / 'server.json'
        approved = project / 'loopback.image-orderer-runtime.json'
        with patch('project_paths.PROJECT_ROOT', project):
            with self.assertRaisesRegex(InputError, r'\.image-orderer-runtime\.json'):
                ensure_service(self.workspace, unsafe.parent, VERSION)
            with self.assertRaisesRegex(InputError, r'\.image-orderer-runtime\.json'):
                with service_registration(unsafe, value):
                    self.fail('a registration was written to an ordinary checkout path')
            self.assertFalse(unsafe.parent.exists())
            with service_registration(approved, value):
                self.assertEqual(json.loads(approved.read_bytes()), value)
                subprocess.run(['git', '-C', str(project), '-c', 'core.excludesFile=' + os.devnull,
                                'check-ignore', '--quiet', '--', approved.name], env=git_env, check=True)
            self.assertFalse(approved.exists())

    def existing_backend(self):
        server = LocalServer(self.workspace, runtime_directory=self.runtime_directory)
        info = {'port': server.server_port, 'token': server.token, 'pid': os.getpid(),
                'workspace': str(self.workspace), 'version': VERSION}
        self.runtime.write_text(json.dumps(info), encoding='utf-8')

        def serve():
            try:
                server.serve_forever(poll_interval=.01)
            finally:
                server.server_close()
                self.runtime.unlink(missing_ok=True)

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()

        def close_backend():
            if worker.is_alive():
                server.shutdown()
                worker.join(timeout=5)

        self.addCleanup(close_backend)
        return server, info

    def load_home(self, info):
        with closing(HTTPConnection('127.0.0.1', info['port'], timeout=3)) as connection:
            connection.request('GET', '/?key=' + info['token'])
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 200)

    def test_headless_service_does_not_exit_after_home_request(self):
        server, info = self.existing_backend()
        self.assertTrue(verify_window_admission(info))
        self.load_home(info)
        self.assertIsNone(server.next_desktop_check)
        self.assertEqual(service_request(info, 'GET', '/api/health')[0], 200)

    @unittest.skipUnless(os.name == 'nt', 'Windows native window registration uses file sharing')
    def test_window_closed_before_webview_loaded_stops_service(self):
        server, info = self.existing_backend()
        with reserve_desktop_window(server.desktop_windows):
            self.assertTrue(verify_window_admission(info))
        self.wait_for_desktop_shutdown()

    @unittest.skipUnless(os.name == 'nt', 'Windows native window registration uses file sharing')
    def test_last_registered_window_stops_service_after_active_work_only(self):
        server, info = self.existing_backend()
        with server.shutdown_protected_request():
            with reserve_desktop_window(server.desktop_windows):
                self.load_home(info)
                self.assertIsNotNone(server.next_desktop_check)
            time.sleep(.6)
            self.assertEqual(service_request(info, 'GET', '/api/health')[0], 200)
        self.wait_for_desktop_shutdown()

    @unittest.skipUnless(os.name == 'nt', 'Windows native window registration uses file sharing')
    def test_closing_second_then_last_window_stops_desktop_service(self):
        server, info = self.existing_backend()
        with reserve_desktop_window(server.desktop_windows):
            with reserve_desktop_window(server.desktop_windows):
                self.load_home(info)
            time.sleep(.6)
            self.assertEqual(service_request(info, 'GET', '/api/health')[0], 200)
        self.wait_for_desktop_shutdown()

    def wait_for_desktop_shutdown(self):
        deadline = time.monotonic() + 4
        while self.runtime.exists() and time.monotonic() < deadline:
            time.sleep(.025)
        self.assertFalse(self.runtime.exists(), 'last window left an idle desktop service running')

    @unittest.skipUnless(os.name == 'nt', 'Windows installer runtime registry check')
    def test_setup_distinguishes_missing_and_outdated_webview_runtime(self):
        probe = self.base / 'probe-webview-runtime.ps1'
        probe.write_text("""
param($SetupPath, $MachineRuntime, $UserRuntime)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$webViewInstallUrl = 'https://developer.microsoft.com/en-us/microsoft-edge/webview2/'
$source = [System.Management.Automation.Language.Parser]::ParseFile($SetupPath, [ref]$null, [ref]$null)
$definition = $source.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq 'Confirm-WebViewRuntime'
}, $false)
. ([scriptblock]::Create($definition.Extent.Text))
function Get-ItemProperty($LiteralPath, $Name, $ErrorAction) {
    $version = if ($LiteralPath -like 'HKCU:*') { $UserRuntime } else { $MachineRuntime }
    if ($version -ne 'absent') { [pscustomobject]@{pv = $version} }
}
try { Confirm-WebViewRuntime } catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
""", encoding='utf-8-sig')
        setup = SCRIPTS.parents[1] / 'setup.ps1'
        for machine, user, diagnostic in (
            ('114.0.1823.31', '112.0.1722.45', '114.0.1823.31'),
            ('invalid', '0.0.0.0', '未检测到'),
            ('114.0.1823.32', 'absent', None),
            ('114.0.1823.31', '115.0.1901.177', None),
        ):
            with self.subTest(machine=machine, user=user):
                result = subprocess.run([
                    'powershell.exe', '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                    '-File', str(probe), str(setup), machine, user,
                ], capture_output=True, encoding='utf-8', timeout=20, check=False)
                self.assertEqual(result.returncode, 0 if diagnostic is None else 1, result.stdout + result.stderr)
                if diagnostic is not None:
                    self.assertIn(diagnostic, result.stderr)
                    self.assertIn('114.0.1823.32', result.stderr)
                    self.assertIn('/microsoft-edge/webview2/', result.stderr)

    def test_missing_dependency_produces_an_install_message_before_startup(self):
        result = subprocess.run([
            sys.executable, '-B', '-S', '-X', 'utf8', str(SCRIPTS / 'launch_v34.py'),
            '--no-browser', '--workspace', str(self.workspace), '--runtime', str(self.runtime_directory),
        ], capture_output=True, encoding='utf-8', check=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('PIL.Image', result.stderr)
        self.assertIn('安装图序.cmd', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.runtime.exists())

    def test_cli_serve_prints_an_authenticated_loopback_entry(self):
        for entry in ('workflow.py', 'workflow_v31.py', 'workflow_v32.py', 'workflow_v33.py', 'workflow_v34.py'):
            with self.subTest(entry=entry), subprocess.Popen(
                [sys.executable, '-B', '-X', 'utf8', str(SCRIPTS / entry), 'serve',
                 '--workspace', str(self.workspace)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, encoding='utf8',
            ) as process:
                lines = Queue()
                reader = threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True)
                reader.start()
                try:
                    try:
                        line = lines.get(timeout=6)
                    except Empty:
                        self.fail('serve did not announce the loopback entry')
                    parts = line.split()
                    self.assertTrue(parts, 'serve exited before announcing the loopback entry')
                    entry_url = urlsplit(parts[-1])
                    self.assertEqual((entry_url.scheme, entry_url.hostname, entry_url.path),
                                     ('http', '127.0.0.1', '/'))
                    self.assertIsNotNone(entry_url.port)
                    with closing(HTTPConnection(entry_url.hostname, entry_url.port, timeout=5)) as connection:
                        connection.request('GET', '/')
                        denied = connection.getresponse()
                        self.assertIn(denied.status, (400, 403))
                        self.assertNotIn('nonce-', denied.getheader('Content-Security-Policy', ''))
                        self.assertIsNone(denied.getheader('Set-Cookie'))
                        denied.read()
                        nonces = set()
                        for _ in range(2):
                            connection.request('GET', '/?' + entry_url.query)
                            response = connection.getresponse()
                            self.assertEqual(response.status, 200)
                            cookie = response.getheader('Set-Cookie', '').partition(';')[0]
                            self.assertTrue(cookie.startswith(f'glassbox_{entry_url.port}='))
                            self.assertNotEqual(cookie.partition('=')[2], parse_qs(entry_url.query)['key'][0])
                            script = re.search(r'<script nonce="([0-9a-f]+)">window\.BOOT=', response.read().decode())
                            self.assertIsNotNone(script)
                            nonce = script[1]
                            self.assertIn(f"'nonce-{nonce}'", response.getheader('Content-Security-Policy', ''))
                            self.assertNotIn(nonce, entry_url.query)
                            nonces.add(nonce)
                        self.assertEqual(len(nonces), 2)
                        connection.request('GET', '/', headers={'Cookie': cookie})
                        reload = connection.getresponse()
                        self.assertEqual(reload.status, 200)
                        boot = re.search(rb'window\.BOOT=(.*?);</script>', reload.read())
                        self.assertIsNone(json.loads(boot[1])['token'])
                finally:
                    process.terminate()
                    process.wait(timeout=5)
                    reader.join(timeout=5)

    def test_direct_serve_never_replaces_existing_registration_or_business_files(self):
        from http.server import ThreadingHTTPServer
        from local_app_v3 import serve as v30
        from local_app_v31 import serve as v31
        from local_app_v32 import serve as v32
        from local_app_v33 import serve as v33
        from local_app_v34 import serve as v34

        _, live = self.existing_backend()
        report = self.base / 'report.txt'
        report.write_bytes(b'seller-sku\tasin1\nME42-Red-S\tB000000091\n')
        for serve in (v30, v31, v32, v33, v34):
            for path in (report, self.runtime):
                with self.subTest(entry=serve.__module__, path=path.name):
                    before = path.stat().st_ino, path.read_bytes()
                    with patch.object(ThreadingHTTPServer, 'serve_forever') as started:
                        with self.assertRaisesRegex(InputError, '登记.*已存在'):
                            serve(self.workspace, runtime=path)
                        started.assert_not_called()
                    self.assertEqual((path.stat().st_ino, path.read_bytes()), before)
        self.assertEqual(read_runtime(self.runtime, self.workspace)[0], live)

    def test_direct_serve_leaves_a_replacement_at_shutdown(self):
        from http.server import ThreadingHTTPServer
        from local_app_v34 import serve

        replacement = self.base / 'replacement.json'
        def replace_while_running(*args, **kwargs):
            replacement.write_bytes(self.runtime.read_bytes())
            self.assertNotEqual(self.runtime.stat().st_ino, replacement.stat().st_ino)
            replacement.replace(self.runtime)
        with patch.object(ThreadingHTTPServer, 'serve_forever', side_effect=replace_while_running):
            with self.assertRaisesRegex(InputError, '登记.*已变化'):
                serve(self.workspace, runtime=self.runtime)
        self.assertEqual(json.loads(self.runtime.read_bytes())['pid'], os.getpid())

    def test_fingerprint_uses_source_and_ignores_workspace_data(self):
        project = self.base / 'project'
        scripts = project / 'app' / 'scripts'
        assets = project / 'app' / 'assets'
        scripts.mkdir(parents=True)
        assets.mkdir()
        (project / 'requirements.txt').write_text('requirement\n', encoding='utf-8')
        (scripts / 'server.py').write_text('original\n', encoding='utf-8')
        (assets / 'window.html').write_text('old\n', encoding='utf-8')
        before = source_fingerprint(project)
        (project / 'business-data.tsv').write_text('irrelevant\n', encoding='utf-8')
        self.assertEqual(source_fingerprint(project), before)
        (assets / 'window.html').write_text('new\n', encoding='utf-8')
        self.assertNotEqual(source_fingerprint(project), before)

    def test_same_version_backend_with_changed_or_missing_fingerprint_is_not_reused(self):
        server, info = self.existing_backend()
        loaded = server.source_fingerprint
        with patch('launch_support.subprocess.Popen') as spawn:
            self.assertEqual(ensure_service(self.workspace, self.runtime_directory, VERSION), info)
            for current in ('f' * 64, None):
                with self.subTest(fingerprint=current):
                    # Change what the launcher sees while the backend keeps the value it started with.
                    if current is None:
                        server.source_fingerprint = None  # Legacy health did not report the fingerprint.
                    with patch('launch_support.source_fingerprint', return_value=current or loaded):
                        with self.assertRaisesRegex(OutdatedService, '旧窗口.*退出'):
                            ensure_service(self.workspace, self.runtime_directory, VERSION)
                    self.assertTrue(self.runtime.exists())
            spawn.assert_not_called()

    def test_explicit_replacement_respects_busy_backend_and_only_spawns_after_exit(self):
        server, info = self.existing_backend()
        server.source_fingerprint = '0' * 64
        with patch('launch_support.subprocess.Popen', side_effect=OSError('synthetic new launch')) as spawn:
            server.sessions.busy.add('synthetic job')
            with self.assertRaisesRegex(InputError, '任务正在运行'):
                ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
            self.assertTrue(self.runtime.exists())
            spawn.assert_not_called()
            server.sessions.busy.clear()

            def review_accepted_after_health_check(info, method, endpoint):
                if method == 'POST':
                    server.pipeline.reviewed_pack_jobs.add('synthetic review')
                return service_request(info, method, endpoint)

            with patch('launch_support.service_request', side_effect=review_accepted_after_health_check):
                with self.assertRaisesRegex(InputError, '任务正在运行'):
                    ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
            self.assertTrue(self.runtime.exists())
            spawn.assert_not_called()
            server.pipeline.reviewed_pack_jobs.clear()

            with self.assertRaisesRegex(OSError, 'synthetic new launch'):
                ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
            self.assertFalse(self.runtime.exists())
            self.assertIsNone(read_runtime(self.runtime, self.workspace))
            spawn.assert_called_once()

    def test_legacy_backend_is_never_asked_to_exit_even_with_confirmation(self):
        server, info = self.existing_backend()
        server.source_fingerprint = None
        server.shutdown_protocol = None
        old_job = server.pipeline.tasks / ('v3-' + '0' * 24) / 'task.json'
        old_job.parent.mkdir()
        old_job.write_text(json.dumps({'status': 'running', 'stage': 'reviewed-packaging',
                                      'worker_pid': info['pid']}), encoding='utf-8')
        with (patch('launch_support.stop_verified_service') as stop,
              patch('launch_support.subprocess.Popen') as spawn):
            with self.assertRaisesRegex(OutdatedService, '检查后打包全部完成') as failure:
                ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
            self.assertFalse(failure.exception.can_exit)
            self.assertTrue(self.runtime.exists())
            self.assertEqual(json.loads(old_job.read_text(encoding='utf-8'))['status'], 'running')
            stop.assert_not_called()
            spawn.assert_not_called()

    def test_confirmation_does_not_authorize_stopping_a_different_backend(self):
        server, old = self.existing_backend()
        server.source_fingerprint = '0' * 64
        server.token = 'f' * 64
        self.runtime.write_text(json.dumps({**old, 'token': server.token}), encoding='utf-8')
        with (patch('launch_support.stop_verified_service') as stop,
              patch('launch_support.subprocess.Popen') as spawn):
            with self.assertRaises(OutdatedService):
                ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=old)
            stop.assert_not_called()
            spawn.assert_not_called()

    def test_unverified_registered_backend_is_not_stopped_or_replaced(self):
        _, info = self.existing_backend()
        self.runtime.write_text(json.dumps({**info, 'token': 'f' * 64}), encoding='utf-8')
        with (patch('launch_support.stop_verified_service') as stop,
              patch('launch_support.subprocess.Popen') as spawn):
            with self.assertRaisesRegex(InputError, '无法核对.*后台身份'):
                ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
            stop.assert_not_called()
            spawn.assert_not_called()

    def test_invalid_registrations_are_not_treated_as_no_backend(self):
        _, info = self.existing_backend()
        for content, message in (
            (b'{invalid json', '登记文件内容损坏'),
            (b'\xff', '登记文件内容损坏'),
            (b'{}', '登记文件内容无效'),
            (json.dumps({**info, PROCESS_CREATION_FIELD: True}).encode('utf-8'), '登记文件内容无效'),
            (json.dumps({**info, 'workspace': str(self.base / 'other')}).encode('utf-8'), '属于另一工作区'),
        ):
            with self.subTest(message=message):
                self.runtime.write_bytes(content)
                with (patch('launch_support.service_request') as request,
                      patch('launch_support.subprocess.Popen') as spawn):
                    with self.assertRaisesRegex(InputError, message):
                        ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
                    request.assert_not_called()
                    spawn.assert_not_called()
                self.assertEqual(self.runtime.read_bytes(), content)

    @unittest.skipUnless(os.name == 'nt', 'Windows registration sharing')
    def test_transient_registration_sharing_preserves_identity_checks(self):
        _, info = self.existing_backend()
        text = self.runtime.read_text(encoding='utf8')
        denied = PermissionError(13, 'Permission denied')
        # Built-in text open reports errno 13 without winerror during atomic replacement.
        with (patch.object(Path, 'read_text', side_effect=[denied, text]),
              patch('launch_support.subprocess.Popen') as spawn):
            self.assertEqual(ensure_service(self.workspace, self.runtime_directory, VERSION), info)
            spawn.assert_not_called()
        updated = json.dumps({**info, 'token': 'f' * 64})
        with (patch.object(Path, 'read_text', side_effect=[text, denied, updated]),
              patch('launch_support.registered_process_exited', return_value=True),
              patch('launch_support.service_request') as request):
            with self.assertRaisesRegex(InputError, '登记已变化'):
                read_runtime(self.runtime, self.workspace)
            request.assert_not_called()

    def test_unreadable_registration_blocks_startup_and_exit(self):
        _, info = self.existing_backend()
        original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path == self.runtime:
                raise PermissionError('synthetic file sharing failure')
            return original_read(path, *args, **kwargs)

        with (patch.object(Path, 'read_text', read),
              patch('launch_support.service_request') as request,
              patch('launch_support.subprocess.Popen') as spawn):
            with self.assertRaisesRegex(InputError, '无法读取图序后台登记文件'):
                ensure_service(self.workspace, self.runtime_directory, VERSION, replace_outdated=info)
            request.assert_not_called()
            spawn.assert_not_called()
        self.assertEqual(read_runtime(self.runtime, self.workspace)[0], info)

    def test_exited_registration_does_not_contact_a_reused_port(self):
        _, info = self.existing_backend()
        with subprocess.Popen([sys._base_executable, '-B', '-c', 'pass']) as child:
            self.assertEqual(child.wait(timeout=5), 0)
            pid = child.pid
        del child
        self.runtime.write_text(json.dumps({**info, 'pid': pid}), encoding='utf-8')
        with patch('launch_support.service_request') as request:
            self.assertIsNone(read_runtime(self.runtime, self.workspace))
            request.assert_not_called()
        self.assertEqual(json.loads(self.runtime.read_text(encoding='utf-8'))['pid'], pid)

    def test_moving_the_default_directories_recovers_only_the_exited_original(self):
        original, moved = self.base / 'before', self.base / 'after'
        workspace, runtime = original / '.local/workspace', original / '.local/runtime'
        workspace.mkdir(parents=True)
        with subprocess.Popen([sys._base_executable, '-B', '-c', 'pass']) as child:
            self.assertEqual(child.wait(timeout=5), 0)
            dead_pid = child.pid
        info = dict(workspace=str(workspace), port=4567, pid=dead_pid, token='b' * 64, version=VERSION)
        with (patch('launch_support.DEFAULT_WORKSPACE', workspace), patch('launch_support.DEFAULT_RUNTIME', runtime),
              service_registration(runtime / 'server.json', info), patch('launch_support.service_request') as request):
            original.rename(moved)
            current, registry = moved / '.local/workspace', moved / '.local/runtime/server.json'
            recorded = registry.read_bytes()
            self.assertIn('default_directory_ids', json.loads(recorded))
            with (patch('launch_support.DEFAULT_WORKSPACE', current), patch('launch_support.DEFAULT_RUNTIME', registry.parent)):
                for live in (False, None):
                    with patch('launch_support.registered_process_exited', return_value=live):
                        with self.assertRaisesRegex(InputError, '属于另一工作区'):
                            read_runtime(registry, current, retire_exited=True)
                        self.assertEqual(registry.read_bytes(), recorded)
                self.assertIsNone(read_runtime(registry, current, retire_exited=True))
                self.assertFalse(registry.exists())
            request.assert_not_called()

    def test_copied_legacy_or_custom_registration_keeps_manual_recovery_instructions(self):
        original, copied = self.base / 'original', self.base / 'copied'
        workspace, runtime = original / '.local/workspace', original / '.local/runtime'
        workspace.mkdir(parents=True)
        info = dict(workspace=str(workspace), port=4567, pid=os.getpid(), token='d' * 64, version=VERSION)
        with (patch('launch_support.DEFAULT_WORKSPACE', workspace), patch('launch_support.DEFAULT_RUNTIME', runtime),
              service_registration(runtime / 'server.json', info)):
            shutil.copytree(original, copied)
        current, registry = copied / '.local/workspace', copied / '.local/runtime/server.json'
        recorded = registry.read_bytes()
        with (patch('launch_support.DEFAULT_WORKSPACE', current), patch('launch_support.DEFAULT_RUNTIME', registry.parent),
              patch('launch_support.registered_process_exited', return_value=True), patch('launch_support.service_request') as request):
            for data, target in [(recorded, registry), (json.dumps(info).encode(), registry), (recorded, self.runtime)]:
                target.write_bytes(data)
                with self.assertRaisesRegex(InputError, '若已搬动或复制项目') as problem:
                    read_runtime(target, current, retire_exited=True)
                self.assertIn(str(target), str(problem.exception))
                self.assertEqual(target.read_bytes(), data)
            request.assert_not_called()

    def test_unreachable_backend_registration_with_live_or_unknown_pid_is_not_replaced(self):
        _, info = self.existing_backend()
        for state in (False, None):
            for failure in (TimeoutError, ConnectionRefusedError):
                with (self.subTest(state=state, failure=failure),
                      patch('launch_support.registered_process_exited', return_value=state),
                      patch('launch_support.service_request', side_effect=failure),
                      patch('launch_support.subprocess.Popen') as spawn):
                    with self.assertRaisesRegex(InputError, '无法核对已登记的图序后台'):
                        ensure_service(self.workspace, self.runtime_directory, VERSION)
                    spawn.assert_not_called()
                    self.assertEqual(json.loads(self.runtime.read_text(encoding='utf-8')), info)

    @unittest.skipUnless(os.name == 'nt', 'Windows process creation FILETIME')
    def test_launch_replaces_a_reused_pid_registration_without_stopping_the_other_process(self):
        old_creation = runtime_process_fields()[PROCESS_CREATION_FIELD]
        old_port = self.enterContext(socket.socket())
        old_port.bind(('127.0.0.1', 0))
        other = subprocess.Popen([sys._base_executable, '-B', '-c', 'import time; time.sleep(60)'])

        def stop_fixture_process():
            if other.poll() is None:
                other.terminate()
            other.wait(timeout=5)

        self.addCleanup(stop_fixture_process)
        exited, creation_time = windows_process_state(other.pid)
        self.assertIs(exited, False)
        self.assertGreater(creation_time, old_creation)
        old = {'port': old_port.getsockname()[1], 'token': 'a' * 64, 'pid': other.pid,
               'workspace': str(self.workspace), 'version': VERSION, PROCESS_CREATION_FIELD: old_creation}
        self.runtime.write_text(json.dumps(old), encoding='utf-8')

        def stop_fixture_backend():
            active = read_runtime(self.runtime, self.workspace)
            if not active or active[0]['token'] == old['token']:
                return
            current, _ = active
            self.assertNotEqual(current['pid'], other.pid)
            status, result = service_request(current, 'POST', '/api/exit')
            self.assertEqual((status, result['status']), (200, 'stopping'))
            # The registration disappears before Python exits. The Windows venv
            # redirector can retain the inherited log handle until its own exit.
            log = self.runtime_directory / 'server.log'
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if registered_process_exited(current) is True:
                    try:
                        log.unlink(missing_ok=True)
                        break
                    except PermissionError as error:
                        if error.winerror != 32:
                            raise
                time.sleep(.02)
            self.assertIs(registered_process_exited(current), True)
            self.assertFalse(log.exists())
            self.assertFalse(self.runtime.exists())

        self.addCleanup(stop_fixture_backend)
        checkout = self.base / 'launcher-source'
        shutil.copytree(SCRIPTS.parent, checkout / 'app', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copyfile(SCRIPTS.parents[1] / 'requirements.txt', checkout / 'requirements.txt')
        launcher = checkout / 'app' / 'scripts' / 'launch_v34.py'
        command = [sys.executable, '-B', '-X', 'utf8', str(launcher), '--no-browser',
                   '--workspace', str(self.workspace), '--runtime', str(self.runtime_directory)]
        opened = subprocess.run(command, capture_output=True, encoding='utf8', timeout=20, check=False)
        self.assertEqual(opened.returncode, 0, opened.stderr + opened.stdout)
        current, health = read_runtime(self.runtime, self.workspace)
        self.assertEqual((current['port'], health['pid']), (json.loads(opened.stdout)['port'], current['pid']))
        self.assertEqual(windows_process_state(current['pid']), (False, current[PROCESS_CREATION_FIELD]))
        self.assertNotEqual(current['pid'], other.pid)
        self.assertIsNone(other.poll())
        reused = subprocess.run(command, capture_output=True, encoding='utf8', timeout=20, check=False)
        self.assertEqual(reused.returncode, 0, reused.stderr + reused.stdout)
        self.assertEqual(json.loads(reused.stdout)['port'], current['port'])
        self.assertEqual(read_runtime(self.runtime, self.workspace)[0], current)
        self.assertTrue(verify_window_admission(current))

    @unittest.skipUnless(os.name == 'nt', 'Windows process creation FILETIME')
    def test_unverifiable_process_creation_time_does_not_replace_the_backend(self):
        _, info = self.existing_backend()
        info.update(runtime_process_fields())
        self.runtime.write_text(json.dumps(info), encoding='utf-8')
        with (patch('launch_support.windows_process_state', return_value=(False, None)),
              patch('launch_support.service_request', side_effect=ConnectionRefusedError),
              patch('launch_support.subprocess.Popen') as spawn):
            with self.assertRaisesRegex(InputError, '无法核对已登记的图序后台'):
                ensure_service(self.workspace, self.runtime_directory, VERSION)
            spawn.assert_not_called()
        self.assertEqual(json.loads(self.runtime.read_text(encoding='utf-8')), info)

    def test_exited_registration_is_rechecked_before_recovery(self):
        _, info = self.existing_backend()
        updated = {**info, 'token': 'f' * 64}

        def exit_of_replaced_registration(pid):
            self.runtime.write_text(json.dumps(updated), encoding='utf-8')
            return True

        with (patch('launch_support.registered_process_exited', side_effect=exit_of_replaced_registration),
              patch('launch_support.service_request') as request):
            with self.assertRaisesRegex(InputError, '图序后台登记已变化'):
                read_runtime(self.runtime, self.workspace)
            request.assert_not_called()
        self.assertEqual(json.loads(self.runtime.read_text(encoding='utf-8')), updated)

    def test_host_build_failure_leaves_any_existing_backend_running(self):
        server, info = self.existing_backend()
        server.source_fingerprint = '0' * 64
        build = Mock(side_effect=RuntimeError('synthetic WebView2 build failure'))
        with (patch('launch_v34.runpy.run_path', return_value={'build': build}),
              patch('launch_v34.ensure_service') as ensure,
              patch('launch_v34.subprocess.Popen') as spawn):
            with self.assertRaisesRegex(RuntimeError, 'WebView2 build failure'):
                launch(self.workspace, self.runtime_directory, replace_outdated=info)
            build.assert_called_once()
            ensure.assert_not_called()
            spawn.assert_not_called()
        self.assertEqual(read_runtime(self.runtime, self.workspace)[0], info)

    def test_legacy_reopen_only_opens_the_verified_window(self):
        server, info = self.existing_backend()
        server.source_fingerprint = None
        server.shutdown_protocol = None
        host = self.base / 'ImageOrderer.exe'
        with (patch('launch_v34.runpy.run_path', return_value={'build': lambda: host}),
              patch('launch_v34.ensure_service') as ensure,
              patch('launch_v34.subprocess.Popen') as spawn):
            self.assertEqual(launch(self.workspace, self.runtime_directory, reopen_outdated=info), info)
            ensure.assert_not_called()
            self.assertEqual(spawn.call_args.args[0][0], str(host))
            self.assertTrue(spawn.call_args.args[0][1].startswith(f'http://127.0.0.1:{info["port"]}/'))
        self.assertTrue(self.runtime.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows window registration handles')
    def test_launch_reserves_a_window_before_spawn_and_releases_it_if_spawn_fails(self):
        server, info = self.existing_backend()
        host = self.base / 'ImageOrderer.exe'

        def fail_spawn(command, **kwargs):
            filename = server.desktop_windows / (command[4] + '.lock')
            self.assertTrue(filename.is_file())
            self.assertEqual(kwargs['startupinfo'].lpAttributeList['handle_list'], [int(command[5])])
            status, refusal = service_request(info, 'POST', '/api/exit')
            self.assertEqual(status, 400, refusal)
            self.assertIn('其他图序窗口', refusal['error'])
            raise OSError('synthetic host spawn failure')

        with (patch('launch_v34.runpy.run_path', return_value={'build': lambda: host}),
              patch('launch_v34.subprocess.Popen', side_effect=fail_spawn) as spawn):
            with self.assertRaisesRegex(OSError, 'synthetic host spawn failure'):
                launch(self.workspace, self.runtime_directory)
            spawn.assert_called_once()
        self.assertFalse(any(server.desktop_windows.glob('*.lock')))
        self.assertEqual(service_request(info, 'POST', '/api/exit'), (200, {'status':'stopping'}))

    @unittest.skipUnless(os.name == 'nt', 'Windows window registration handles')
    def test_launch_waits_for_the_exit_decision_after_a_window_scan(self):
        server, info = self.existing_backend()
        host = self.base / 'ImageOrderer.exe'
        checked, admitting, release_exit, finish_shutdown = (threading.Event() for _ in range(4))
        scan = server.other_desktop_window_open
        shutdown = server.shutdown

        def hold_after_check(window_id):
            result = scan(window_id)
            checked.set()
            if not release_exit.wait(5):
                raise TimeoutError('synthetic shutdown barrier')
            return result

        def wait_for_admission(*args, **kwargs):
            admitting.set()
            return verify_window_admission(*args, **kwargs)

        def hold_shutdown():
            finish_shutdown.wait(5)
            shutdown()

        with (ThreadPoolExecutor(max_workers=2) as threads,
              patch.object(server, 'other_desktop_window_open', side_effect=hold_after_check),
              patch.object(server, 'shutdown', side_effect=hold_shutdown),
              patch('launch_v34.verify_window_admission', side_effect=wait_for_admission),
              patch('launch_v34.wait_for_backend_exit', return_value=False),
              patch('launch_v34.runpy.run_path', return_value={'build': lambda: host}),
              patch('launch_v34.subprocess.Popen') as spawn):
            try:
                exit_request = threads.submit(service_request, info, 'POST', '/api/exit')
                self.assertTrue(checked.wait(2))
                new_window = threads.submit(launch, self.workspace, self.runtime_directory)
                self.assertTrue(admitting.wait(2))
                self.assertEqual(len(list(server.desktop_windows.glob('*.lock'))), 1)
                self.assertFalse(new_window.done())
                release_exit.set()
                self.assertEqual(exit_request.result(timeout=2), (200, {'status':'stopping'}))
                with self.assertRaisesRegex(InputError, '后台正在退出'):
                    new_window.result(timeout=2)
                spawn.assert_not_called()
                self.assertFalse(any(server.desktop_windows.glob('*.lock')))
            finally:
                release_exit.set()
                finish_shutdown.set()

    def test_launch_uses_a_new_backend_only_after_the_confirmed_exit_clears_registration(self):
        old = {'pid':os.getpid(), 'token':'a' * 64, 'port':10000}
        new = {'pid':os.getpid(), 'token':'b' * 64, 'port':10001}
        self.runtime.write_text(json.dumps(old), encoding='utf-8')
        host = self.base / 'ImageOrderer.exe'
        calls = []

        def open_after_exit(host_path, workspace, runtime, info, *, reopen_old):
            calls.append(info)
            if info == old:
                self.runtime.unlink()
                raise WindowAdmissionError('synthetic acknowledged shutdown', stopping=True)

        with (patch('launch_v34.runpy.run_path', return_value={'build': lambda: host}),
              patch('launch_v34.ensure_service', side_effect=[old, new]) as ensure,
              patch('launch_v34.open_native_window', side_effect=open_after_exit)):
            self.assertEqual(launch(self.workspace, self.runtime_directory), new)
            self.assertEqual(ensure.call_count, 2)
            self.assertEqual(calls, [old, new])

    @unittest.skipUnless(os.name == 'nt', 'Windows executable sharing modes')
    def test_open_legacy_host_cannot_block_outdated_prompt_or_a_side_by_side_rebuild(self):
        server, info = self.existing_backend()
        server.source_fingerprint = '0' * 64
        server.shutdown_protocol = 'guarded-tasks-v1'
        builder_path = SCRIPTS.parents[1] / 'host/build.py'
        builder = runpy.run_path(str(builder_path))
        build, parts = builder['build'], builder['PARTS']
        source = self.base / 'ImageOrderer.cs'
        source.write_bytes(b'version one')
        manifest = self.base / 'sdk.json'
        sdk = self.runtime_directory / 'sdk'
        sdk.mkdir()
        package = sdk / 'microsoft.web.webview2.synthetic.nupkg'
        artifacts = {}
        with ZipFile(package, 'w') as archive:
            for name, member in parts.items():
                data = name.encode('ascii')
                archive.writestr(member, data)
                artifacts[name] = builder['hashlib'].sha256(data).hexdigest()
        manifest.write_text(json.dumps({'version': 'synthetic', 'sha256': builder['digest'](package),
                                        'runtime_artifacts': artifacts}), encoding='utf-8')
        build.__globals__.update(HERE=self.base, RUNTIME=self.runtime_directory, SDK_MANIFEST=manifest)

        legacy = self.runtime_directory / 'host' / 'ImageOrderer.exe'
        legacy.parent.mkdir()
        legacy.write_bytes(b'installed legacy binary')
        replacement = self.base / 'replacement'
        replacement.write_bytes(b'cannot move on Windows')

        def synthetic_compile(command, *, cwd, **kwargs):
            (cwd / 'ImageOrderer.exe').write_bytes(Path(command[-1]).read_bytes())
            return subprocess.CompletedProcess(command, 0)

        with (legacy.open('rb') as old_binary,
              patch('launch_v34.runpy.run_path', return_value={'build': build}),
              patch('launch_v34.subprocess.Popen') as spawn,
              patch('subprocess.run', side_effect=synthetic_compile) as compile_host):
            with self.assertRaises(PermissionError):
                os.replace(replacement, legacy)
            with self.assertRaises(OutdatedService) as outdated:
                launch(self.workspace, self.runtime_directory)
            self.assertFalse(outdated.exception.can_exit)
            spawn.assert_not_called()
            self.assertEqual(launch(self.workspace, self.runtime_directory, reopen_outdated=info), info)
            first = Path(spawn.call_args.args[0][0])
            self.assertEqual(first.read_bytes(), b'version one')
            self.assertEqual(old_binary.read(), b'installed legacy binary')
            compile_host.assert_called_once()

            with first.open('rb') as running_binary:
                source.write_bytes(b'version two')
                second = build()
                self.assertNotEqual(second.parent, first.parent)
                self.assertEqual(second.read_bytes(), b'version two')
                self.assertEqual(running_binary.read(), b'version one')
                self.assertEqual(build(), second)
            self.assertEqual(compile_host.call_count, 2)
        self.assertEqual(read_runtime(self.runtime, self.workspace)[0], info)


if __name__ == '__main__':
    unittest.main()
