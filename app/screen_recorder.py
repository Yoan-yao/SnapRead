"""区域录屏模块：直接复用截图选区，支持 MP4（流式写入）与 GIF 录制、外置不入镜红框、暂停与一键复制文件。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np
from PIL import Image
from PySide6.QtCore import QMimeData, QPoint, QRect, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QWidget

from .paths import RECORDINGS_DIR, ensure_dirs

logger = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.wintypes.DWORD),
    ]


_user32.GetCursorPos.argtypes = [ctypes.POINTER(ctypes.wintypes.POINT)]
_user32.GetCursorPos.restype = ctypes.wintypes.BOOL
_user32.MonitorFromPoint.argtypes = [ctypes.wintypes.POINT, ctypes.wintypes.DWORD]
_user32.MonitorFromPoint.restype = ctypes.wintypes.HMONITOR
_user32.GetMonitorInfoW.argtypes = [ctypes.wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
_user32.GetMonitorInfoW.restype = ctypes.wintypes.BOOL

MONITOR_DEFAULTTONEAREST = 2


def compute_physical_capture_rect(
    screen_geom: QRect,
    local_sel: QRect,
    dpr: float,
) -> dict[str, int]:
    """将截图选区精准换算为 Windows 物理像素坐标（兼容 125%/150% 缩放及多显示器）。"""
    # 通过选区在屏幕上的中心点查找对应物理显示器原点
    center_pt = ctypes.wintypes.POINT(
        int(round((screen_geom.x() + screen_geom.width() / 2) * dpr)),
        int(round((screen_geom.y() + screen_geom.height() / 2) * dpr)),
    )
    mon_left = int(round(screen_geom.x() * dpr))
    mon_top = int(round(screen_geom.y() * dpr))

    try:
        hmon = _user32.MonitorFromPoint(center_pt, MONITOR_DEFAULTTONEAREST)
        if hmon:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                mon_left = int(info.rcMonitor.left)
                mon_top = int(info.rcMonitor.top)
    except Exception as exc:
        logger.debug("获取物理显示器原点失败，使用默认换算: %s", exc)

    left = mon_left + int(round(local_sel.x() * dpr))
    top = mon_top + int(round(local_sel.y() * dpr))
    width = max(16, int(round(local_sel.width() * dpr)))
    height = max(16, int(round(local_sel.height() * dpr)))

    # 强制偶数宽高以兼容所有 MP4 播放器
    width = width - (width % 2)
    height = height - (height % 2)
    return {"left": left, "top": top, "width": width, "height": height}


def _draw_cursor_on_bgr(frame: np.ndarray, cap_left: int, cap_top: int) -> None:
    """将当前鼠标光标以清晰箭头绘制在录制帧上（不侵入系统）。"""
    pt = ctypes.wintypes.POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return
    x = pt.x - cap_left
    y = pt.y - cap_top
    h, w = frame.shape[:2]
    if not (0 <= x < w and 0 <= y < h):
        return

    arrow = np.array(
        [
            [x, y],
            [x, y + 17],
            [x + 4, y + 13],
            [x + 8, y + 20],
            [x + 10, y + 19],
            [x + 6, y + 12],
            [x + 12, y + 12],
        ],
        dtype=np.int32,
    )
    cv2.fillPoly(frame, [arrow], (255, 255, 255), lineType=cv2.LINE_AA)
    cv2.polylines(frame, [arrow], True, (20, 20, 20), 1, lineType=cv2.LINE_AA)


class _BorderStrip(QWidget):
    """外置在录屏框外侧的 2px 红色指示条，鼠标穿透且不会被录进画面。"""

    def __init__(self, rect: QRect, color: str = "#EF4444") -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet(f"background-color: {color};")
        self.setGeometry(rect)


class RecordDonePopup(QWidget):
    """录屏完成后的极简悬浮条：一键复制文件（可直接粘贴微信）、播放或打开目录。"""

    def __init__(self, file_path: Path, anchor_pos: QPoint) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._file_path = file_path

        size_mb = file_path.stat().st_size / (1024 * 1024) if file_path.exists() else 0.0

        card = QFrame(self)
        card.setStyleSheet(
            """
            QFrame {
                background-color: #1F2937;
                border: 1px solid #374151;
                border-radius: 8px;
            }
            QLabel {
                color: #F3F4F6;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                padding: 0 4px;
            }
            QPushButton {
                background-color: #374151;
                color: #F9FAFB;
                border: none;
                border-radius: 5px;
                padding: 4px 9px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton:hover { background-color: #4B5563; }
            QPushButton#copyBtn {
                background-color: #10B981;
                color: #FFFFFF;
                font-weight: 600;
            }
            QPushButton#copyBtn:hover { background-color: #059669; }
            """
        )
        lay = QHBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(6)

        lbl = QLabel(f"✅ 已保存 {file_path.name} ({size_mb:.2f} MB)", card)
        lay.addWidget(lbl)

        self._btn_copy = QPushButton("📋 复制文件", card)
        self._btn_copy.setObjectName("copyBtn")
        self._btn_copy.setToolTip("复制视频文件到剪贴板，可直接 Ctrl+V 发送到微信")
        self._btn_copy.clicked.connect(self._copy_file)
        lay.addWidget(self._btn_copy)

        btn_play = QPushButton("▶ 播放", card)
        btn_play.clicked.connect(lambda: os.startfile(str(self._file_path)))
        lay.addWidget(btn_play)

        btn_dir = QPushButton("📁 目录", card)
        btn_dir.clicked.connect(self._open_in_explorer)
        lay.addWidget(btn_dir)

        btn_close = QPushButton("✕", card)
        btn_close.setFixedWidth(26)
        btn_close.clicked.connect(self.close)
        lay.addWidget(btn_close)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(card)
        self.adjustSize()

        screen = QGuiApplication.screenAt(anchor_pos) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        x = max(avail.left() + 8, min(anchor_pos.x(), avail.right() - self.width() - 8))
        y = max(avail.top() + 8, min(anchor_pos.y(), avail.bottom() - self.height() - 8))
        self.move(x, y)

        # 12 秒无操作自动收起
        QTimer.singleShot(12000, self.close)

    def _copy_file(self) -> None:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self._file_path))])
        QGuiApplication.clipboard().setMimeData(mime)
        self._btn_copy.setText("已复制 ✓")

    def _open_in_explorer(self) -> None:
        subprocess.Popen(["explorer", "/select,", str(self._file_path)])


class RegionRecorderSession(QWidget):
    """一次区域录屏会话：外置红框 + 底部悬浮控制条 + 后台高频抓帧编码。"""

    finished = Signal(str, QPoint)  # (保存成功的文件路径或空字符串, 悬浮条位置)
    failed = Signal(str)

    def __init__(
        self,
        global_rect: QRect,
        phys_rect: dict[str, int],
        rec_cfg: dict[str, Any],
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self._global_rect = global_rect
        self._phys_rect = phys_rect
        self._fmt = (rec_cfg.get("format") or "mp4").lower()
        if self._fmt not in ("mp4", "gif"):
            self._fmt = "mp4"
        self._fps = int(rec_cfg.get("gif_fps", 12) if self._fmt == "gif" else rec_cfg.get("fps", 24))
        self._fps = max(5, min(30, self._fps))
        self._draw_cursor = bool(rec_cfg.get("draw_cursor", True))

        custom_dir = (rec_cfg.get("save_dir") or "").strip()
        if custom_dir:
            self._save_dir = Path(custom_dir)
            self._save_dir.mkdir(parents=True, exist_ok=True)
        else:
            ensure_dirs()
            self._save_dir = RECORDINGS_DIR

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._output_path = self._save_dir / f"SnapRead_{ts}.{self._fmt}"

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._cancel_flag = False
        self._elapsed_sec = 0.0
        self._last_tick = time.monotonic()
        self._blink_on = True
        self._drag_offset: QPoint | None = None

        self._borders = self._create_border_strips(global_rect)
        self._build_control_bar()
        self._position_bar()

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._on_tick)
        self._ui_timer.start(250)

        self._thread = threading.Thread(target=self._record_loop, daemon=True)
        self._thread.start()

        for b in self._borders:
            b.show()
        self.show()
        self.raise_()

    @staticmethod
    def _create_border_strips(r: QRect) -> list[_BorderStrip]:
        t = 2
        gap = 2  # 与录制区外沿保留 2px 间隙，确保红框绝不被录进画面
        return [
            _BorderStrip(QRect(r.left() - gap - t, r.top() - gap - t, r.width() + (gap + t) * 2, t)),
            _BorderStrip(QRect(r.left() - gap - t, r.bottom() + 1 + gap, r.width() + (gap + t) * 2, t)),
            _BorderStrip(QRect(r.left() - gap - t, r.top() - gap, t, r.height() + gap * 2)),
            _BorderStrip(QRect(r.right() + 1 + gap, r.top() - gap, t, r.height() + gap * 2)),
        ]

    def _build_control_bar(self) -> None:
        card = QFrame(self)
        card.setStyleSheet(
            """
            QFrame {
                background-color: #1F2937;
                border: 1px solid #374151;
                border-radius: 8px;
            }
            QLabel {
                color: #F3F4F6;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton {
                background-color: #374151;
                color: #F9FAFB;
                border: none;
                border-radius: 5px;
                padding: 4px 10px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton:hover { background-color: #4B5563; }
            QPushButton#stopBtn {
                background-color: #EF4444;
                color: #FFFFFF;
                font-weight: 600;
            }
            QPushButton#stopBtn:hover { background-color: #DC2626; }
            """
        )
        lay = QHBoxLayout(card)
        lay.setContentsMargins(10, 5, 8, 5)
        lay.setSpacing(6)

        self._dot_lbl = QLabel("●", card)
        self._dot_lbl.setStyleSheet("color: #EF4444; font-size: 14px;")
        lay.addWidget(self._dot_lbl)

        self._time_lbl = QLabel("00:00", card)
        self._time_lbl.setStyleSheet("font-weight: 600; min-width: 42px;")
        lay.addWidget(self._time_lbl)

        info_lbl = QLabel(
            f"{self._phys_rect['width']}×{self._phys_rect['height']} · {self._fmt.upper()}",
            card,
        )
        info_lbl.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        lay.addWidget(info_lbl)

        self._btn_pause = QPushButton("⏸ 暂停", card)
        self._btn_pause.clicked.connect(self._toggle_pause)
        lay.addWidget(self._btn_pause)

        self._btn_stop = QPushButton("⏹ 停止保存", card)
        self._btn_stop.setObjectName("stopBtn")
        self._btn_stop.clicked.connect(self.stop_and_save)
        lay.addWidget(self._btn_stop)

        btn_cancel = QPushButton("✕ 取消", card)
        btn_cancel.clicked.connect(self.cancel_recording)
        lay.addWidget(btn_cancel)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(card)
        self.adjustSize()

    def _position_bar(self) -> None:
        r = self._global_rect
        screen = QGuiApplication.screenAt(r.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()

        x = r.left() + (r.width() - self.width()) // 2
        x = max(avail.left() + 8, min(x, avail.right() - self.width() - 8))

        y = r.bottom() + 10
        if y + self.height() + 8 > avail.bottom():
            y = r.top() - self.height() - 10
        if y < avail.top() + 8:
            y = avail.bottom() - self.height() - 12

        self.move(x, y)

    def _on_tick(self) -> None:
        now = time.monotonic()
        if not self._pause_event.is_set():
            self._elapsed_sec += now - self._last_tick
            self._blink_on = not self._blink_on
            self._dot_lbl.setStyleSheet(
                "color: #EF4444; font-size: 14px;"
                if self._blink_on
                else "color: #7F1D1D; font-size: 14px;"
            )
        else:
            self._dot_lbl.setStyleSheet("color: #F59E0B; font-size: 14px;")
        self._last_tick = now

        total_s = int(self._elapsed_sec)
        mm, ss = divmod(total_s, 60)
        self._time_lbl.setText(f"{mm:02d}:{ss:02d}")

    def _toggle_pause(self) -> None:
        if self._pause_event.is_set():
            self._pause_event.clear()
            self._btn_pause.setText("⏸ 暂停")
            for b in self._borders:
                b.setStyleSheet("background-color: #EF4444;")
        else:
            self._pause_event.set()
            self._btn_pause.setText("▶ 继续")
            for b in self._borders:
                b.setStyleSheet("background-color: #F59E0B;")

    def _record_loop(self) -> None:
        mon = self._phys_rect
        w, h = mon["width"], mon["height"]
        interval = 1.0 / self._fps

        writer = None
        gif_frames: list[Image.Image] = []
        frame_count = 0

        try:
            if self._fmt == "mp4":
                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                writer = cv2.VideoWriter(str(self._output_path), fourcc, float(self._fps), (w, h))
                if not writer.isOpened():
                    raise RuntimeError("无法初始化 MP4 编码器")

            with mss.mss() as sct:
                next_t = time.monotonic()
                while not self._stop_event.is_set():
                    if self._pause_event.is_set():
                        time.sleep(0.05)
                        next_t = time.monotonic()
                        continue

                    raw = sct.grab(mon)
                    bgr = np.array(raw, dtype=np.uint8)[:, :, :3].copy()
                    if bgr.shape[1] != w or bgr.shape[0] != h:
                        bgr = cv2.resize(bgr, (w, h))

                    if self._draw_cursor:
                        _draw_cursor_on_bgr(bgr, mon["left"], mon["top"])

                    if self._fmt == "mp4" and writer is not None:
                        writer.write(bgr)
                    else:
                        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                        gif_frames.append(Image.fromarray(rgb))
                        # 保护内存：GIF 最多录制约 45 秒（避免长时间录 GIF 撑爆内存）
                        if len(gif_frames) >= self._fps * 45:
                            self._stop_event.set()
                            break

                    frame_count += 1
                    next_t += interval
                    sleep_for = next_t - time.monotonic()
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    else:
                        next_t = time.monotonic()

            if writer is not None:
                writer.release()
                writer = None

            if self._cancel_flag or frame_count == 0:
                self._output_path.unlink(missing_ok=True)
                return

            if self._fmt == "gif" and gif_frames:
                dur_ms = max(20, int(round(1000.0 / self._fps)))
                gif_frames[0].save(
                    str(self._output_path),
                    save_all=True,
                    append_images=gif_frames[1:],
                    duration=dur_ms,
                    loop=0,
                    optimize=True,
                )

        except Exception as exc:
            logger.exception("区域录屏失败")
            if writer is not None:
                writer.release()
            self._output_path.unlink(missing_ok=True)
            self.failed.emit(str(exc))

    def _cleanup_borders(self) -> None:
        self._ui_timer.stop()
        for b in self._borders:
            try:
                b.close()
            except Exception:
                pass
        self._borders.clear()

    def stop_and_save(self) -> None:
        self._btn_stop.setEnabled(False)
        self._btn_stop.setText("正在保存...")
        self._cancel_flag = False
        self._stop_event.set()
        self._cleanup_borders()

        anchor = self.pos()
        # 在后台等待编码线程收尾（特别是 GIF 写入可能需 1~2 秒）
        QTimer.singleShot(50, lambda: self._wait_finish(anchor))

    def _wait_finish(self, anchor: QPoint) -> None:
        if self._thread.is_alive():
            QTimer.singleShot(60, lambda: self._wait_finish(anchor))
            return

        if not self._cancel_flag and self._output_path.exists():
            self.finished.emit(str(self._output_path), anchor)
        else:
            self.finished.emit("", anchor)
        self.close()

    def cancel_recording(self) -> None:
        self._cancel_flag = True
        self._stop_event.set()
        self._cleanup_borders()
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._output_path.unlink(missing_ok=True)
        self.finished.emit("", self.pos())
        self.close()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)
