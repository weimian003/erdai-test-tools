"""SSH passwords stored in the current user's Windows Credential Manager."""
import ctypes
import hashlib
import json
import sys
from ctypes import wintypes


class Credential(ctypes.Structure):
    _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]


def target(settings):
    host = settings["host"].strip().lower()
    username = settings["username"].strip()
    if not host or not username or "\x00" in host + username:
        raise ValueError("保存密码需要有效的主机和用户名")
    identity = json.dumps([host, int(settings["port"]), username], ensure_ascii=True, separators=(",", ":"))
    return "NavTestDesk:ssh:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


class CredentialStore:
    def __init__(self):
        self._api = None
        if sys.platform == "win32":
            self._api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
            self._api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(Credential))]
            self._api.CredReadW.restype = wintypes.BOOL
            self._api.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
            self._api.CredWriteW.restype = wintypes.BOOL
            self._api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
            self._api.CredDeleteW.restype = wintypes.BOOL
            self._api.CredFree.argtypes = [ctypes.c_void_p]
            self._api.CredFree.restype = None

    def get(self, settings):
        if not self._api:
            return None
        pointer = ctypes.POINTER(Credential)()
        if not self._api.CredReadW(target(settings), 1, 0, ctypes.byref(pointer)):
            if ctypes.get_last_error() == 1168:
                return None
            raise OSError("无法读取 Windows 已保存凭据")
        try:
            value = pointer.contents
            return ctypes.string_at(value.CredentialBlob, value.CredentialBlobSize).decode("utf-16-le")
        finally:
            self._api.CredFree(pointer)

    def set(self, settings, password):
        if not self._api:
            raise OSError("保存密码仅支持 Windows 凭据管理器")
        blob = password.encode("utf-16-le")
        if not blob or len(blob) > 2560:
            raise ValueError("密码为空或超出 Windows 凭据长度限制")
        buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        value = Credential(Type=1, TargetName=target(settings), UserName=settings["username"].strip(),
                           CredentialBlobSize=len(blob), CredentialBlob=buffer, Persist=2)
        if not self._api.CredWriteW(ctypes.byref(value), 0):
            raise OSError("无法保存密码到 Windows 凭据管理器")

    def delete(self, settings):
        if not self._api or not settings["host"].strip() or not settings["username"].strip():
            return
        if not self._api.CredDeleteW(target(settings), 1, 0) and ctypes.get_last_error() != 1168:
            raise OSError("无法删除 Windows 已保存凭据")
