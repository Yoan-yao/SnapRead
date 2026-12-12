"""截图原位翻译结果贴图窗口：在截图原位置覆盖译文，支持原图/译文切换、点段朗读与复制。"""

from __future__ import annotations

import logging
from typing import Callable

import numpy as np
from PIL import Image
from PySide6.QtCore import QPoint, QRect, QRectF, QThread, Qt, Signal, QTimer
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
    QTextOption,
)
from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .config import AppConfig
from .ocr_engine import OcrBlock, OcrEngine
from .paths import SCREENSHOTS_DIR, ensure_dirs
from .translator import TranslatorEngine
from .tts_engine import TtsEngine

logger = logging.getLogger(__name__)
_DETACHED_WORKERS: set[QThread] = set()


def pil_to_qpixmap(img: Image.Image, dpr: float = 1.0) -> QPixmap:
    rgba = img.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimg = QImage(data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888)
    pm = QPixmap.fromImage(qimg.copy())
    pm.setDevicePixelRatio(dpr)
    return pm


def _sample_bg_color(arr_rgb: np.ndarray, x: int, y: int, w: int, h: int) -> tuple[int, int, int]:
    """采样文字框四周一圈像素的中位色，作为抹底背景色。"""
    img_h, img_w = arr_rgb.shape[:2]
    pad = 3
    x1 = max(0, x - pad)
    y1 = max(0, y - pad)
    x2 = min(img_w, x + w + pad)
    y2 = min(img_h, y + h + pad)

    samples: list[np.ndarray] = []
    if y1 < y:
        samples.append(arr_rgb[y1:y, x1:x2].reshape(-1, 3))
    if y + h < y2:
        samples.append(arr_rgb[y + h : y2, x1:x2].reshape(-1, 3))
    if x1 < x:
        samples.append(arr_rgb[y1:y2, x1:x].reshape(-1, 3))
    if x + w < x2:
        samples.append(arr_rgb[y1:y2, x + w : x2].reshape(-1, 3))

    if samples:
        pts = np.concatenate(samples, axis=0)
        if len(pts) > 0:
            med = np.median(pts, axis=0)
            return int(med[0]), int(med[1]), int(med[2])

    patch = arr_rgb[max(0, y) : min(img_h, y + h), max(0, x) : min(img_w, x + w)]
    if patch.size > 0:
        med = np.median(patch.reshape(-1, 3), axis=0)
        return int(med[0]), int(med[1]), int(med[2])
    return 250, 250, 250


def _pick_font_and_rect(
    text: str,
    box_w: int,
    box_h: int,
    avg_line_h: int,
    img_w: int,
    img_h: int,
    box_x: int,
    box_y: int,
) -> tuple[QFont, QRectF]:
    """为译文自适应字号和换行，保证尽量贴合原框且不截断文字。"""
    max_px = max(12, min(int(avg_line_h * 0.92), 42))
    min_px = 11
    avail_w = max(box_w, min(int(box_w * 1.18), img_w - box_x - 4))
    avail_w = max(avail_w, 36)

    font = QFont("Microsoft YaHei UI")
    opt = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)

    best_font = QFont("Microsoft YaHei UI")
    best_font.setPixelSize(min_px)
    best_h = float(box_h)

    for px in range(max_px, min_px - 1, -1):
        font.setPixelSize(px)
        fm = QFontMetrics(font)
        bound = fm.boundingRect(
            QRect(0, 0, int(avail_w - 6), 10000),
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
            text,
        )
        if bound.height() <= box_h + 4:
            best_font = QFont(font)
            best_h = float(max(box_h, bound.height() + 4))
            break
    else:
        # 最小字号仍超出原框高度时，允许背景块向下温和延展避免截断
        best_font.setPixelSize(min_px)
        fm = QFontMetrics(best_font)
        bound = fm.boundingRect(
            QRect(0, 0, int(avail_w - 6), 10000),
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
            text,
        )
        best_h = float(min(max(box_h, bound.height() + 6), img_h - box_y - 2))

    draw_w = min(float(avail_w), float(img_w - box_x - 2))
    return best_font, QRectF(float(box_x), float(box_y), max(24.0, draw_w), max(16.0, best_h))


