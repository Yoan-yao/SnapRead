"""SnapRead 启动入口：单实例保护、项目内日志、高 DPI 支持。"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from app.paths import LOG_FILE, ensure_dirs
from app.tray_app import SnapReadApp

ERROR_ALREADY_EXISTS = 183


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
_kernel32.CreateMutexW.restype = ctypes.c_void_p
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = ctypes.c_bool


def _acquire_single_instance(wait_seconds: float = 0.0) -> int | None:
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        ctypes.set_last_error(0)
        handle = _kernel32.CreateMutexW(None, False, "Local\\SnapRead_SingleInstance_Mutex_v1")
        if not handle:
            return None
        if ctypes.get_last_error() != ERROR_ALREADY_EXISTS:
            return int(handle)
        _kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.08)


def _release_single_instance(handle_ref: list[int | None]) -> None:
    h = handle_ref[0]
    if h:
        handle_ref[0] = None
        try:
            _kernel32.CloseHandle(ctypes.c_void_p(h))
        except Exception:
            pass


def _setup_logging() -> None:
    ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def main() -> int:
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    _setup_logging()
    args_low = {arg.lower() for arg in sys.argv[1:]}
    is_restart = "--restart" in args_low
    mutex = _acquire_single_instance(wait_seconds=4.0 if is_restart else 0.0)
    app = QApplication(sys.argv)
    app.setApplicationName("SnapRead")

    if mutex is None:
        QMessageBox.information(
            None,
            "SnapRead 已在运行",
            "SnapRead 已经在后台运行中，请在屏幕右下角系统托盘中查看图标。",
        )
        return 0

    mutex_ref: list[int | None] = [mutex]
    silent_start = bool(args_low & {"--autostart", "--silent", "--restart"})
    controller = SnapReadApp(
        app,
        show_main_window=not silent_start,
        release_mutex_cb=lambda: _release_single_instance(mutex_ref),
    )
    app.aboutToQuit.connect(controller.quit_app)
    try:
        return app.exec()
    finally:
        _release_single_instance(mutex_ref)


if __name__ == "__main__":
    raise SystemExit(main())
