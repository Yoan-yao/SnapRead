"""Windows 原生全局快捷键管理（RegisterHotKey）与实时冲突检测。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QTimer, Signal, Qt
from PySide6.QtGui import QKeySequence

from .config import HOTKEY_LABELS

logger = logging.getLogger(__name__)

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
ERROR_HOTKEY_ALREADY_REGISTERED = 1409

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.RegisterHotKey.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.c_int,
    ctypes.wintypes.UINT,
    ctypes.wintypes.UINT,
]
_user32.RegisterHotKey.restype = ctypes.wintypes.BOOL

_user32.UnregisterHotKey.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = ctypes.wintypes.BOOL

_MOD_MAP = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "meta": MOD_WIN,
}

_MOD_DISPLAY = [
    (MOD_CONTROL, "Ctrl"),
    (MOD_ALT, "Alt"),
    (MOD_SHIFT, "Shift"),
    (MOD_WIN, "Win"),
]

_SPECIAL_VK: dict[str, tuple[int, str]] = {
    "space": (0x20, "Space"),
    "tab": (0x09, "Tab"),
    "enter": (0x0D, "Enter"),
    "return": (0x0D, "Enter"),
    "backspace": (0x08, "Backspace"),
    "insert": (0x2D, "Insert"),
    "ins": (0x2D, "Insert"),
    "delete": (0x2E, "Delete"),
    "del": (0x2E, "Delete"),
    "home": (0x24, "Home"),
    "end": (0x23, "End"),
    "pageup": (0x21, "PageUp"),
    "pgup": (0x21, "PageUp"),
    "pagedown": (0x22, "PageDown"),
    "pgdown": (0x22, "PageDown"),
    "up": (0x26, "Up"),
    "down": (0x28, "Down"),
    "left": (0x25, "Left"),
    "right": (0x27, "Right"),
    "printscreen": (0x2C, "PrintScreen"),
    "prtsc": (0x2C, "PrintScreen"),
    "`": (0xC0, "`"),
    "-": (0xBD, "-"),
    "=": (0xBB, "="),
    "[": (0xDB, "["),
    "]": (0xDD, "]"),
    "\\": (0xDC, "\\"),
    ";": (0xBA, ";"),
    "'": (0xDE, "'"),
    ",": (0xBC, ","),
    ".": (0xBE, "."),
    "/": (0xBF, "/"),
}

for _i in range(1, 13):
    _SPECIAL_VK[f"f{_i}"] = (0x6F + _i, f"F{_i}")
for _i in range(10):
    _SPECIAL_VK[f"num{_i}"] = (0x60 + _i, f"Num{_i}")

_QT_KEY_TO_NAME: dict[int, str] = {
    Qt.Key.Key_Space: "Space",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Return: "Enter",
    Qt.Key.Key_Enter: "Enter",
    Qt.Key.Key_Backspace: "Backspace",
    Qt.Key.Key_Insert: "Insert",
    Qt.Key.Key_Delete: "Delete",
    Qt.Key.Key_Home: "Home",
    Qt.Key.Key_End: "End",
    Qt.Key.Key_PageUp: "PageUp",
    Qt.Key.Key_PageDown: "PageDown",
    Qt.Key.Key_Up: "Up",
    Qt.Key.Key_Down: "Down",
    Qt.Key.Key_Left: "Left",
    Qt.Key.Key_Right: "Right",
    Qt.Key.Key_Print: "PrintScreen",
    Qt.Key.Key_QuoteLeft: "`",
    Qt.Key.Key_AsciiTilde: "`",
    Qt.Key.Key_Minus: "-",
    Qt.Key.Key_Underscore: "-",
    Qt.Key.Key_Equal: "=",
    Qt.Key.Key_Plus: "=",
    Qt.Key.Key_BracketLeft: "[",
    Qt.Key.Key_BraceLeft: "[",
    Qt.Key.Key_BracketRight: "]",
    Qt.Key.Key_BraceRight: "]",
    Qt.Key.Key_Backslash: "\\",
    Qt.Key.Key_Bar: "\\",
    Qt.Key.Key_Semicolon: ";",
    Qt.Key.Key_Colon: ";",
    Qt.Key.Key_Apostrophe: "'",
    Qt.Key.Key_QuoteDbl: "'",
    Qt.Key.Key_Comma: ",",
    Qt.Key.Key_Less: ",",
    Qt.Key.Key_Period: ".",
    Qt.Key.Key_Greater: ".",
    Qt.Key.Key_Slash: "/",
    Qt.Key.Key_Question: "/",
}
for _i in range(1, 13):
    _QT_KEY_TO_NAME[getattr(Qt.Key, f"Key_F{_i}")] = f"F{_i}"


def qt_event_to_hotkey_str(key: int, modifiers: Qt.KeyboardModifier) -> Optional[str]:
    """将 Qt 按键事件转换为标准快捷键字符串（如 Ctrl+Shift+A）。"""
    if key in (
        Qt.Key.Key_Control,
        Qt.Key.Key_Shift,
        Qt.Key.Key_Alt,
        Qt.Key.Key_Meta,
        Qt.Key.Key_unknown,
        Qt.Key.Key_Escape,
    ):
        return None

    parts: list[str] = []
    if modifiers & Qt.KeyboardModifier.ControlModifier:
        parts.append("Ctrl")
    if modifiers & Qt.KeyboardModifier.AltModifier:
        parts.append("Alt")
    if modifiers & Qt.KeyboardModifier.ShiftModifier:
        parts.append("Shift")
    if modifiers & Qt.KeyboardModifier.MetaModifier:
        parts.append("Win")

    key_name: Optional[str] = None
    if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
        key_name = chr(ord("A") + (key - Qt.Key.Key_A))
    elif Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
        key_name = chr(ord("0") + (key - Qt.Key.Key_0))
    elif key in _QT_KEY_TO_NAME:
        key_name = _QT_KEY_TO_NAME[key]
    else:
        seq = QKeySequence(key).toString()
        if len(seq) == 1 and seq.isalnum():
            key_name = seq.upper()

    if not key_name:
        return None

    is_fn_key = key_name.startswith("F") and key_name[1:].isdigit()
    if not parts and not is_fn_key:
        return None

    parts.append(key_name)
    return "+".join(parts)


def parse_hotkey(combo: str) -> tuple[int, int, str]:
    """解析快捷键字符串，返回 (modifiers, vk_code, normalized_str)。解析失败抛出 ValueError。"""
    raw = (combo or "").strip()
    if not raw:
        raise ValueError("空快捷键")

    tokens = [t.strip() for t in raw.split("+") if t.strip()]
    if not tokens:
        raise ValueError("无效快捷键")

    mods = 0
    vk = 0
    key_display = ""

    for token in tokens:
        low = token.lower()
        if low in _MOD_MAP:
            mods |= _MOD_MAP[low]
        else:
            if vk != 0:
                raise ValueError(f"包含多个主键: {combo}")
            if len(token) == 1 and "a" <= low <= "z":
                vk = ord(token.upper())
                key_display = token.upper()
            elif len(token) == 1 and "0" <= token <= "9":
                vk = ord(token)
                key_display = token
            elif low in _SPECIAL_VK:
                vk, key_display = _SPECIAL_VK[low]
            else:
                raise ValueError(f"不支持的按键: {token}")

    if vk == 0:
        raise ValueError("缺少主键（例如 A、Q、F1）")

    is_fn_key = 0x70 <= vk <= 0x7B
    if mods == 0 and not is_fn_key:
        raise ValueError("必须包含修饰键（Ctrl / Alt / Shift / Win），或使用 F1–F12")

    norm_parts = [name for bit, name in _MOD_DISPLAY if mods & bit]
    norm_parts.append(key_display)
    return mods, vk, "+".join(norm_parts)


@dataclass
class HotkeyStatus:
    action: str
    combo: str
    state: str  # ok | disabled | conflict | duplicate | invalid
    message: str


class _WinHotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, manager: "HotkeyManager") -> None:
        super().__init__()
        self._manager = manager

    def nativeEventFilter(self, eventType, message):
        if eventType == b"windows_generic_MSG":
            try:
                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    action = self._manager._id_to_action.get(hk_id)
                    if action:
                        QTimer.singleShot(0, lambda a=action: self._manager.triggered.emit(a))
                        return True, 0
            except Exception as exc:
                logger.debug("nativeEventFilter 解析异常: %s", exc)
        return False, 0


class HotkeyManager(QObject):
    """全局热键注册器，支持 Windows 系统级冲突检测与热更新。"""

    triggered = Signal(str)

    _BASE_ID = 0x5352  # "SR"
    _TEST_ID = 0x7F01

    def __init__(self, app) -> None:
        super().__init__()
        self._app = app
        self._filter = _WinHotkeyFilter(self)
        self._app.installNativeEventFilter(self._filter)
        self._action_to_id: dict[str, int] = {}
        self._id_to_action: dict[int, str] = {}
        self._registered_combos: dict[str, str] = {}
        self.statuses: dict[str, HotkeyStatus] = {}

    def unregister_all(self) -> None:
        for hk_id in list(self._id_to_action.keys()):
            _user32.UnregisterHotKey(None, hk_id)
        self._action_to_id.clear()
        self._id_to_action.clear()
        self._registered_combos.clear()
        self.statuses.clear()

    def apply_bindings(self, bindings: dict[str, str]) -> dict[str, HotkeyStatus]:
        """重新注册所有快捷键并返回逐项状态（含冲突详情）。"""
        self.unregister_all()
        seen_norm: dict[str, str] = {}
        next_id = self._BASE_ID

        for action, raw_combo in bindings.items():
            combo = (raw_combo or "").strip()
            if not combo:
                self.statuses[action] = HotkeyStatus(action, "", "disabled", "未设置（已禁用）")
                continue

            try:
                mods, vk, norm = parse_hotkey(combo)
            except ValueError as exc:
                self.statuses[action] = HotkeyStatus(action, combo, "invalid", f"格式无效：{exc}")
                continue

            if norm in seen_norm:
                other_action = seen_norm[norm]
                other_label = HOTKEY_LABELS.get(other_action, other_action)
                self.statuses[action] = HotkeyStatus(
                    action,
                    norm,
                    "duplicate",
                    f"与「{other_label}」重复",
                )
                continue

            seen_norm[norm] = action
            hk_id = next_id
            next_id += 1

            ctypes.set_last_error(0)
            ok = _user32.RegisterHotKey(None, hk_id, mods | MOD_NOREPEAT, vk)
            if ok:
                self._action_to_id[action] = hk_id
                self._id_to_action[hk_id] = action
                self._registered_combos[action] = norm
                self.statuses[action] = HotkeyStatus(action, norm, "ok", "已生效")
                logger.info("全局快捷键已注册: %s -> %s", action, norm)
            else:
                err = ctypes.get_last_error()
                if err == ERROR_HOTKEY_ALREADY_REGISTERED:
                    msg = "冲突：已被系统或其他软件占用（如微信/QQ/浏览器）"
                else:
                    msg = f"注册失败（系统错误码 {err}）"
                self.statuses[action] = HotkeyStatus(action, norm, "conflict", msg)
                logger.warning("全局快捷键注册失败: %s -> %s (%s)", action, norm, msg)

        return dict(self.statuses)

    def test_combo(
        self,
        action: str,
        combo: str,
        draft_bindings: dict[str, str],
    ) -> HotkeyStatus:
        """在不破坏当前已注册快捷键的情况下，实时检测一个候选快捷键是否冲突。"""
        combo = (combo or "").strip()
        if not combo:
            return HotkeyStatus(action, "", "disabled", "未设置（留空即禁用）")

        try:
            mods, vk, norm = parse_hotkey(combo)
        except ValueError as exc:
            return HotkeyStatus(action, combo, "invalid", f"无效：{exc}")

        for other_action, other_combo in draft_bindings.items():
            if other_action == action or not (other_combo or "").strip():
                continue
            try:
                _, _, other_norm = parse_hotkey(other_combo)
                if other_norm == norm:
                    other_label = HOTKEY_LABELS.get(other_action, other_action)
                    return HotkeyStatus(
                        action, norm, "duplicate", f"与本软件「{other_label}」重复"
                    )
            except ValueError:
                pass

        # 若该快捷键当前已经由本软件自己成功注册，则说明系统层面未被外部占用
        if norm in self._registered_combos.values():
            return HotkeyStatus(action, norm, "ok", "可用（无冲突）")

        ctypes.set_last_error(0)
        ok = _user32.RegisterHotKey(None, self._TEST_ID, mods | MOD_NOREPEAT, vk)
        if ok:
            _user32.UnregisterHotKey(None, self._TEST_ID)
            return HotkeyStatus(action, norm, "ok", "可用（无冲突）")

        err = ctypes.get_last_error()
        if err == ERROR_HOTKEY_ALREADY_REGISTERED:
            return HotkeyStatus(
                action, norm, "conflict", "冲突：已被系统或其他软件占用，请换一个"
            )
        return HotkeyStatus(action, norm, "conflict", f"无法注册（错误码 {err}）")

    def get_conflicts(self) -> list[HotkeyStatus]:
        return [s for s in self.statuses.values() if s.state in ("conflict", "duplicate", "invalid")]

    def cleanup(self) -> None:
        self.unregister_all()
        try:
            self._app.removeNativeEventFilter(self._filter)
        except Exception:
            pass
