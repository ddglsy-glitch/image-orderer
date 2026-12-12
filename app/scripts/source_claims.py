"""Machine-wide, write-ahead reservations for original photo changes on Windows."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from image_zip import InputError, load_json, require
from path_identity import local_input_path, location_key, named_path


MUTEX_NAME = r'Global\ImageOrderer-source-claims-v1'
MUTEX_ACCESS = 0x00100001  # SYNCHRONIZE | MUTEX_MODIFY_STATE.
# Use medium integrity even when the first cooperating process is elevated.
MUTEX_SECURITY = 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;0x100001;;;AU)S:(ML;;NW;;;ME)'
# Authenticated users can list the directory and add their own files. Other
# users can read a claim, but only its creator, SYSTEM or administrators can
# change or remove it. Owner Rights suppresses an implicit permission to
# change the coordination directory's own ACL.
DIRECTORY_SECURITY = ('D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;;RC;;;OW)(A;;0x1200ab;;;AU)'
                      '(A;OIIO;FA;;;CO)(A;OIIO;FR;;;AU)S:(ML;OICI;NW;;;ME)')
CLAIM_NAME = re.compile(r'[0-9a-f]{64}\.claim')
HASH = re.compile(r'[0-9a-f]{64}')
REGISTRY_ERROR = ('无法核对跨 Windows 账户的原图写入登记。请确保 Windows ProgramData 的图序登记目录'
                  '是普通本地目录，并允许登录账户读取登记和创建自己的记录；恢复权限后重试。')
OVERLAP_ERROR = ('原图目录有其他图序操作正在写入或等待恢复。请等待该操作完成，'
                 '或在启动该批次的 Windows 账户和工作区完成恢复后重试。')


def enabled():
    return os.name == 'nt' and not os.getenv('IMAGE_ORDERER_TEST_STATE_ROOT')


def _api(dll, name, result, *arguments):
    method = getattr(ctypes.WinDLL(dll, use_last_error=True), name)
    method.argtypes = arguments
    method.restype = result
    return method


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('descriptor', ctypes.c_void_p), ('inherit_handle', wintypes.BOOL)]


@contextmanager
def _security_attributes(sddl):
    descriptor = ctypes.c_void_p()
    convert = _api('advapi32', 'ConvertStringSecurityDescriptorToSecurityDescriptorW', wintypes.BOOL,
                   wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
    finally:
        _api('kernel32', 'LocalFree', ctypes.c_void_p, ctypes.c_void_p)(descriptor)


@contextmanager
def registry_mutex():
    create = _api('kernel32', 'CreateMutexExW', wintypes.HANDLE, ctypes.POINTER(_SecurityAttributes),
                  wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
    with _security_attributes(MUTEX_SECURITY) as attributes:
        handle = create(ctypes.byref(attributes), MUTEX_NAME, 0, MUTEX_ACCESS)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
    try:
        wait = _api('kernel32', 'WaitForSingleObject', wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
        require(wait(handle, 10000) in (0, 0x80), '原图跨账户登记暂不可用，请稍后重试。')
        try:
            yield
        finally:
            release = _api('kernel32', 'ReleaseMutex', wintypes.BOOL, wintypes.HANDLE)
            if not release(handle):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _api('kernel32', 'CloseHandle', wintypes.BOOL, wintypes.HANDLE)(handle)


@cache
def program_data():
    # FOLDERID_ProgramData is machine-wide and independent of process environment variables.
    identifier = (ctypes.c_byte * 16).from_buffer_copy(UUID('62AB5D82-FDC1-4DC3-A9DD-070D1D495D97').bytes_le)
    lookup = _api('shell32', 'SHGetKnownFolderPath', ctypes.HRESULT, ctypes.c_void_p, wintypes.DWORD,
                  wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p))
    result = ctypes.c_wchar_p()
    try:
        require(lookup(ctypes.byref(identifier), 0, None, ctypes.byref(result)) == 0 and result.value, REGISTRY_ERROR)
        return Path(result.value)
    finally:
        if result:
            _api('ole32', 'CoTaskMemFree', None, ctypes.c_void_p)(result)


def _native_path(path):
    return str(path) if str(path).startswith('\\\\?\\') else '\\\\?\\' + str(path)


def _dacl_string(descriptor):
    convert = _api('advapi32', 'ConvertSecurityDescriptorToStringSecurityDescriptorW', wintypes.BOOL,
                   ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_wchar_p), ctypes.c_void_p)
    value = ctypes.c_wchar_p()
    if not convert(descriptor, 1, 4, ctypes.byref(value), None):  # DACL_SECURITY_INFORMATION.
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return value.value
    finally:
        _api('kernel32', 'LocalFree', ctypes.c_void_p, ctypes.c_void_p)(value)


def _check_directory_acl(path, expected):
    read = _api('advapi32', 'GetFileSecurityW', wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    size = wintypes.DWORD()
    read(_native_path(path), 4, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not read(_native_path(path), 4, descriptor, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    require(_dacl_string(descriptor) == _dacl_string(expected), REGISTRY_ERROR)


def registry_directory(*, create=True):
    base = local_input_path(program_data(), strict=True)
    path = base / 'ImageOrderer-SourceClaims-v1'
    with _security_attributes(DIRECTORY_SECURITY) as attributes:
        if create:
            make = _api('kernel32', 'CreateDirectoryW', wintypes.BOOL,
                        wintypes.LPCWSTR, ctypes.POINTER(_SecurityAttributes))
            if not make(_native_path(path), ctypes.byref(attributes)) and ctypes.get_last_error() != 183:
                raise ctypes.WinError(ctypes.get_last_error())
        try:
            information = path.lstat()
        except FileNotFoundError:
            if not create:
                return None
            raise
        require(stat.S_ISDIR(information.st_mode) and
                not information.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, REGISTRY_ERROR)
        _check_directory_acl(path, attributes.descriptor)
    return path


def _validate_volume(root):
    # Require path-independent file IDs for identity across account/path aliases.
    get_mount = _api('kernel32', 'GetVolumePathNameW', wintypes.BOOL, wintypes.LPCWSTR,
                     wintypes.LPWSTR, wintypes.DWORD)
    mount = ctypes.create_unicode_buffer(32768)
    if not get_mount(_native_path(root), mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())
    volume_info = _api('kernel32', 'GetVolumeInformationW', wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR,
                       wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                       wintypes.LPWSTR, wintypes.DWORD)
    flags = wintypes.DWORD()
    if not volume_info(mount, None, 0, None, None, ctypes.byref(flags), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    require(flags.value & 0x01000000, '此原图所在卷不能提供可核对的文件身份。请使用支持文件 ID 的本地卷：' + str(root))


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True).encode('ascii')).hexdigest()


@cache
def account_key():
    current = _api('kernel32', 'GetCurrentProcess', wintypes.HANDLE)
    open_token = _api('advapi32', 'OpenProcessToken', wintypes.BOOL, wintypes.HANDLE,
                      wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    token = wintypes.HANDLE()
    if not open_token(current(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY.
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        query = _api('advapi32', 'GetTokenInformation', wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
                     ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
        size = wintypes.DWORD()
        query(token, 1, None, 0, ctypes.byref(size))  # TokenUser.
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.create_string_buffer(size.value)
        if not query(token, 1, user, size.value, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.c_void_p.from_buffer(user).value  # TOKEN_USER begins with SID_AND_ATTRIBUTES.Sid.
        length = _api('advapi32', 'GetLengthSid', wintypes.DWORD, ctypes.c_void_p)(sid)
        require(length, REGISTRY_ERROR)
        return hashlib.sha256(ctypes.string_at(sid, length)).hexdigest()
    finally:
        _api('kernel32', 'CloseHandle', wintypes.BOOL, wintypes.HANDLE)(token)


def _marker_name(journal, receipt):
    journal = Path(journal).resolve()
    return _hash([account_key(), location_key(journal.parent), journal.name, receipt]) + '.claim'


def _stage_key(path, receipt):
    path = Path(path)
    return _hash([location_key(path.parent), path.name, receipt])


def _reference(roots):
    exact, lineage = set(), set()
    for path in roots:
        path = local_input_path(path)
        parents = (path, *path.parents)
        identities = [location_key(parent) for parent in parents]
        nearest = next(index for index, parent in enumerate(parents) if parent.exists())
        require(identities[nearest][0] == 'file', '无法核对原图目录身份：' + str(path))
        try:
            _validate_volume(parents[nearest])
        except OSError as exc:
            raise InputError('无法核对原图所在卷的文件身份能力：' + str(path)) from exc
        for index, parent in enumerate(parents):
            keys = {_hash(identities[index]), _hash(['name', str(named_path(parent)).casefold()])}
            # An uncreated archive has no file ID yet. Also key names under
            # physical ancestors so its later creation or volume alias does
            # not invalidate the old claim.
            for ancestor, identity in zip(parents[index + 1:], identities[index + 1:]):
                if len(identity) == 3 and identity[0] == 'file':
                    parts = [part.casefold() for part in parent.relative_to(ancestor).parts]
                    keys.add(_hash(['entry', identity, parts]))
            if index == 0:
                exact.update(keys)
            lineage.update(keys)
    require(exact, '原图写入缺少可核对的目录')
    return {'roots': sorted(exact), 'lineage': sorted(lineage)}


def _read_claim(marker):
    information = marker.lstat()
    require(stat.S_ISREG(information.st_mode) and not information.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            REGISTRY_ERROR)
    data = load_json(marker)
    require(isinstance(data, dict) and data.keys() in ({'roots', 'lineage'}, {'roots', 'lineage', 'stage'})
            and all(isinstance(values, list) and values and
                    all(isinstance(key, str) and HASH.fullmatch(key) for key in values)
                    for values in (data['roots'], data['lineage']))
            and set(data['roots']).issubset(data['lineage'])
            and ('stage' not in data or isinstance(data['stage'], str) and HASH.fullmatch(data['stage'])),
            REGISTRY_ERROR)
    return data


@contextmanager
def reserve(journal, roots, *, receipt=None, stage=None):
    """Check overlap before yielding; publish the shared marker before any original can move."""
    if not enabled():
        yield
        return
    saving_private_record = False
    try:
        name = _marker_name(journal, receipt)
        reference = _reference(roots)
        if stage is not None:
            reference['stage'] = _stage_key(stage, receipt)
        with registry_mutex():
            directory = registry_directory()
            for marker in directory.iterdir():
                if not CLAIM_NAME.fullmatch(marker.name):
                    continue
                saved = _read_claim(marker)
                if marker.name == name:
                    require(set(saved['roots']).intersection(reference['roots']), REGISTRY_ERROR)
                    for key in ('roots', 'lineage'):
                        reference[key] = sorted(set(reference[key]).union(saved[key]))
                    if 'stage' in saved:
                        require(reference.setdefault('stage', saved['stage']) == saved['stage'], REGISTRY_ERROR)
                else:
                    require(not (set(saved['roots']).intersection(reference['lineage']) or
                                 set(saved['lineage']).intersection(reference['roots'])), OVERLAP_ERROR)
            saving_private_record = True
            yield
            saving_private_record = False
            marker = directory / name
            if marker.exists():
                if _read_claim(marker) != reference:
                    from rename_files import durable_json
                    durable_json(marker, reference)
            else:
                from rename_files import create_owned_json
                create_owned_json(marker, reference)
    except InputError:
        raise
    except (OSError, ValueError, TypeError, StopIteration) as exc:
        if saving_private_record:
            raise
        raise InputError(REGISTRY_ERROR) from exc


def release(journal, *, receipt=None, confirm=None):
    if not enabled():
        return True
    try:
        with registry_mutex():
            directory = registry_directory(create=False)
            if confirm is not None and not confirm():
                return False
            if directory is not None:
                (directory / _marker_name(journal, receipt)).unlink(missing_ok=True)
            return True
    except (OSError, ValueError, TypeError) as exc:
        raise InputError(REGISTRY_ERROR) from exc


def registered_stage(path, receipt):
    if not enabled():
        return False
    try:
        directory = registry_directory(create=False)
        if directory is not None:
            key = _stage_key(path, receipt)
            for marker in directory.iterdir():
                if not CLAIM_NAME.fullmatch(marker.name):
                    continue
                try:
                    if _read_claim(marker).get('stage') == key:
                        return True
                except (OSError, ValueError, TypeError):
                    continue  # The claim can settle while this independent read inspects it.
    except (OSError, ValueError, TypeError):
        # Ordinary reads have no dependency on shared writer admission.
        pass
    return False
