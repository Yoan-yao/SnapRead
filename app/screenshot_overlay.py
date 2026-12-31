"""微信风格全屏截图与标注遮罩：支持框选、矩形、箭头、马赛克、撤销、复制、原位翻译、提取文字、直接朗读。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QWidget

from .screen_recorder import compute_physical_capture_rect
from .theme import build_bar_decor_widget, build_floating_bar_qss, get_theme


def qpixmap_to_pil(pm: QPixmap) -> Image.Image:
    qimg = pm.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = qimg.width(), qimg.height()
    ptr = qimg.constBits()
    raw = bytes(ptr[: qimg.sizeInBytes()])
    return Image.frombytes("RGBA", (w, h), raw, "raw", "RGBA").convert("RGB")


@dataclass
class AnnotationItem:
    kind: Literal["rect", "arrow", "mosaic"]
    start: QPoint = field(default_factory=QPoint)
    end: QPoint = field(default_factory=QPoint)
    points: list[QPoint] = field(default_factory=list)
    color: QColor = field(default_factory=lambda: QColor("#EF4444"))
    width: int = 3


class ScreenshotOverlay(QWidget):
    """锁定鼠标所在屏幕的全屏截图遮罩，原生高 DPI 像素 1:1 渲染。"""

    action_copy = Signal(QPixmap)
    action_save = Signal(QPixmap)
    action_inplace_translate = Signal(object, QRect, float)  # PIL.Image, global QRect, dpr
    action_ocr_extract = Signal(object, QRect)  # PIL.Image, global QRect
    action_ocr_speak = Signal(object)  # PIL.Image
    action_record = Signal(QRect, dict)  # global QRect, physical mss rect
    cancelled = Signal()

    HANDLE_SIZE = 8

    def __init__(self, theme_id: str = "default") -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._theme = get_theme(theme_id)

        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        self._screen_geom: QRect = screen.geometry()
        self._orig_pm: QPixmap = screen.grabWindow(0)
        self._dpr: float = float(self._orig_pm.devicePixelRatio() or 1.0)

        # 预先生成一张全图马赛克缓存，涂抹马赛克时直接拷贝像素块，流畅无卡顿
        self._mosaic_pm: QPixmap = self._build_mosaic_pixmap(self._orig_pm, block_px=12)

        self.setGeometry(self._screen_geom)
        self.setCursor(Qt.CursorShape.CrossCursor)

        self._sel = QRect()
        self._mode: str = "idle"  # idle | selecting | moving | resizing | drawing
        self._resize_handle: str = ""
        self._drag_origin = QPoint()
        self._sel_origin = QRect()

        self._tool: str = ""  # "" | rect | arrow | mosaic
        self._annotations: list[AnnotationItem] = []
        self._active_item: AnnotationItem | None = None

        self._toolbar = self._create_toolbar()
        self._toolbar.hide()

    @staticmethod
    def _build_mosaic_pixmap(src: QPixmap, block_px: int = 12) -> QPixmap:
        w = max(1, src.width())
        h = max(1, src.height())
        small_w = max(1, w // block_px)
        small_h = max(1, h // block_px)
        tiny = src.scaled(
            small_w,
            small_h,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
        mosaic = tiny.scaled(
            w,
            h,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
        mosaic.setDevicePixelRatio(src.devicePixelRatio())
        return mosaic

    def _create_toolbar(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("floatingBar")
        bar.setStyleSheet(build_floating_bar_qss(self._theme, ghost_buttons=True, btn_padding="5px 9px"))
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)

        decor = build_bar_decor_widget(self._theme, bar)
        if decor is not None:
            lay.addWidget(decor)

        self._btn_rect = QPushButton("□ 矩形", bar)
        self._btn_rect.setCheckable(True)
        self._btn_rect.setToolTip("矩形标注（快捷键 1）")
        self._btn_rect.clicked.connect(lambda: self._select_tool("rect"))

        self._btn_arrow = QPushButton("↗ 箭头", bar)
        self._btn_arrow.setCheckable(True)
        self._btn_arrow.setToolTip("箭头标注（快捷键 2）")
        self._btn_arrow.clicked.connect(lambda: self._select_tool("arrow"))

        self._btn_mosaic = QPushButton("▦ 马赛克", bar)
        self._btn_mosaic.setCheckable(True)
        self._btn_mosaic.setToolTip("马赛克涂抹（快捷键 3）")
        self._btn_mosaic.clicked.connect(lambda: self._select_tool("mosaic"))

        self._btn_undo = QPushButton("↩ 撤销", bar)
        self._btn_undo.setToolTip("撤销上一步标注（快捷键 Z / Ctrl+Z）")
        self._btn_undo.clicked.connect(self._undo_annotation)

        sep = QFrame(bar)
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setFixedWidth(1)
        sep.setStyleSheet(f"background-color: {self._theme.bar_sep};")

        self._btn_translate = QPushButton("译 原位翻译", bar)
        self._btn_translate.setObjectName("btnTranslate")
        self._btn_translate.setToolTip("原位翻译选区文字（快捷键 T）")
        self._btn_translate.clicked.connect(self._do_inplace_translate)

        self._btn_extract = QPushButton("文 提取文字", bar)
        self._btn_extract.setToolTip("直接提取选区文字并复制到剪贴板（快捷键 E）")
        self._btn_extract.clicked.connect(self._do_ocr_extract)

        self._btn_speak = QPushButton("🔊 识字朗读", bar)
        self._btn_speak.setToolTip("识别选区文字并朗读（快捷键 V）")
        self._btn_speak.clicked.connect(self._do_ocr_speak)

        self._btn_record = QPushButton("⏺ 录屏", bar)
        self._btn_record.setObjectName("btnRecord")
        self._btn_record.setToolTip("只录制当前框选区域，支持 MP4 / GIF（快捷键 R）")
        self._btn_record.clicked.connect(self._do_record)

        self._btn_save = QPushButton("💾 保存", bar)
        self._btn_save.setToolTip("保存截图到本地文件（快捷键 S / Ctrl+S）")
        self._btn_save.clicked.connect(self._do_save)

        self._btn_copy = QPushButton("✓ 复制", bar)
        self._btn_copy.setObjectName("btnCopy")
        self._btn_copy.setToolTip("复制截图到剪贴板（快捷键 C / Enter 或双击选区）")
        self._btn_copy.clicked.connect(self._do_copy)

        self._btn_cancel = QPushButton("✕", bar)
        self._btn_cancel.setFixedWidth(28)
        self._btn_cancel.setToolTip("取消截图（快捷键 Esc 或右键）")
        self._btn_cancel.clicked.connect(self._do_cancel)

        for w in (
            self._btn_rect,
            self._btn_arrow,
            self._btn_mosaic,
            self._btn_undo,
            sep,
            self._btn_translate,
            self._btn_extract,
            self._btn_speak,
            self._btn_record,
            self._btn_save,
            self._btn_copy,
            self._btn_cancel,
        ):
            if isinstance(w, QPushButton):
                w.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            lay.addWidget(w)

        bar.adjustSize()
        return bar

    def _select_tool(self, tool_name: str) -> None:
        if self._tool == tool_name:
            self._tool = ""
        else:
            self._tool = tool_name
        self._btn_rect.setChecked(self._tool == "rect")
        self._btn_arrow.setChecked(self._tool == "arrow")
        self._btn_mosaic.setChecked(self._tool == "mosaic")
        self.setCursor(
            Qt.CursorShape.CrossCursor if self._tool else Qt.CursorShape.ArrowCursor
        )

    def _undo_annotation(self) -> None:
        if self._annotations:
            self._annotations.pop()
            self.update()

    def _position_toolbar(self) -> None:
        if self._sel.width() < 8 or self._sel.height() < 8:
            self._toolbar.hide()
            return
        self._toolbar.adjustSize()
        bw = self._toolbar.width()
        bh = self._toolbar.height()
        margin = 8

        x = self._sel.right() - bw + 1
        x = max(margin, min(x, self.width() - bw - margin))

        y = self._sel.bottom() + margin
        if y + bh + margin > self.height():
            y = self._sel.top() - bh - margin
        if y < margin:
            y = self._sel.bottom() - bh - margin

        self._toolbar.move(x, y)
        self._toolbar.show()
        self._toolbar.raise_()

    def _handle_rects(self) -> dict[str, QRect]:
        if self._sel.isNull():
            return {}
        s = self.HANDLE_SIZE
        hs = s // 2
        r = self._sel
        cx = r.center().x()
        cy = r.center().y()
        return {
            "tl": QRect(r.left() - hs, r.top() - hs, s, s),
            "tr": QRect(r.right() - hs, r.top() - hs, s, s),
            "bl": QRect(r.left() - hs, r.bottom() - hs, s, s),
            "br": QRect(r.right() - hs, r.bottom() - hs, s, s),
            "t": QRect(cx - hs, r.top() - hs, s, s),
            "b": QRect(cx - hs, r.bottom() - hs, s, s),
            "l": QRect(r.left() - hs, cy - hs, s, s),
            "r": QRect(r.right() - hs, cy - hs, s, s),
        }

    def _hit_handle(self, pt: QPoint) -> str:
        for name, rect in self._handle_rects().items():
            if rect.adjusted(-3, -3, 3, 3).contains(pt):
                return name
        return ""

    def _cursor_for_handle(self, handle: str) -> Qt.CursorShape:
        if handle in ("tl", "br"):
            return Qt.CursorShape.SizeFDiagCursor
        if handle in ("tr", "bl"):
            return Qt.CursorShape.SizeBDiagCursor
        if handle in ("t", "b"):
            return Qt.CursorShape.SizeVerCursor
        if handle in ("l", "r"):
            return Qt.CursorShape.SizeHorCursor
        return Qt.CursorShape.ArrowCursor

    def _clamp_to_sel(self, pt: QPoint) -> QPoint:
        return QPoint(
            max(self._sel.left(), min(pt.x(), self._sel.right())),
            max(self._sel.top(), min(pt.y(), self._sel.bottom())),
        )

    def _draw_annotations(self, painter: QPainter, offset: QPoint = QPoint(0, 0)) -> None:
        items = list(self._annotations)
        if self._active_item is not None:
            items.append(self._active_item)

        for item in items:
            if item.kind == "mosaic":
                if not item.points:
                    continue
                brush_r = 11
                for pt in item.points:
                    dst = QRect(
                        pt.x() - brush_r - offset.x(),
                        pt.y() - brush_r - offset.y(),
                        brush_r * 2,
                        brush_r * 2,
                    )
                    src = QRect(
                        int(round((pt.x() - brush_r) * self._dpr)),
                        int(round((pt.y() - brush_r) * self._dpr)),
                        int(round(brush_r * 2 * self._dpr)),
                        int(round(brush_r * 2 * self._dpr)),
                    )
                    painter.drawPixmap(dst, self._mosaic_pm, src)
            elif item.kind == "rect":
                r = QRect(item.start - offset, item.end - offset).normalized()
                painter.setPen(QPen(item.color, item.width))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(r)
            elif item.kind == "arrow":
                p1 = QPointF(item.start - offset)
                p2 = QPointF(item.end - offset)
                dx = p2.x() - p1.x()
                dy = p2.y() - p1.y()
                dist = math.hypot(dx, dy)
                if dist < 2:
                    continue
                angle = math.atan2(dy, dx)
                head_len = min(18.0, max(10.0, dist * 0.35))
                head_ang = math.radians(28)
                wing1 = QPointF(
                    p2.x() - head_len * math.cos(angle - head_ang),
                    p2.y() - head_len * math.sin(angle - head_ang),
                )
                wing2 = QPointF(
                    p2.x() - head_len * math.cos(angle + head_ang),
                    p2.y() - head_len * math.sin(angle + head_ang),
                )
                line_end = QPointF(
                    p2.x() - (head_len * 0.65) * math.cos(angle),
                    p2.y() - (head_len * 0.65) * math.sin(angle),
                )
                painter.setPen(
                    QPen(item.color, item.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                )
                painter.drawLine(p1, line_end)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(item.color)
                painter.drawPolygon(QPolygonF([p2, wing1, wing2]))

    def _render_cropped_pixmap(self, include_annotations: bool = True) -> QPixmap:
        sel = self._sel.normalized()
        px_rect = QRect(
            int(round(sel.x() * self._dpr)),
            int(round(sel.y() * self._dpr)),
            max(1, int(round(sel.width() * self._dpr))),
            max(1, int(round(sel.height() * self._dpr))),
        )
        cropped = self._orig_pm.copy(px_rect)
        cropped.setDevicePixelRatio(self._dpr)

        if include_annotations and self._annotations:
            painter = QPainter(cropped)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            self._draw_annotations(painter, offset=sel.topLeft())
            painter.end()

        return cropped

    def _do_copy(self) -> None:
        if self._sel.width() < 4 or self._sel.height() < 4:
            self._do_cancel()
            return
        pm = self._render_cropped_pixmap(include_annotations=True)
        self.hide()
        self.action_copy.emit(pm)
        self.close()

    def _do_save(self) -> None:
        if self._sel.width() < 4 or self._sel.height() < 4:
            self._do_cancel()
            return
        pm = self._render_cropped_pixmap(include_annotations=True)
        self.hide()
        self.action_save.emit(pm)
        self.close()

    def _do_inplace_translate(self) -> None:
        if self._sel.width() < 8 or self._sel.height() < 8:
            return
        # OCR 识别用干净原图（不被标注挡住文字）
        pm = self._render_cropped_pixmap(include_annotations=False)
        pil_img = qpixmap_to_pil(pm)
        global_rect = QRect(self._screen_geom.topLeft() + self._sel.topLeft(), self._sel.size())
        self.hide()
        self.action_inplace_translate.emit(pil_img, global_rect, self._dpr)
        self.close()

    def _do_ocr_extract(self) -> None:
        if self._sel.width() < 8 or self._sel.height() < 8:
            return
        pm = self._render_cropped_pixmap(include_annotations=False)
        pil_img = qpixmap_to_pil(pm)
        global_rect = QRect(self._screen_geom.topLeft() + self._sel.topLeft(), self._sel.size())
        self.hide()
        self.action_ocr_extract.emit(pil_img, global_rect)
        self.close()

    def _do_ocr_speak(self) -> None:
        if self._sel.width() < 8 or self._sel.height() < 8:
            return
        pm = self._render_cropped_pixmap(include_annotations=False)
        pil_img = qpixmap_to_pil(pm)
        self.hide()
        self.action_ocr_speak.emit(pil_img)
        self.close()

    def _do_record(self) -> None:
        sel = self._sel.normalized()
        if sel.width() < 16 or sel.height() < 16:
            return
        global_rect = QRect(self._screen_geom.topLeft() + sel.topLeft(), sel.size())
        phys_rect = compute_physical_capture_rect(self._screen_geom, sel, self._dpr)
        self.hide()
        self.action_record.emit(global_rect, phys_rect)
        self.close()

    def _do_cancel(self) -> None:
        self.hide()
        self.cancelled.emit()
        self.close()

    def mousePressEvent(self, event) -> None:
        pos = event.position().toPoint()
        if event.button() == Qt.MouseButton.RightButton:
            if self._tool:
                self._select_tool(self._tool)
                return
            self._do_cancel()
            return

        if event.button() != Qt.MouseButton.LeftButton:
            return

        if self._sel.isNull():
            self._mode = "selecting"
            self._drag_origin = pos
            self._sel = QRect(pos, pos)
            self._toolbar.hide()
            self.update()
            return

        if self._tool and self._sel.contains(pos):
            self._mode = "drawing"
            clamped = self._clamp_to_sel(pos)
            if self._tool == "mosaic":
                self._active_item = AnnotationItem(kind="mosaic", points=[clamped])
            else:
                self._active_item = AnnotationItem(
                    kind=self._tool,  # type: ignore[arg-type]
                    start=clamped,
                    end=clamped,
                )
            self.update()
            return

        handle = self._hit_handle(pos)
        if handle:
            self._mode = "resizing"
            self._resize_handle = handle
            self._drag_origin = pos
            self._sel_origin = QRect(self._sel)
            self._toolbar.hide()
            return

        if self._sel.contains(pos):
            self._mode = "moving"
            self._drag_origin = pos
            self._sel_origin = QRect(self._sel)
            self._toolbar.hide()
            return

        # 点击选区外部重新框选
        self._annotations.clear()
        self._tool = ""
        self._btn_rect.setChecked(False)
        self._btn_arrow.setChecked(False)
        self._btn_mosaic.setChecked(False)
        self._mode = "selecting"
        self._drag_origin = pos
        self._sel = QRect(pos, pos)
        self._toolbar.hide()
        self.update()

    def mouseMoveEvent(self, event) -> None:
        pos = event.position().toPoint()

        if self._mode == "selecting":
            self._sel = QRect(self._drag_origin, pos).normalized()
            self.update()
            return

        if self._mode == "moving":
            delta = pos - self._drag_origin
            r = QRect(self._sel_origin)
            r.translate(delta)
            if r.left() < 0:
                r.moveLeft(0)
            if r.top() < 0:
                r.moveTop(0)
            if r.right() > self.width() - 1:
                r.moveRight(self.width() - 1)
            if r.bottom() > self.height() - 1:
                r.moveBottom(self.height() - 1)
            self._sel = r
            self.update()
            return

        if self._mode == "resizing":
            r = QRect(self._sel_origin)
            if "l" in self._resize_handle:
                r.setLeft(pos.x())
            if "r" in self._resize_handle:
                r.setRight(pos.x())
            if "t" in self._resize_handle:
                r.setTop(pos.y())
            if "b" in self._resize_handle:
                r.setBottom(pos.y())
            self._sel = r.normalized().intersected(self.rect())
            self.update()
            return

        if self._mode == "drawing" and self._active_item is not None:
            clamped = self._clamp_to_sel(pos)
            if self._active_item.kind == "mosaic":
                if not self._active_item.points or (
                    (clamped - self._active_item.points[-1]).manhattanLength() >= 6
                ):
                    self._active_item.points.append(clamped)
            else:
                self._active_item.end = clamped
            self.update()
            return

        # 空闲悬停光标样式
        if not self._sel.isNull():
            if self._tool and self._sel.contains(pos):
                self.setCursor(Qt.CursorShape.CrossCursor)
                return
            h = self._hit_handle(pos)
            if h:
                self.setCursor(self._cursor_for_handle(h))
                return
            if self._sel.contains(pos):
                self.setCursor(Qt.CursorShape.SizeAllCursor)
                return
        self.setCursor(Qt.CursorShape.CrossCursor)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return

        if self._mode == "drawing" and self._active_item is not None:
            self._annotations.append(self._active_item)
            self._active_item = None
            self._mode = "idle"
            self.update()
            return

        self._mode = "idle"
        if self._sel.width() >= 8 and self._sel.height() >= 8:
            self._position_toolbar()
            self.setFocus(Qt.FocusReason.MouseFocusReason)
        else:
            self._sel = QRect()
            self._toolbar.hide()
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def mouseDoubleClickEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and not self._tool
            and self._sel.contains(event.position().toPoint())
        ):
            self._do_copy()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier

        if key == Qt.Key.Key_Escape:
            self._do_cancel()
            return

        has_sel = (
            self._mode == "idle"
            and self._sel.width() >= 8
            and self._sel.height() >= 8
        )
        if not has_sel:
            super().keyPressEvent(event)
            return

        is_ctrl = mods == Qt.KeyboardModifier.ControlModifier
        is_plain = mods == Qt.KeyboardModifier.NoModifier

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and is_plain:
            self._do_copy()
            return
        if key == Qt.Key.Key_C and (is_plain or is_ctrl):
            self._do_copy()
            return
        if key == Qt.Key.Key_S and (is_plain or is_ctrl):
            self._do_save()
            return
        if key == Qt.Key.Key_Z and (is_plain or is_ctrl):
            self._undo_annotation()
            return

        if is_plain:
            if key == Qt.Key.Key_T:
                self._do_inplace_translate()
                return
            if key == Qt.Key.Key_E:
                self._do_ocr_extract()
                return
            if key == Qt.Key.Key_V:
                self._do_ocr_speak()
                return
            if key == Qt.Key.Key_R:
                self._do_record()
                return
            if key == Qt.Key.Key_1:
                self._select_tool("rect")
                return
            if key == Qt.Key.Key_2:
                self._select_tool("arrow")
                return
            if key == Qt.Key.Key_3:
                self._select_tool("mosaic")
                return

        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 1. 绘制原屏幕底图
        painter.drawPixmap(0, 0, self._orig_pm)

        # 2. 绘制半透明暗色遮罩（挖空选区）
        pr, pg, pb, pa = self._theme.pill_bg_rgba
        if self._sel.isNull():
            painter.fillRect(self.rect(), QColor(0, 0, 0, 115))
            # 顶部操作提示条
            tip = "拖动鼠标框选区域  |  Esc 或右键取消"
            font = QFont("Microsoft YaHei UI", 10)
            painter.setFont(font)
            tw = painter.fontMetrics().horizontalAdvance(tip) + 28
            pill = QRectF((self.width() - tw) / 2, 18, tw, 32)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(pr, pg, pb, pa))
            painter.drawRoundedRect(pill, float(self._theme.bar_radius), float(self._theme.bar_radius))
            painter.setPen(QColor(self._theme.pill_text))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, tip)
            return

        overlay_path = QPainterPath()
        overlay_path.addRect(QRectF(self.rect()))
        overlay_path.addRect(QRectF(self._sel))
        overlay_path.setFillRule(Qt.FillRule.OddEvenFill)
        painter.fillPath(overlay_path, QColor(0, 0, 0, 115))

        # 3. 选区内裁剪绘制标注
        painter.save()
        painter.setClipRect(self._sel)
        self._draw_annotations(painter)
        painter.restore()

        # 4. 选区高亮边框与 8 个拖拽手柄
        painter.setPen(QPen(QColor(self._theme.sel_border), 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(self._sel)

        painter.setPen(QPen(QColor(self._theme.sel_handle_border), 1.2))
        painter.setBrush(QColor(self._theme.sel_handle_fill))
        for rect in self._handle_rects().values():
            painter.drawRect(rect)

        # 5. 左上角像素尺寸徽标
        pw = int(round(self._sel.width() * self._dpr))
        ph = int(round(self._sel.height() * self._dpr))
        badge = f"{pw} × {ph}"
        font = QFont("Microsoft YaHei UI", 9)
        painter.setFont(font)
        bw = painter.fontMetrics().horizontalAdvance(badge) + 14
        bh = 22
        bx = self._sel.left()
        by = self._sel.top() - bh - 6
        if by < 4:
            by = self._sel.top() + 6
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(pr, pg, pb, pa))
        painter.drawRoundedRect(QRectF(bx, by, bw, bh), 5.0, 5.0)
        painter.setPen(QColor(self._theme.pill_text))
        painter.drawText(QRectF(bx, by, bw, bh), Qt.AlignmentFlag.AlignCenter, badge)

        # 6. 框选完成后的顶部单键快捷键提示条（若不与选区或悬浮条重叠则显示）
        if self._mode == "idle" and self._sel.width() >= 8 and self._sel.height() >= 8:
            hint = "T 翻译  ·  E 提取文字  ·  V 朗读  ·  R 录屏  ·  S 保存  ·  C 复制  ·  1/2/3 标注  ·  Z 撤销"
            hint_font = QFont("Microsoft YaHei UI", 9)
            painter.setFont(hint_font)
            hw = painter.fontMetrics().horizontalAdvance(hint) + 26
            hh = 28
            hx = int((self.width() - hw) / 2)
            hy = 14
            pill_rect = QRect(hx, hy, hw, hh)
            badge_rect = QRect(bx, by, bw, bh)
            overlaps_sel = pill_rect.intersects(self._sel.adjusted(-8, -8, 8, 8))
            overlaps_badge = pill_rect.intersects(badge_rect.adjusted(-4, -4, 4, 4))
            overlaps_bar = self._toolbar.isVisible() and pill_rect.intersects(
                self._toolbar.geometry().adjusted(-8, -8, 8, 8)
            )
            if not (overlaps_sel or overlaps_badge or overlaps_bar):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(pr, pg, pb, pa))
                painter.drawRoundedRect(
                    QRectF(pill_rect), float(self._theme.bar_radius), float(self._theme.bar_radius)
                )
                painter.setPen(QColor(self._theme.pill_text))
                painter.drawText(QRectF(pill_rect), Qt.AlignmentFlag.AlignCenter, hint)