def render_inplace_pixmap(
    base_image: Image.Image,
    blocks: list[OcrBlock],
    dpr: float = 1.0,
) -> tuple[QPixmap, list[QRectF]]:
    """在原图上抹除原文并原位绘制译文，返回 (译文图 QPixmap, 每块在物理像素下的实际绘制区域)。"""
    rgb = base_image.convert("RGB")
    arr_rgb = np.array(rgb)
    pm = pil_to_qpixmap(rgb, dpr=1.0)
    rendered_rects: list[QRectF] = []

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

    for blk in blocks:
        r, g, b = _sample_bg_color(arr_rgb, blk.x, blk.y, blk.w, blk.h)
        bg_color = QColor(r, g, b, 245)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        fg_color = QColor("#111827") if lum > 140 else QColor("#F9FAFB")

        # 1. 先遮盖每一条原始 OCR 行框，确保原文无残留
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_color)
        for lx, ly, lw, lh in blk.line_boxes:
            pad_x = 3
            pad_y = 2
            rect_line = QRectF(
                max(0, lx - pad_x),
                max(0, ly - pad_y),
                min(rgb.width - max(0, lx - pad_x), lw + pad_x * 2),
                min(rgb.height - max(0, ly - pad_y), lh + pad_y * 2),
            )
            painter.drawRoundedRect(rect_line, 3.0, 3.0)

        avg_lh = max(12, int(sum(lb[3] for lb in blk.line_boxes) / max(1, len(blk.line_boxes))))
        trans_text = (blk.translated or blk.text).strip()
        font, draw_rect = _pick_font_and_rect(
            trans_text,
            blk.w,
            blk.h,
            avg_lh,
            rgb.width,
            rgb.height,
            blk.x,
            blk.y,
        )

        # 2. 绘制整体柔和底板，保证段落阅读清晰
        bg_rect = draw_rect.adjusted(-2, -1, 2, 1)
        painter.setBrush(bg_color)
        painter.setPen(QPen(QColor(0, 0, 0, 22) if lum > 140 else QColor(255, 255, 255, 28), 1))
        painter.drawRoundedRect(bg_rect, 4.0, 4.0)

        # 3. 写入译文
        painter.setFont(font)
        painter.setPen(fg_color)
        opt = QTextOption(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        painter.drawText(draw_rect.adjusted(3, 1, -3, -1), trans_text, opt)

        rendered_rects.append(bg_rect)

    painter.end()
    pm.setDevicePixelRatio(dpr)
    return pm, rendered_rects


class _InPlaceWorker(QThread):
    finished_ok = Signal(list, str)  # blocks, provider_name
    failed = Signal(str)

    def __init__(
        self,
        image: Image.Image,
        ocr_engine: OcrEngine,
        translator: TranslatorEngine,
        cfg: AppConfig,
    ) -> None:
        super().__init__()
        self._image = image
        self._ocr = ocr_engine
        self._translator = translator
        self._cfg = cfg

    def run(self) -> None:
        try:
            merge = bool(self._cfg.ocr.get("merge_paragraphs", True))
            blocks = self._ocr.recognize(self._image, merge=merge)
            if not blocks:
                self.failed.emit("未识别到文字内容")
                return
            texts = [b.text for b in blocks]
            translated_list, used = self._translator.translate_batch(
                texts, self._cfg.translator, inplace=True
            )
            for blk, tr in zip(blocks, translated_list):
                blk.translated = tr
            self.finished_ok.emit(blocks, used)
        except Exception as exc:
            logger.exception("截图原位翻译任务失败")
            self.failed.emit(str(exc))


class _ImageCanvas(QWidget):
    block_clicked = Signal(int)
    right_clicked = Signal()

    def __init__(self, orig_pm: QPixmap, dpr: float, parent=None) -> None:
        super().__init__(parent)
        self._orig_pm = orig_pm
        self._trans_pm: QPixmap | None = None
        self._dpr = dpr
        self._show_original = False
        self._blocks: list[OcrBlock] = []
        self._rects_px: list[QRectF] = []
        self._hover_idx = -1
        self._status_text = "正在离线识字并翻译..."
        self._toast_text = ""

        logical_w = max(16, int(round(orig_pm.width() / dpr)))
        logical_h = max(16, int(round(orig_pm.height() / dpr)))
        self.setFixedSize(logical_w, logical_h)
        self.setMouseTracking(True)

    def set_result(self, trans_pm: QPixmap, blocks: list[OcrBlock], rects_px: list[QRectF]) -> None:
        self._trans_pm = trans_pm
        self._blocks = blocks
        self._rects_px = rects_px
        self._status_text = ""
        self.update()

    def set_error(self, message: str) -> None:
        self._status_text = message
        self.update()

    def set_show_original(self, show_orig: bool) -> None:
        self._show_original = show_orig
        self.update()

    def show_toast(self, text: str) -> None:
        self._toast_text = text
        self.update()
        QTimer.singleShot(1400, self._clear_toast)

    def _clear_toast(self) -> None:
        self._toast_text = ""
        self.update()

    def _hit_test(self, pos: QPoint) -> int:
        px_x = pos.x() * self._dpr
        px_y = pos.y() * self._dpr
        for idx, r in enumerate(self._rects_px):
            if r.contains(px_x, px_y):
                return idx
        return -1

    def mouseMoveEvent(self, event) -> None:
        idx = self._hit_test(event.position().toPoint())
        if idx != self._hover_idx:
            self._hover_idx = idx
            if idx >= 0:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                self.setToolTip("左键：朗读该段  |  右键或 Esc：关闭")
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
                self.setToolTip("右键或 Esc：关闭")
            self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.right_clicked.emit()
            return
        idx = self._hit_test(event.position().toPoint())
        if idx >= 0 and event.button() == Qt.MouseButton.LeftButton:
            self.block_clicked.emit(idx)
            return
        super().mousePressEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        pm = self._orig_pm if (self._show_original or self._trans_pm is None) else self._trans_pm
        painter.drawPixmap(0, 0, pm)

        # 悬停高亮框
        if 0 <= self._hover_idx < len(self._rects_px):
            r = self._rects_px[self._hover_idx]
            lr = QRectF(
                r.x() / self._dpr,
                r.y() / self._dpr,
                r.width() / self._dpr,
                r.height() / self._dpr,
            )
            painter.setPen(QPen(QColor("#3B82F6"), 1.6))
            painter.setBrush(QColor(59, 130, 246, 30))
            painter.drawRoundedRect(lr, 3.0, 3.0)

        # 加载或报错遮罩提示
        if self._status_text:
            painter.fillRect(self.rect(), QColor(15, 23, 42, 130))
            font = QFont("Microsoft YaHei UI", 10)
            painter.setFont(font)
            fm = QFontMetrics(font)
            tw = min(self.width() - 24, fm.horizontalAdvance(self._status_text) + 28)
            th = 34
            pill = QRectF(
                (self.width() - tw) / 2,
                (self.height() - th) / 2,
                tw,
                th,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(17, 24, 39, 230))
            painter.drawRoundedRect(pill, 8.0, 8.0)
            painter.setPen(QColor("#F9FAFB"))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._status_text)

        # 轻量 Toast
        if self._toast_text:
            font = QFont("Microsoft YaHei UI", 9)
            painter.setFont(font)
            fm = QFontMetrics(font)
            tw = fm.horizontalAdvance(self._toast_text) + 20
            th = 26
            pill = QRectF((self.width() - tw) / 2, 10, tw, th)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(17, 24, 39, 220))
            painter.drawRoundedRect(pill, 6.0, 6.0)
            painter.setPen(QColor("#F9FAFB"))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._toast_text)


