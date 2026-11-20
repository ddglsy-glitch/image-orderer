"""Launch only the synthetic native probe on a dedicated, never-activated desktop."""
import ctypes as ct
from ctypes import wintypes as wt
import subprocess
import uuid


class StartupInfo(ct.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
        ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", ct.c_void_p),
        ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
    ]


class ProcessInfo(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


def run_isolated(args, cwd):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    user = ct.WinDLL("user32", use_last_error=True)
    user.CreateDesktopW.argtypes = [wt.LPCWSTR, ct.c_void_p, ct.c_void_p, wt.DWORD, wt.DWORD, ct.c_void_p]
    user.CreateDesktopW.restype = wt.HANDLE
    user.CloseDesktop.argtypes = [wt.HANDLE]
    kernel.CreateProcessW.argtypes = [wt.LPCWSTR, wt.LPWSTR, ct.c_void_p, ct.c_void_p, wt.BOOL, wt.DWORD,
                                      ct.c_void_p, wt.LPCWSTR, ct.POINTER(StartupInfo), ct.POINTER(ProcessInfo)]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    kernel.GetExitCodeProcess.argtypes = [wt.HANDLE, ct.POINTER(wt.DWORD)]
    name = "ImageOrderer-DropProbe-" + uuid.uuid4().hex
    desktop = user.CreateDesktopW(name, None, None, 0, 0x10000000, None)
    if not desktop:
        raise ct.WinError(ct.get_last_error())
    try:
        startup = StartupInfo(cb=ct.sizeof(StartupInfo), lpDesktop=name)
        info = ProcessInfo()
        cmd = ct.create_unicode_buffer(subprocess.list2cmdline(args))
        if not kernel.CreateProcessW(args[0], cmd, None, None, False, 0x08000000, None,
                                     str(cwd), ct.byref(startup), ct.byref(info)):
            raise ct.WinError(ct.get_last_error())
        try:
            if kernel.WaitForSingleObject(info.process, 65000) != 0:
                kernel.TerminateProcess(info.process, 3)
                raise TimeoutError("The isolated Windows drop probe timed out")
            code = wt.DWORD()
            if not kernel.GetExitCodeProcess(info.process, ct.byref(code)):
                raise ct.WinError(ct.get_last_error())
            return code.value
        finally:
            kernel.CloseHandle(info.thread)
            kernel.CloseHandle(info.process)
    finally:
        user.CloseDesktop(desktop)
