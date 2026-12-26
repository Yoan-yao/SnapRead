"""区域录屏模块：复用截图选区，支持 MP4（H.264 + 电脑内录/麦克风 AAC 音频）与 GIF 录制、外置不入镜红框、暂停与一键复制文件。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import os
import shutil
import subprocess
import tempfile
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

from .audio_recorder import WasapiWavRecorder
from .paths import APP_ROOT, RECORDINGS_DIR, ensure_dirs
from .theme import build_bar_decor_widget, build_floating_bar_qss, get_theme

logger = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_SUBPROCESS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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


def find_ffmpeg() -> str | None:
    """定位可用的 ffmpeg 可执行文件（程序内置目录 -> 系统 PATH -> imageio-ffmpeg）。"""
    for cand in (
        APP_ROOT / "bin" / "ffmpeg.exe",
        APP_ROOT / "ffmpeg.exe",
        APP_ROOT / "_internal" / "ffmpeg.exe",
        APP_ROOT / "_internal" / "bin" / "ffmpeg.exe",
    ):
        if cand.exists():
            return str(cand)

    found = shutil.which("ffmpeg")
    if found:
        return found

    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass

    return None


def _start_ffmpeg_video_pipe(
    ffmpeg_exe: str,
    out_path: Path,
    width: int,
    height: int,
    fps: int,
) -> tuple[subprocess.Popen, Any]:
    """启动实时 H.264 编码管道（画质清晰、体积小且兼容微信/网页/系统播放器）。"""
    err_log = tempfile.TemporaryFile(mode="w+b")
    cmd = [
        ffmpeg_exe,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "bgr24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "-",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=err_log,
        creationflags=_SUBPROCESS_NO_WINDOW,
    )
    return proc, err_log


def _close_ffmpeg_pipe(proc: subprocess.Popen | None, err_log: Any) -> bool:
    """优雅关闭 ffmpeg 视频写入管道并返回是否成功。"""
    ok = False
    try:
        if proc is not None:
            if proc.stdin:
                try:
                    proc.stdin.flush()
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = -1
            ok = rc == 0
            if not ok and err_log is not None:
                try:
                    err_log.seek(0)
                    msg = err_log.read().decode("utf-8", errors="ignore").strip()
                    if msg:
                        logger.warning("ffmpeg 视频编码异常 (rc=%s): %s", rc, msg)
                except Exception:
                    pass
    finally:
        if err_log is not None:
            try:
                err_log.close()
            except Exception:
                pass
    return ok


def mux_video_and_audio(
    ffmpeg_exe: str,
    video_path: Path,
    output_path: Path,
    duration_sec: float,
    sys_wav: Path | None = None,
    mic_wav: Path | None = None,
    system_volume: float = 1.0,
    mic_gain: float = 3.2,
    duck_system_audio: bool = True,
) -> bool:
    """将无声视频与系统内录/麦克风 WAV 极速封装为带 AAC 音频的 MP4（支持人声增益与自动压低背景音）。"""
    if sys_wav is None and mic_wav is None:
        return False

    sys_vol = max(0.1, min(2.0, float(system_volume)))
    mic_vol = max(0.5, min(10.0, float(mic_gain)))

    # 麦克风处理链：单声道居中防无线麦偏耳 + 去低频嗡嗡声 + 人声增益 + 柔和压缩防爆音 + 限幅器
    # 注意：FFmpeg acompressor 的 threshold/makeup 均采用线性值（0.15 ≈ -16.5dB，makeup=1.6 ≈ +4dB）
    mic_chain = (
        "aresample=48000,"
        "pan=stereo|c0=0.85*c0+0.85*c1|c1=0.85*c0+0.85*c1,"
        "highpass=f=80,"
        f"volume={mic_vol:.2f},"
        "acompressor=threshold=0.15:ratio=3:attack=10:release=150:makeup=1.6,"
        "alimiter=limit=0.95"
    )

    cmd = [ffmpeg_exe, "-y", "-loglevel", "error", "-i", str(video_path)]

    if sys_wav is not None and mic_wav is None:
        cmd.extend(["-i", str(sys_wav)])
        if abs(sys_vol - 1.0) > 0.01:
            cmd.extend(
                [
                    "-filter_complex",
                    f"[1:a]volume={sys_vol:.2f},alimiter=limit=0.95[aout]",
                    "-map",
                    "0:v:0",
                    "-map",
                    "[aout]",
                ]
            )
        else:
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
    elif mic_wav is not None and sys_wav is None:
        cmd.extend(
            [
                "-i",
                str(mic_wav),
                "-filter_complex",
                f"[1:a]{mic_chain}[aout]",
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
            ]
        )
    else:
        assert sys_wav is not None and mic_wav is not None
        cmd.extend(["-i", str(sys_wav), "-i", str(mic_wav)])
        if duck_system_audio:
            # 人声优先（侧链闪避）：不说话时系统音保持清晰，开口说话时自动平滑压低背景音
            fc = (
                f"[2:a]{mic_chain},asplit=2[mic_mix][mic_sc];"
                f"[1:a]aresample=48000,volume={sys_vol:.2f}[sys_v];"
                "[sys_v][mic_sc]sidechaincompress=threshold=0.03:ratio=4.5:attack=15:release=350:level_sc=1.5[sys_duck];"
                "[sys_duck][mic_mix]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[aout]"
            )
        else:
            fc = (
                f"[1:a]aresample=48000,volume={sys_vol:.2f}[sys_v];"
                f"[2:a]{mic_chain}[mic_mix];"
                "[sys_v][mic_mix]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[aout]"
            )
        cmd.extend(["-filter_complex", fc, "-map", "0:v:0", "-map", "[aout]"])

    cmd.extend(
        [
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
        ]
    )
    if duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])
    cmd.append(str(output_path))

    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_SUBPROCESS_NO_WINDOW,
            timeout=120,
        )
        if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
            return True
        err_text = res.stderr.decode("utf-8", errors="ignore").strip()
        logger.warning("音视频合流失败 (rc=%s): %s", res.returncode, err_text)
        return False
    except Exception as exc:
        logger.warning("调用 ffmpeg 音视频合流异常: %s", exc)
        return False


def compute_physical_capture_rect(
    screen_geom: QRect,
    local_sel: QRect,
    dpr: float,
) -> dict[str, int]:
    """将截图选区精准换算为 Windows 物理像素坐标（兼容 125%/150% 缩放及多显示器）。"""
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

    # 强制偶数宽高以兼容所有 MP4 播放器与 yuv420p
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

    def __init__(self, file_path: Path, anchor_pos: QPoint, theme_id: str = "default") -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._file_path = file_path
        theme = get_theme(theme_id)

        size_mb = file_path.stat().st_size / (1024 * 1024) if file_path.exists() else 0.0

        card = QFrame(self)
        card.setObjectName("floatingBar")
        card.setStyleSheet(build_floating_bar_qss(theme, ghost_buttons=False, btn_padding="4px 9px"))
        lay = QHBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(6)

        decor = build_bar_decor_widget(theme, card)
        if decor is not None:
            lay.addWidget(decor)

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
    """一次区域录屏会话：外置红框 + 底部悬浮控制条 + 后台音画同步录制与封装。"""

    finished = Signal(str, QPoint)  # (保存成功的文件路径或空字符串, 悬浮条位置)
    failed = Signal(str)

    def __init__(
        self,
        global_rect: QRect,
        phys_rect: dict[str, int],
        rec_cfg: dict[str, Any],
        theme_id: str = "default",
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self._theme = get_theme(theme_id)
        self._global_rect = global_rect
        self._phys_rect = phys_rect
        self._fmt = (rec_cfg.get("format") or "mp4").lower()
        if self._fmt not in ("mp4", "gif"):
            self._fmt = "mp4"
        self._fps = int(rec_cfg.get("gif_fps", 12) if self._fmt == "gif" else rec_cfg.get("fps", 24))
        self._fps = max(5, min(30, self._fps))
        self._draw_cursor = bool(rec_cfg.get("draw_cursor", True))
        self._record_system_audio = bool(rec_cfg.get("record_system_audio", True))
        self._record_mic_audio = bool(rec_cfg.get("record_mic_audio", False))
        self._mic_device_id = str(rec_cfg.get("mic_device_id", "") or "").strip()
        self._system_volume = float(rec_cfg.get("system_volume", 1.0))
        self._mic_gain = float(rec_cfg.get("mic_gain", 3.2))
        self._duck_system_audio = bool(rec_cfg.get("duck_system_audio", True))
        self._ffmpeg_exe = find_ffmpeg() if self._fmt == "mp4" else None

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

    def _audio_badge_text(self) -> str:
        if self._fmt != "mp4":
            return ""
        want_any = self._record_system_audio or self._record_mic_audio
        if not want_any:
            return " · 🔇静音"
        if not self._ffmpeg_exe:
            return " · 🔇缺FFmpeg"
        if self._record_system_audio and self._record_mic_audio:
            return " · 🔊内录+🎤"
        if self._record_system_audio:
            return " · 🔊内录"
        return " · 🎤麦"

    def _build_control_bar(self) -> None:
        card = QFrame(self)
        card.setObjectName("floatingBar")
        card.setStyleSheet(build_floating_bar_qss(self._theme, ghost_buttons=False, btn_padding="4px 10px"))
        lay = QHBoxLayout(card)
        lay.setContentsMargins(10, 5, 8, 5)
        lay.setSpacing(6)

        decor = build_bar_decor_widget(self._theme, card)
        if decor is not None:
            lay.addWidget(decor)

        self._dot_lbl = QLabel("●", card)
        self._dot_lbl.setStyleSheet("color: #EF4444; font-size: 14px;")
        lay.addWidget(self._dot_lbl)

        self._time_lbl = QLabel("00:00", card)
        self._time_lbl.setStyleSheet("font-weight: 600; min-width: 42px;")
        lay.addWidget(self._time_lbl)

        info_lbl = QLabel(
            f"{self._phys_rect['width']}×{self._phys_rect['height']} · {self._fmt.upper()}{self._audio_badge_text()}",
            card,
        )
        info_lbl.setObjectName("mutedLbl")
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

        ffmpeg_exe = self._ffmpeg_exe
        ffmpeg_proc: subprocess.Popen | None = None
        ffmpeg_err = None
        cv_writer = None
        gif_frames: list[Image.Image] = []
        frame_count = 0

        audio_recorders: list[WasapiWavRecorder] = []
        rec_sys: WasapiWavRecorder | None = None
        rec_mic: WasapiWavRecorder | None = None
        temp_files: list[Path] = []
        temp_video_path: Path | None = None
        start_event = threading.Event()

        try:
            # 1. MP4 模式下初始化音频采集（系统内录 / 麦克风）
            if self._fmt == "mp4" and ffmpeg_exe:
                if self._record_system_audio:
                    sys_wav = self._output_path.with_name(f".{self._output_path.stem}_sys.wav")
                    temp_files.append(sys_wav)
                    cand_sys = WasapiWavRecorder(
                        output_wav=sys_wav,
                        loopback=True,
                        start_event=start_event,
                        pause_event=self._pause_event,
                        stop_event=self._stop_event,
                    )
                    if cand_sys.start():
                        rec_sys = cand_sys
                        audio_recorders.append(rec_sys)
                    else:
                        logger.warning("系统声音内录未就绪，将继续录制画面: %s", cand_sys.error_msg)

                if self._record_mic_audio:
                    mic_wav = self._output_path.with_name(f".{self._output_path.stem}_mic.wav")
                    temp_files.append(mic_wav)
                    cand_mic = WasapiWavRecorder(
                        output_wav=mic_wav,
                        loopback=False,
                        start_event=start_event,
                        pause_event=self._pause_event,
                        stop_event=self._stop_event,
                        device_id=self._mic_device_id,
                    )
                    if cand_mic.start():
                        rec_mic = cand_mic
                        audio_recorders.append(rec_mic)
                    else:
                        logger.warning("麦克风采集未就绪，将跳过麦克风: %s", cand_mic.error_msg)
            elif self._fmt == "mp4" and (self._record_system_audio or self._record_mic_audio):
                logger.warning("未检测到 ffmpeg，无法合流音频，本次将仅录制无声 MP4")

            # 2. 初始化视频编码器（优先 ffmpeg 实时 H.264，无 ffmpeg 时回退 OpenCV mp4v）
            video_out = self._output_path
            if self._fmt == "mp4":
                if audio_recorders:
                    temp_video_path = self._output_path.with_name(f".{self._output_path.stem}_video.mp4")
                    temp_files.append(temp_video_path)
                    video_out = temp_video_path

                if ffmpeg_exe:
                    try:
                        ffmpeg_proc, ffmpeg_err = _start_ffmpeg_video_pipe(
                            ffmpeg_exe, video_out, w, h, self._fps
                        )
                    except Exception as exc:
                        logger.warning("启动 ffmpeg 视频管道失败，回退 OpenCV 编码: %s", exc)
                        ffmpeg_proc = None

                if ffmpeg_proc is None:
                    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                    cv_writer = cv2.VideoWriter(str(video_out), fourcc, float(self._fps), (w, h))
                    if not cv_writer.isOpened():
                        raise RuntimeError("无法初始化 MP4 编码器")

            # 3. 与音频线程同步起跑，保证音画零漂移
            start_event.set()
            active_elapsed = 0.0
            last_t = time.monotonic()

            with mss.mss() as sct:
                while not self._stop_event.is_set():
                    now = time.monotonic()
                    if self._pause_event.is_set():
                        last_t = now
                        time.sleep(0.04)
                        continue

                    active_elapsed += now - last_t
                    last_t = now

                    raw = sct.grab(mon)
                    bgr = np.array(raw, dtype=np.uint8)[:, :, :3]
                    if bgr.shape[1] != w or bgr.shape[0] != h:
                        bgr = cv2.resize(bgr, (w, h))
                    if self._draw_cursor:
                        bgr = bgr.copy()
                        _draw_cursor_on_bgr(bgr, mon["left"], mon["top"])

                    if self._fmt == "mp4":
                        # 按真实单调时钟对齐帧数：即使大区域抓帧略慢也能严格对齐音轨时长
                        now_after = time.monotonic()
                        active_elapsed += now_after - last_t
                        last_t = now_after

                        target_frames = max(1, int(active_elapsed * self._fps) + 1)
                        repeat = max(1, min(target_frames - frame_count, self._fps))

                        if ffmpeg_proc is not None and ffmpeg_proc.stdin is not None:
                            frame_bytes = np.ascontiguousarray(bgr).tobytes()
                            for _ in range(repeat):
                                ffmpeg_proc.stdin.write(frame_bytes)
                                frame_count += 1
                        elif cv_writer is not None:
                            for _ in range(repeat):
                                cv_writer.write(bgr)
                                frame_count += 1

                        next_frame_t = frame_count * interval
                        sleep_for = next_frame_t - active_elapsed
                        if sleep_for > 0:
                            time.sleep(min(sleep_for, interval))
                    else:
                        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                        gif_frames.append(Image.fromarray(rgb))
                        frame_count += 1
                        # 保护内存：GIF 最多录制约 45 秒（避免长时间录 GIF 撑爆内存）
                        if len(gif_frames) >= self._fps * 45:
                            self._stop_event.set()
                            break
                        sleep_for = (frame_count * interval) - active_elapsed
                        if sleep_for > 0:
                            time.sleep(min(sleep_for, interval))

            # 4. 收尾视频编码器与音频线程
            self._stop_event.set()
            pipe_ok = True
            if ffmpeg_proc is not None:
                pipe_ok = _close_ffmpeg_pipe(ffmpeg_proc, ffmpeg_err)
                ffmpeg_proc = None
                ffmpeg_err = None
            if cv_writer is not None:
                cv_writer.release()
                cv_writer = None

            for rec in audio_recorders:
                rec.join(timeout=3.0)

            if self._cancel_flag or frame_count == 0:
                self._output_path.unlink(missing_ok=True)
                return

            if self._fmt == "mp4":
                if not pipe_ok and not video_out.exists():
                    raise RuntimeError("MP4 视频编码失败，请检查 ffmpeg 是否正常")

                valid_sys = (
                    rec_sys.output_wav
                    if (
                        rec_sys is not None
                        and rec_sys.frames_written > 0
                        and rec_sys.output_wav.exists()
                        and rec_sys.output_wav.stat().st_size > 44
                    )
                    else None
                )
                valid_mic = (
                    rec_mic.output_wav
                    if (
                        rec_mic is not None
                        and rec_mic.frames_written > 0
                        and rec_mic.output_wav.exists()
                        and rec_mic.output_wav.stat().st_size > 44
                    )
                    else None
                )
                if temp_video_path is not None and temp_video_path.exists():
                    if (valid_sys or valid_mic) and ffmpeg_exe:
                        dur_sec = frame_count / float(self._fps)
                        mux_ok = mux_video_and_audio(
                            ffmpeg_exe,
                            temp_video_path,
                            self._output_path,
                            duration_sec=dur_sec,
                            sys_wav=valid_sys,
                            mic_wav=valid_mic,
                            system_volume=self._system_volume,
                            mic_gain=self._mic_gain,
                            duck_system_audio=self._duck_system_audio,
                        )
                        if not mux_ok:
                            # 音视频合流失败时保留纯画面，避免丢失用户录屏
                            temp_video_path.replace(self._output_path)
                    else:
                        temp_video_path.replace(self._output_path)
            elif self._fmt == "gif" and gif_frames:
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
            if ffmpeg_proc is not None:
                _close_ffmpeg_pipe(ffmpeg_proc, ffmpeg_err)
            if cv_writer is not None:
                cv_writer.release()
            self._stop_event.set()
            for rec in audio_recorders:
                rec.join(timeout=2.0)
            self._output_path.unlink(missing_ok=True)
            self.failed.emit(str(exc))
        finally:
            start_event.set()
            for tf in temp_files:
                try:
                    tf.unlink(missing_ok=True)
                except Exception:
                    pass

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
        has_audio = (
            self._fmt == "mp4"
            and bool(self._ffmpeg_exe)
            and (self._record_system_audio or self._record_mic_audio)
        )
        self._btn_stop.setText("正在合成..." if has_audio else "正在保存...")
        self._cancel_flag = False
        self._stop_event.set()
        self._cleanup_borders()

        anchor = self.pos()
        # 在后台等待编码/音视频合流线程收尾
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
            self._thread.join(timeout=2.0)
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