class _InPlaceToolbar(QWidget):
    """独立悬浮控制条：贴在原位译图下方/上方并自动防超屏，绝不拽偏译图位置。"""

    drag_delta = Signal(QPoint)
    close_requested = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._drag_last: QPoint | None = None

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        self.bar = QFrame(self)
        self.bar.setStyleSheet(
            """
            QFrame {
                background-color: #1F2937;
                border: 1px solid #374151;
                border-radius: 8px;
            }
            QPushButton {
                background-color: transparent;
                color: #F3F4F6;
                border: none;
                border-radius: 5px;
                padding: 4px 8px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton:hover { background-color: #374151; }
            QPushButton:checked { background-color: #2563EB; color: #FFFFFF; }
            """
        )
        self.bar_lay = QHBoxLayout(self.bar)
        self.bar_lay.setContentsMargins(6, 4, 6, 4)
        self.bar_lay.setSpacing(3)
        root.addWidget(self.bar)

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.close_requested.emit)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close_requested.emit()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.close_requested.emit()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_last = event.globalPosition().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_last is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            delta = cur - self._drag_last
            self._drag_last = cur
            self.drag_delta.emit(delta)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_last = None
        super().mouseReleaseEvent(event)


class InPlaceViewer(QWidget):
    """原位贴图翻译浮窗，1:1 钉死在原始截屏位置，配套独立防超屏工具条。"""

    closed_signal = Signal(object)

    def __init__(
        self,
        image: Image.Image,
        screen_rect: QRect,
        dpr: float,
        ocr_engine: OcrEngine,
        translator: TranslatorEngine,
        tts_engine: TtsEngine,
        cfg: AppConfig,
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self._image = image
        self._dpr = dpr
        self._tts = tts_engine
        self._cfg = cfg
        self._blocks: list[OcrBlock] = []
        self._trans_pm: QPixmap | None = None
        self._show_original = False
        self._drag_last: QPoint | None = None

        orig_pm = pil_to_qpixmap(image, dpr=dpr)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 图片容器（带蓝色细边框表示原位贴图，严格贴合原始截图位置）
        img_frame = QFrame(self)
        img_frame.setStyleSheet(
            "QFrame { background: transparent; border: 2px solid #3B82F6; border-radius: 3px; }"
        )
        img_lay = QVBoxLayout(img_frame)
        img_lay.setContentsMargins(0, 0, 0, 0)

        self._canvas = _ImageCanvas(orig_pm, dpr=dpr, parent=img_frame)
        self._canvas.block_clicked.connect(self._on_block_clicked)
        self._canvas.right_clicked.connect(self.close)
        img_lay.addWidget(self._canvas)
        root.addWidget(img_frame)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.close)
        self.adjustSize()

        # 图片窗口严格 1:1 钉在原截图坐标上（减去 2px 边框宽度）
        self.move(screen_rect.x() - 2, screen_rect.y() - 2)

        # 独立悬浮控制条（仅工具条自身做边界防超屏，绝不拖拽图片位置）
        self._toolbar = _InPlaceToolbar()
        self._toolbar.drag_delta.connect(self._move_both_by)
        self._toolbar.close_requested.connect(self.close)

        bar = self._toolbar.bar
        bar_lay = self._toolbar.bar_lay

        self._btn_toggle = QPushButton("看原图", bar)
        self._btn_toggle.setCheckable(True)
        self._btn_toggle.clicked.connect(self._toggle_view)

        self._btn_speak_trans = QPushButton("🔊 读译文", bar)
        self._btn_speak_trans.clicked.connect(self._speak_all_translated)

        self._btn_speak_orig = QPushButton("读原文", bar)
        self._btn_speak_orig.clicked.connect(self._speak_all_original)

        self._btn_copy_text = QPushButton("复制字", bar)
        self._btn_copy_text.clicked.connect(self._copy_all_text)

        self._btn_copy_img = QPushButton("复制图", bar)
        self._btn_copy_img.clicked.connect(self._copy_translated_image)

        self._btn_save_img = QPushButton("💾 存图", bar)
        self._btn_save_img.setToolTip("将当前显示的原位译图保存为 PNG / JPG 文件")
        self._btn_save_img.clicked.connect(self._save_translated_image)

        self._btn_close = QPushButton("✕", bar)
        self._btn_close.setFixedWidth(26)
        self._btn_close.setToolTip("关闭（也可右键或按 Esc）")
        self._btn_close.clicked.connect(self.close)

        for w in (
            self._btn_toggle,
            self._btn_speak_trans,
            self._btn_speak_orig,
            self._btn_copy_text,
            self._btn_copy_img,
            self._btn_save_img,
            self._btn_close,
        ):
            bar_lay.addWidget(w)

        self._toolbar.adjustSize()
        self._position_toolbar()

        self._tts.state_changed.connect(self._on_tts_state)

        self._worker = _InPlaceWorker(image, ocr_engine, translator, cfg)
        self._worker.finished_ok.connect(self._on_worker_done)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._toolbar is not None:
            self._position_toolbar()
            self._toolbar.show()
            self._toolbar.raise_()

    def _position_toolbar(self) -> None:
        if self._toolbar is None:
            return
        self._toolbar.adjustSize()
        bw = self._toolbar.width()
        bh = self._toolbar.height()
        gap = 6
        margin = 6

        img_rect = self.frameGeometry()
        screen = QGuiApplication.screenAt(img_rect.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)

        # 水平方向优先与图片左对齐，超右边界时向左回退（仅移动工具条，不动图片）
        tx = max(avail.left() + margin, min(img_rect.left(), avail.right() - bw - margin))

        # 垂直方向优先放在图片下方，放不下则翻到图片上方
        ty = img_rect.bottom() + 1 + gap
        if ty + bh + margin > avail.bottom():
            ty = img_rect.top() - bh - gap
        ty = max(avail.top() + margin, min(ty, avail.bottom() - bh - margin))

        self._toolbar.move(tx, ty)

    def _move_both_by(self, delta: QPoint) -> None:
        self.move(self.pos() + delta)
        if self._toolbar is not None:
            self._toolbar.move(self._toolbar.pos() + delta)

    def _on_worker_done(self, blocks: list[OcrBlock], provider_name: str) -> None:
        self._blocks = blocks
        trans_pm, rects_px = render_inplace_pixmap(self._image, blocks, dpr=self._dpr)
        self._trans_pm = trans_pm
        self._canvas.set_result(trans_pm, blocks, rects_px)
        self._btn_toggle.setToolTip(f"切换原图/译文（当前翻译源：{provider_name}）")

    def _on_worker_failed(self, err: str) -> None:
        self._canvas.set_error(err[:80])

    def _toggle_view(self, checked: bool) -> None:
        self._show_original = checked
        self._btn_toggle.setText("看译文" if checked else "看原图")
        self._canvas.set_show_original(checked)

    def _on_tts_state(self, speaking: bool) -> None:
        self._btn_speak_trans.setText("⏹ 停止" if speaking else "🔊 读译文")

    def _speak_all_translated(self) -> None:
        if self._tts.is_speaking:
            self._tts.stop()
            return
        text = "\n".join(b.translated for b in self._blocks if b.translated.strip())
        if text:
            self._tts.speak(text, self._cfg.tts)
        else:
            self._canvas.show_toast("暂无译文可朗读")

    def _speak_all_original(self) -> None:
        if self._tts.is_speaking:
            self._tts.stop()
            return
        text = "\n".join(b.text for b in self._blocks if b.text.strip())
        if text:
            self._tts.speak(text, self._cfg.tts)

    def _on_block_clicked(self, idx: int) -> None:
        if 0 <= idx < len(self._blocks):
            blk = self._blocks[idx]
            text = blk.text if self._show_original else (blk.translated or blk.text)
            if text:
                self._tts.speak(text, self._cfg.tts)
                self._canvas.show_toast("正在朗读该段...")

    def _on_block_right_clicked(self, idx: int) -> None:
        if 0 <= idx < len(self._blocks):
            blk = self._blocks[idx]
            text = blk.text if self._show_original else (blk.translated or blk.text)
            if text:
                QGuiApplication.clipboard().setText(text)
                self._canvas.show_toast("已复制该段")

    def _copy_all_text(self) -> None:
        text = "\n".join(
            (b.text if self._show_original else (b.translated or b.text))
            for b in self._blocks
        ).strip()
        if text:
            QGuiApplication.clipboard().setText(text)
            self._canvas.show_toast("已复制全部文字")

    def _copy_translated_image(self) -> None:
        pm = self._trans_pm or pil_to_qpixmap(self._image, dpr=self._dpr)
        QGuiApplication.clipboard().setPixmap(pm)
        self._canvas.show_toast("已复制译文图片到剪贴板")

    def _save_translated_image(self) -> None:
        pm = (
            pil_to_qpixmap(self._image, dpr=self._dpr)
            if self._show_original or self._trans_pm is None
            else self._trans_pm
        )
        custom_dir = (self._cfg.screenshot.get("save_dir") or "").strip()
        base_dir = Path(custom_dir) if custom_dir else SCREENSHOTS_DIR
        ensure_dirs()
        base_dir.mkdir(parents=True, exist_ok=True)
        default_name = base_dir / f"SnapRead_译图_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "保存译文图片",
            str(default_name),
            "PNG 图片 (*.png);;JPEG 图片 (*.jpg *.jpeg)",
        )
        if chosen:
            if pm.save(chosen):
                self._canvas.show_toast(f"已保存：{Path(chosen).name}")
            else:
                self._canvas.show_toast("保存图片失败")

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.close()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_last = event.globalPosition().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_last is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            delta = cur - self._drag_last
            self._drag_last = cur
            self._move_both_by(delta)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_last = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:
        if self._toolbar is not None:
            tb = self._toolbar
            self._toolbar = None
            try:
                tb.close()
            except Exception:
                pass
        try:
            self._tts.state_changed.disconnect(self._on_tts_state)
        except Exception:
            pass
        if self._worker.isRunning():
            try:
                self._worker.finished_ok.disconnect()
                self._worker.failed.disconnect()
            except Exception:
                pass
            _DETACHED_WORKERS.add(self._worker)
            w = self._worker
            w.finished.connect(lambda: _DETACHED_WORKERS.discard(w))
        self.closed_signal.emit(self)
        super().closeEvent(event)
