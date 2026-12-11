"""无感划词抓取：安全模拟 Ctrl+C 获取当前选中文本，并在读取后恢复原剪贴板。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import time

from PySide6.QtGui import QGuiApplication

logger = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_C = 0x43


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.wintypes.WORD),
        ("wScan", ctypes.wintypes.WORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.wintypes.LONG),
        ("dy", ctypes.wintypes.LONG),
        ("mouseData", ctypes.wintypes.DWORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.wintypes.DWORD),
        ("wParamL", ctypes.wintypes.WORD),
        ("wParamH", ctypes.wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("ki", _KEYBDINPUT),
        ("mi", _MOUSEINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


_user32.SendInput.argtypes = [ctypes.wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = ctypes.wintypes.UINT
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.GetClipboardSequenceNumber.argtypes = []
_user32.GetClipboardSequenceNumber.restype = ctypes.wintypes.DWORD


def _is_key_down(vk: int) -> bool:
    return bool(_user32.GetAsyncKeyState(vk) & 0x8000)


def _send_keys(events: list[tuple[int, int]]) -> None:
    arr = (_INPUT * len(events))()
    for idx, (vk, flags) in enumerate(events):
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki.wVk = vk
        arr[idx].union.ki.wScan = 0
        arr[idx].union.ki.dwFlags = flags
        arr[idx].union.ki.time = 0
        arr[idx].union.ki.dwExtraInfo = 0
    _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))


def _release_modifiers() -> None:
    # 等待用户略微松开修饰键（最多 100ms），避免 Alt 干扰 Ctrl+C
    deadline = time.monotonic() + 0.10
    while time.monotonic() < deadline:
        if not any(_is_key_down(k) for k in (VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN)):
            break
        time.sleep(0.01)

    ups: list[tuple[int, int]] = []
    for vk in (
        VK_LMENU,
        VK_RMENU,
        VK_MENU,
        VK_LSHIFT,
        VK_RSHIFT,
        VK_SHIFT,
        VK_LWIN,
        VK_RWIN,
        VK_LCONTROL,
        VK_RCONTROL,
        VK_CONTROL,
    ):
        if _is_key_down(vk):
            ups.append((vk, KEYEVENTF_KEYUP))
    if ups:
        _send_keys(ups)
        time.sleep(0.015)


def capture_selected_text() -> str:
    """获取当前前台窗口中鼠标选中的文本，并尽量还原原剪贴板内容。"""
    clipboard = QGuiApplication.clipboard()
    prev_mime = clipboard.mimeData()
    prev_text: str | None = None
    prev_image = None
    if prev_mime is not None:
        if prev_mime.hasImage():
            prev_image = clipboard.image()
        elif prev_mime.hasText():
            prev_text = prev_mime.text()

    seq_before = _user32.GetClipboardSequenceNumber()

    _release_modifiers()
    _send_keys(
        [
            (VK_CONTROL, 0),
            (VK_C, 0),
            (VK_C, KEYEVENTF_KEYUP),
            (VK_CONTROL, KEYEVENTF_KEYUP),
        ]
    )

    changed = False
    deadline = time.monotonic() + 0.30
    while time.monotonic() < deadline:
        QGuiApplication.processEvents()
        if _user32.GetClipboardSequenceNumber() != seq_before:
            changed = True
            break
        time.sleep(0.015)

    if not changed:
        return ""

    # 稍等极短时间让目标程序写完剪贴板
    time.sleep(0.02)
    QGuiApplication.processEvents()
    captured = clipboard.text() or ""

    # 还原用户原有的剪贴板内容（避免污染）
    try:
        if prev_image is not None and not prev_image.isNull():
            clipboard.setImage(prev_image)
        elif prev_text is not None:
            clipboard.setText(prev_text)
    except Exception as exc:
        logger.debug("恢复原剪贴板失败: %s", exc)

    return captured.strip()
