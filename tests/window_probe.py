"""Probe only windows owned by a specified QA process and its descendants."""
import argparse
import ctypes
import json
from ctypes import wintypes


class ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260)]


def descendants(pid):
    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(entry)
    parents = {}
    try:
        found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    owned = {pid}
    while True:
        children = {child for child, parent in parents.items() if parent in owned}
        if children <= owned:
            return owned
        owned |= children


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pid", type=int)
    parser.add_argument("--action", choices=("snapshot", "minimize", "restore", "close-widget", "close-main"), default="snapshot")
    args = parser.parse_args()
    owned = descendants(args.pid)
    user = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user.IsWindowVisible.argtypes = user.IsIconic.argtypes = [wintypes.HWND]
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    windows = []

    @callback_type
    def visit(handle, _):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if pid.value not in owned:
            return True
        title = ctypes.create_unicode_buffer(256)
        user.GetWindowTextW(handle, title, len(title))
        if title.value not in ("ROS测试工具", "ROS测试工具 · 快捷挂件"):
            return True
        rectangle = wintypes.RECT()
        user.GetWindowRect(handle, ctypes.byref(rectangle))
        style = user.GetWindowLongPtrW(handle, -20)
        windows.append({"handle": handle, "pid": pid.value, "title": title.value, "visible": bool(user.IsWindowVisible(handle)),
                        "minimized": bool(user.IsIconic(handle)), "topmost": bool(style & 8), "toolwindow": bool(style & 0x80),
                        "rect": [rectangle.left, rectangle.top, rectangle.right, rectangle.bottom]})
        return True

    user.EnumWindows(visit, 0)
    if args.action != "snapshot":
        title = "ROS测试工具 · 快捷挂件" if args.action == "close-widget" else "ROS测试工具"
        target = next((window for window in windows if window["title"] == title), None)
        if target is None:
            raise RuntimeError("The requested QA-owned window does not exist")
        if args.action in ("minimize", "restore"):
            user.ShowWindow(target["handle"], 6 if args.action == "minimize" else 9)
        else:
            user.PostMessageW(target["handle"], 0x10, 0, 0)
    print(json.dumps(windows, ensure_ascii=True))


if __name__ == "__main__":
    main()
