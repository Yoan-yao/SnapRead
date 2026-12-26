"""无感划词抓取：安全模拟 Ctrl+C / Ctrl+Insert 获取当前选中文本，并在读取后恢复原剪贴板。

关键兼容性处理（针对 Chrome / Edge / Firefox 等浏览器）：
- 使用 Alt 组合键触发全局热键时，RegisterHotKey 会吞掉主键但不会吞掉 Alt 按下/松开，
  若直接释放 Alt，浏览器会误判为“单按 Alt”从而把焦点切到右上角「⋮」菜单导致 Ctrl+C 失效；
- 本模块在释放 Alt/Win 前先注入无害掩码键 (0xE8) 取消菜单激活，再携带硬件扫描码分步发送
  Ctrl+C，失败时自动用 Ctrl+Insert 二次重试。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import time

from PySide6.QtGui import QGuiApplication

logger = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
MAPVK_VK_TO_VSC = 0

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
VK_INSERT = 0x2D
VK_MENU_MASK = 0xE8  # Windows 未分配虚拟键，用于取消 Alt/Win 单独抬起触发浏览器菜单栏焦点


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
_user32.MapVirtualKeyW.argtypes = [ctypes.wintypes.UINT, ctypes.wintypes.UINT]
_user32.MapVirtualKeyW.restype = ctypes.wintypes.UINT


def _is_key_down(vk: int) -> bool:
    return bool(_user32.GetAsyncKeyState(vk) & 0x8000)


def _send_keys(events: list[tuple[int, int]]) -> None:
    arr = (_INPUT * len(events))()
    for idx, (vk, flags) in enumerate(events):
        scan = int(_user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) if vk != VK_MENU_MASK else 0
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki.wVk = vk
        arr[idx].union.ki.wScan = scan
        arr[idx].union.ki.dwFlags = flags
        arr[idx].union.ki.time = 0
        arr[idx].union.ki.dwExtraInfo = 0
    _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))


def _release_modifiers_safely() -> None:
    """安全抬起修饰键，并在抬起 Alt/Win 前注入掩码键，防止浏览器把焦点切到菜单栏。"""
    alt_or_win_down = any(
        _is_key_down(k) for k in (VK_LMENU, VK_RMENU, VK_MENU, VK_LWIN, VK_RWIN)
    )
    if alt_or_win_down:
        _send_keys([(VK_MENU_MASK, 0), (VK_MENU_MASK, KEYEVENTF_KEYUP)])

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
        time.sleep(0.02)


def _send_copy_chord(key_vk: int, extended: bool = False) -> None:
    """分步发送 Ctrl+C 或 Ctrl+Insert（带硬件扫描码与短间隔，浏览器更稳定）。"""
    ext_flag = KEYEVENTF_EXTENDEDKEY if extended else 0
    _send_keys([(VK_LCONTROL, 0)])
    time.sleep(0.015)
    _send_keys([(key_vk, ext_flag)])
    time.sleep(0.015)
    _send_keys([(key_vk, ext_flag | KEYEVENTF_KEYUP)])
    time.sleep(0.01)
    _send_keys([(VK_LCONTROL, KEYEVENTF_KEYUP)])


def _wait_clipboard_change(seq_before: int, timeout_sec: float) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QGuiApplication.processEvents()
        if _user32.GetClipboardSequenceNumber() != seq_before:
            return True
        time.sleep(0.015)
    return False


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

    # 第 1 次尝试：防菜单激活 + 立即发送 Ctrl+C
    _release_modifiers_safely()
    _send_copy_chord(VK_C, extended=False)
    changed = _wait_clipboard_change(seq_before, timeout_sec=0.22)

    # 第 2 次兜底：若浏览器仍在处理按键释放或网页拦截了 Ctrl+C，改用 Ctrl+Insert 重试
    if not changed:
        _release_modifiers_safely()
        _send_copy_chord(VK_INSERT, extended=True)
        changed = _wait_clipboard_change(seq_before, timeout_sec=0.24)

    if not changed:
        return ""

    # 稍等极短时间让浏览器渲染进程写完剪贴板
    time.sleep(0.025)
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
