"""SnapRead 启动入口：单实例保护、项目内日志、高 DPI 支持。"""

from __future__ import annotations

import ctypes
import logging
import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from app.paths import LOG_FILE, ensure_dirs
from app.tray_app import SnapReadApp

ERROR_ALREADY_EXISTS = 183


def _acquire_single_instance() -> int | None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateMutexW(None, False, "Local\\SnapRead_SingleInstance_Mutex_v1")
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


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
    mutex = _acquire_single_instance()
    app = QApplication(sys.argv)
    app.setApplicationName("SnapRead")

    if mutex is None:
        QMessageBox.information(
            None,
            "SnapRead 已在运行",
            "SnapRead 已经在后台运行中，请在屏幕右下角系统托盘中查看图标。",
        )
        return 0

    silent_start = any(arg.lower() in ("--autostart", "--silent") for arg in sys.argv[1:])
    controller = SnapReadApp(app, show_main_window=not silent_start)
    app.aboutToQuit.connect(controller.quit_app)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
