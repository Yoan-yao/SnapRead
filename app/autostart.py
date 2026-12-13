"""Windows 当前用户开机自启管理（HKCU Run 键，默认不写入，取消勾选即彻底删除）。"""

from __future__ import annotations

import logging
import sys
import winreg
from pathlib import Path

from .paths import APP_ROOT

logger = logging.getLogger(__name__)

_RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALUE_NAME = "SnapRead"


def _build_launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --autostart'
    pythonw = APP_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        exe = Path(sys.executable)
        cand = exe.with_name("pythonw.exe")
        pythonw = cand if cand.exists() else exe
    main_py = APP_ROOT / "main.py"
    return f'"{pythonw}" "{main_py}" --autostart'


def sync_autostart_command_if_enabled() -> None:
    """若当前已开启开机自启且旧注册表项缺少 --autostart 参数，自动静默补齐。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _VALUE_NAME)
        val_str = str(val or "")
        if str(APP_ROOT).lower() in val_str.lower() and "--autostart" not in val_str.lower():
            set_autostart_enabled(True)
    except Exception:
        pass


def is_autostart_enabled() -> bool:
    """读取注册表真实状态，判断 SnapRead 开机自启是否已启用。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _VALUE_NAME)
            return bool(val and str(APP_ROOT).lower() in str(val).lower())
    except FileNotFoundError:
        return False
    except Exception as exc:
        logger.warning("读取开机自启状态失败: %s", exc)
        return False


def set_autostart_enabled(enabled: bool) -> tuple[bool, str]:
    """设置或彻底移除当前用户的开机自启项。返回 (成功与否, 提示信息)。"""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            _RUN_KEY_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                cmd = _build_launch_command()
                winreg.SetValueEx(key, _VALUE_NAME, 0, winreg.REG_SZ, cmd)
                logger.info("已开启开机自启: %s", cmd)
                return True, "已开启开机自启"
            else:
                try:
                    winreg.DeleteValue(key, _VALUE_NAME)
                    logger.info("已移除开机自启项")
                except FileNotFoundError:
                    pass
                return True, "已关闭开机自启"
    except Exception as exc:
        logger.error("设置开机自启失败: %s", exc)
        return False, f"设置开机自启失败：{exc}"
