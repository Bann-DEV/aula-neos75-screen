"""Optional application signal. No window titles, screenshots, history or network access."""
import os
import subprocess
import sys


def mac_app():
    script = "ObjC.import('AppKit'); ObjC.unwrap($.NSWorkspace.sharedWorkspace.frontmostApplication.bundleIdentifier)"
    return subprocess.check_output(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
        text=True, timeout=1.5, stderr=subprocess.DEVNULL,
    ).strip()


def windows_app():
    import ctypes as ct
    from ctypes import wintypes as wt

    user, kernel = ct.windll.user32, ct.windll.kernel32
    user.GetForegroundWindow.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD)]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    pid = wt.DWORD()
    window = user.GetForegroundWindow()
    if not window or not user.GetWindowThreadProcessId(window, ct.byref(pid)):
        return ""
    process = kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return ""
    try:
        size = wt.DWORD(32768)
        path = ct.create_unicode_buffer(size.value)
        if kernel.QueryFullProcessImageNameW(process, 0, path, ct.byref(size)):
            return os.path.basename(path.value)
        return ""
    finally:
        kernel.CloseHandle(process)


def apply(ctx):
    read = {"darwin": mac_app, "win32": windows_app}.get(sys.platform)
    if read is None:
        raise RuntimeError("Unsupported platform")

    def sample():
        try:
            app = read()
        except (OSError, subprocess.SubprocessError):
            app = ""
        ctx.publish({"app": app})

    ctx.every(1, sample)
