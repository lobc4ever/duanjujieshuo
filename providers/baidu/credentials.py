"""Windows Credential Manager. No plaintext fallback or automatic browser-cookie reading."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import sys

from .models import ProviderError


class WindowsCredentialStore:
    def __init__(self):
        if sys.platform != "win32":
            raise ProviderError("CREDENTIAL_STORE_UNAVAILABLE", "此入口需要 Windows 凭据管理器。")
        class CREDENTIAL(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]
        self.record = CREDENTIAL
        self.api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self.api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
        self.api.CredReadW.restype = wintypes.BOOL
        self.api.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
        self.api.CredWriteW.restype = wintypes.BOOL
        self.api.CredFree.argtypes = [ctypes.c_void_p]
        self.api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self.api.CredDeleteW.restype = wintypes.BOOL

    @staticmethod
    def target(account):
        return "duanju/baidu/v1/" + account

    def get(self, account: str) -> dict:
        ptr = ctypes.POINTER(self.record)()
        if not self.api.CredReadW(self.target(account), 1, 0, ctypes.byref(ptr)):
            if ctypes.get_last_error() == 1168:
                raise ProviderError("AUTH_REQUIRED", "请先在本机通过 auth 保存该账号的授权。")
            raise ProviderError("CREDENTIAL_STORE_UNAVAILABLE", "无法读取 Windows 凭据库。")
        try:
            return json.loads(ctypes.string_at(ptr.contents.CredentialBlob, ptr.contents.CredentialBlobSize))
        finally:
            self.api.CredFree(ptr)

    def put(self, account: str, value: dict):
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        if len(data) > 2560:
            raise ProviderError("CREDENTIAL_TOO_LARGE", "凭据超过 Windows 单条凭据大小限制。")
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        rec = self.record(Type=1, TargetName=self.target(account), CredentialBlobSize=len(data),
                          CredentialBlob=buf, Persist=2, UserName=account)
        if not self.api.CredWriteW(ctypes.byref(rec), 0):
            raise ProviderError("CREDENTIAL_STORE_UNAVAILABLE", "无法写入 Windows 凭据库。")

    def delete(self, account: str):
        if not self.api.CredDeleteW(self.target(account), 1, 0) and ctypes.get_last_error() != 1168:
            raise ProviderError("CREDENTIAL_STORE_UNAVAILABLE", "无法删除本机凭据。")
