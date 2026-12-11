"""使用 Windows 原生 DPAPI (CryptProtectData) 加密本地敏感配置（如 API Key）。

密文仍保存在项目内 config.json 中，不离开 SnapRead 文件夹；
仅当前 Windows 登录用户在本机可解密，防止明文暴露或误分享泄露。
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import logging

logger = logging.getLogger(__name__)

_DPAPI_PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB),
    ctypes.wintypes.LPCWSTR,
    ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.wintypes.DWORD,
    ctypes.POINTER(_DATA_BLOB),
]
_crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL

_crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB),
    ctypes.POINTER(ctypes.wintypes.LPWSTR),
    ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.wintypes.DWORD,
    ctypes.POINTER(_DATA_BLOB),
]
_crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL

_kernel32.LocalFree.argtypes = [ctypes.wintypes.HLOCAL]
_kernel32.LocalFree.restype = ctypes.wintypes.HLOCAL


def encrypt_secret(plain: str) -> str:
    text = (plain or "").strip()
    if not text:
        return ""
    if text.startswith(_DPAPI_PREFIX):
        return text

    raw = text.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), buf)
    out_blob = _DATA_BLOB()

    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "SnapReadAPIKey",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise RuntimeError(f"DPAPI 加密失败（错误码 {err}）")

    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return _DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")
    finally:
        _kernel32.LocalFree(out_blob.pbData)


def decrypt_secret(stored: str) -> str:
    text = (stored or "").strip()
    if not text:
        return ""
    if not text.startswith(_DPAPI_PREFIX):
        # 兼容旧版明文，下次保存会自动升级为密文
        return text

    try:
        raw = base64.b64decode(text[len(_DPAPI_PREFIX) :])
    except Exception as exc:
        logger.warning("API Key Base64 解码失败: %s", exc)
        return ""

    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), buf)
    out_blob = _DATA_BLOB()

    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        logger.warning("DPAPI 解密失败（可能是换了电脑或 Windows 账号，错误码 %s）", err)
        return ""

    try:
        plain = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return plain.decode("utf-8")
    finally:
        _kernel32.LocalFree(out_blob.pbData)
