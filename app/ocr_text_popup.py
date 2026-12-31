"""截图直接提取文字浮窗：OCR 识别后自动复制全文到剪贴板，同时支持微调编辑、局部划选复制、朗读与转翻译。"""

from __future__ import annotations

import logging
import threading

from PIL import Image
from PySide6.QtCore import QEvent, QPoint, QRect, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .config import AppConfig
from .ocr_engine import OcrEngine
from .sfx import play_sfx
from .theme import build_bar_decor_widget, build_popup_bubble_qss, get_theme
from .tts_engine import TtsEngine

logger = logging.getLogger(__name__)
_DETACHED_WORKERS: set[QThread] = set()


class _OcrExtractWorker(QThread):
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, image: Image.Image, ocr_engine: OcrEngine, merge: bool) -> None:
        super().__init__()
        self._image = image
        self._ocr = ocr_engine
        self._merge = merge
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            blocks = self._ocr.recognize(self._image, merge=self._merge)
            if self._cancel_event.is_set():
                return
            text = self._ocr.join_all_text(blocks).strip()
            if not text:
                self.failed.emit("截图区域未识别到文字")
                return
            self.done.emit(text)
        except Exception as exc:
            if not self._cancel_event.is_set():
                logger.exception("截图提取文字失败")
                self.failed.emit(str(exc))


class OcrTextPopup(QWidget):
    """提取文字轻量浮窗：识别完成自动复制到剪贴板，点空白处自动关闭（可钉住）。"""

    translate_requested = Signal(str)
    background_copied = Signal(str)

    def __init__(
        self,
        ocr_engine: OcrEngine,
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

        self._ocr = ocr_engine
        self._tts = tts_engine
        self._cfg = cfg
        self._has_text = False
        self._loading = False
        self._pinned = False
        self._speaking_here = False
        self._suppress_text_changed = False
        self._last_copied_text = ""
        self._is_dirty = False
        self._banner_mode = "hidden"  # hidden | copied | copied_partial | dirty
        self._drag_offset: QPoint | None = None
        self._worker: _OcrExtractWorker | None = None

        self._build_ui()
        self._tts.state_changed.connect(self._on_tts_state)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)

        card = QFrame(self)
        card.setObjectName("card")
        self._card = card
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        # 顶栏（主题装饰 + 标题 + 钉住/关闭）
        self._top_lay = QHBoxLayout()
        self._top_lay.setSpacing(4)
        self._decor_widget: QWidget | None = None

        self._title_lbl = QLabel("提取文字", card)
        self._title_lbl.setObjectName("origLbl")
        self._top_lay.addWidget(self._title_lbl, 1)

        self._btn_pin = QPushButton("钉住", card)
        self._btn_pin.setCheckable(True)
        self._btn_pin.clicked.connect(self._toggle_pin)
        self._top_lay.addWidget(self._btn_pin)

        btn_close = QPushButton("✕", card)
        btn_close.setFixedWidth(26)
        btn_close.setToolTip("关闭（Esc）")
        btn_close.clicked.connect(self._close_and_cancel)
        self._top_lay.addWidget(btn_close)
        lay.addLayout(self._top_lay)

        # 醒目的剪贴板状态横幅（识别完直接提示可 Ctrl+V 粘贴；修改后提示点“复制全文”）
        self._banner_lbl = QLabel("", card)
        self._banner_lbl.setObjectName("copyBanner")
        self._banner_lbl.setWordWrap(True)
        self._banner_lbl.hide()
        lay.addWidget(self._banner_lbl)

        # 可编辑文本区（识别完成后可直接 Ctrl+V 粘贴全文，也可在此局部划选或微调）
        self._text_edit = QTextEdit(card)
        self._text_edit.setAcceptRichText(False)
        self._text_edit.document().setDocumentMargin(2)
        self._text_edit.setFixedHeight(64)
        self._text_edit.textChanged.connect(self._on_text_edited)
        self._text_edit.selectionChanged.connect(self._on_selection_changed)
        lay.addWidget(self._text_edit)

        # 底部操作条
        bottom = QHBoxLayout()
        bottom.setSpacing(5)

        self._btn_copy = QPushButton("复制全文", card)
        self._btn_copy.setProperty("accent", False)
        self._btn_copy.setToolTip("默认已自动复制；修改文字或划选局部后可点此更新剪贴板")
        self._btn_copy.clicked.connect(self._copy_text)
        bottom.addWidget(self._btn_copy)

        self._btn_speak = QPushButton("🔊 朗读", card)
        self._btn_speak.setToolTip("朗读全部或已选中的文字")
        self._btn_speak.clicked.connect(self._speak_text)
        bottom.addWidget(self._btn_speak)

        self._btn_translate = QPushButton("译 翻译", card)
        self._btn_translate.setToolTip("将提取的文字发送到翻译气泡")
        self._btn_translate.clicked.connect(self._translate_text)
        bottom.addWidget(self._btn_translate)

        bottom.addStretch(1)
        self._status_lbl = QLabel("", card)
        self._status_lbl.setObjectName("engineLbl")
        bottom.addWidget(self._status_lbl)

        lay.addLayout(bottom)
        root.addWidget(card)
        self.setFixedWidth(460)
        self.apply_theme()

    def apply_theme(self) -> None:
        theme = get_theme(self._cfg.theme_id)
        extra_qss = f"""
            QLabel#copyBanner {{
                border-radius: 6px;
                padding: 5px 10px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                font-weight: 600;
            }}
            QLabel#copyBanner[state="copied"] {{
                background-color: #ECFDF5;
                color: #047857;
                border: 1px solid #A7F3D0;
            }}
            QLabel#copyBanner[state="dirty"] {{
                background-color: #FFFBEB;
                color: #B45309;
                border: 1px solid #FDE68A;
            }}
            QPushButton[accent="true"] {{
                background-color: {theme.bubble_accent_bg};
                color: {theme.bubble_accent_text};
                font-weight: 600;
            }}
            QPushButton[accent="true"]:hover {{
                background-color: {theme.bar_accent_hover};
                color: {theme.bubble_accent_text};
            }}
        """
        self._card.setStyleSheet(build_popup_bubble_qss(theme) + extra_qss)
        if self._decor_widget is not None:
            self._top_lay.removeWidget(self._decor_widget)
            self._decor_widget.deleteLater()
            self._decor_widget = None
        decor = build_bar_decor_widget(theme, self._card)
        if decor is not None:
            self._top_lay.insertWidget(0, decor)
            self._decor_widget = decor
        self._refresh_banner_and_copy_btn()

    def show_for_image(self, image: Image.Image, anchor_rect: QRect) -> None:
        self._detach_current_worker(cancel=True)

        self._has_text = False
        self._loading = True
        self._last_copied_text = ""
        self._is_dirty = False
        self._banner_mode = "hidden"
        self._title_lbl.setText("提取文字")
        self._set_plain_text_silently("正在本地识别文字...")
        self._text_edit.setReadOnly(True)
        self._status_lbl.setText("本地离线 OCR")
        self._refresh_banner_and_copy_btn()
        self._set_action_buttons_enabled(False)
        self._sync_text_height(clamp=False)

        self.adjustSize()
        self._position_near_rect(anchor_rect)
        self.show()
        self.raise_()
        self.activateWindow()

        merge = bool(self._cfg.ocr.get("merge_paragraphs", True))
        worker = _OcrExtractWorker(image, self._ocr, merge=merge)
        worker.done.connect(self._on_done)
        worker.failed.connect(self._on_failed)
        self._worker = worker
        worker.start()

    def cleanup(self) -> None:
        self._detach_current_worker(cancel=True)
        self.hide()

    def _set_action_buttons_enabled(self, enabled: bool) -> None:
        self._btn_copy.setEnabled(enabled)
        self._btn_speak.setEnabled(enabled)
        self._btn_translate.setEnabled(enabled)

    def _detach_current_worker(self, *, cancel: bool) -> None:
        w = self._worker
        self._worker = None
        if w is not None and w.isRunning():
            if cancel:
                w.cancel()
            for sig in (w.done, w.failed):
                try:
                    sig.disconnect()
                except Exception:
                    pass
            _DETACHED_WORKERS.add(w)
            w.finished.connect(lambda worker=w: _DETACHED_WORKERS.discard(worker))

    def _position_near_rect(self, anchor_rect: QRect) -> None:
        screen = (
            QGuiApplication.screenAt(anchor_rect.center())
            or QGuiApplication.primaryScreen()
        )
        avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
        gap = 8
        margin = 10

        x = anchor_rect.left()
        if x + self.width() > avail.right() - margin:
            x = avail.right() - self.width() - margin
        x = max(avail.left() + margin, x)

        y = anchor_rect.bottom() + gap
        if y + self.height() > avail.bottom() - margin:
            y = anchor_rect.top() - self.height() - gap
        if y < avail.top() + margin:
            y = min(avail.bottom() - self.height() - margin, anchor_rect.top() + margin)
        y = max(avail.top() + margin, y)

        self.move(x, y)

    def _clamp_to_screen(self) -> None:
        screen = (
            QGuiApplication.screenAt(self.frameGeometry().center())
            or QGuiApplication.primaryScreen()
        )
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = max(avail.left() + 8, min(self.x(), avail.right() - self.width() - 8))
        y = max(avail.top() + 8, min(self.y(), avail.bottom() - self.height() - 8))
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _sync_text_height(self, *, clamp: bool = True) -> None:
        doc = self._text_edit.document()
        expected_vw = max(360, self.width() - 56)
        vw = self._text_edit.viewport().width()
        if vw < expected_vw - 30:
            vw = expected_vw
        doc.setTextWidth(float(vw))
        doc_h = int(doc.size().height())
        target_h = max(64, min(320, doc_h + 24))
        if self._text_edit.height() != target_h:
            self._text_edit.setFixedHeight(target_h)
            self.adjustSize()
            if clamp:
                self._clamp_to_screen()

    def _set_plain_text_silently(self, text: str) -> None:
        self._suppress_text_changed = True
        try:
            self._text_edit.setPlainText(text)
        finally:
            self._suppress_text_changed = False

    def _set_copy_btn_accent(self, accent: bool) -> None:
        if bool(self._btn_copy.property("accent")) != accent:
            self._btn_copy.setProperty("accent", accent)
            style = self._btn_copy.style()
            style.unpolish(self._btn_copy)
            style.polish(self._btn_copy)

    def _refresh_banner_and_copy_btn(self) -> None:
        if self._banner_mode == "hidden":
            self._banner_lbl.hide()
        elif self._banner_mode == "dirty":
            self._banner_lbl.setText("✎ 文字已修改，请点下方「复制全文」更新剪贴板")
            self._banner_lbl.setProperty("state", "dirty")
            self._banner_lbl.show()
        elif self._banner_mode == "copied_partial":
            self._banner_lbl.setText("✓ 已复制选中内容，直接 Ctrl+V 粘贴即可")
            self._banner_lbl.setProperty("state", "copied")
            self._banner_lbl.show()
        else:
            self._banner_lbl.setText("✓ 已自动复制到剪贴板，直接 Ctrl+V 粘贴即可（修改后再点复制）")
            self._banner_lbl.setProperty("state", "copied")
            self._banner_lbl.show()

        if self._banner_lbl.isVisible():
            st = self._banner_lbl.style()
            st.unpolish(self._banner_lbl)
            st.polish(self._banner_lbl)

        _, has_sel = self._selected_or_all_text()
        if has_sel:
            self._btn_copy.setText("复制选中")
            self._set_copy_btn_accent(True)
        else:
            self._btn_copy.setText("复制全文")
            self._set_copy_btn_accent(self._is_dirty)

    def _update_char_count(self) -> None:
        raw = self._text_edit.toPlainText()
        char_cnt = len(raw.replace("\n", "").replace("\r", ""))
        self._status_lbl.setText(f"本地离线 · {char_cnt} 字")

    def _on_text_edited(self) -> None:
        if self._suppress_text_changed or not self._has_text:
            return
        self._update_char_count()
        current = self._text_edit.toPlainText().strip()
        self._is_dirty = current != self._last_copied_text
        self._banner_mode = "dirty" if self._is_dirty else "copied"
        self._refresh_banner_and_copy_btn()

    def _on_selection_changed(self) -> None:
        if not self._has_text:
            return
        self._refresh_banner_and_copy_btn()

    def _on_done(self, text: str) -> None:
        self._loading = False
        self._has_text = True
        self._last_copied_text = text.strip()
        self._is_dirty = False
        self._banner_mode = "copied"
        self._text_edit.setReadOnly(False)
        self._set_plain_text_silently(text)
        self._set_action_buttons_enabled(True)

        QGuiApplication.clipboard().setText(text)
        play_sfx("copy", self._cfg.sound_effects_enabled)
        self._update_char_count()
        self._refresh_banner_and_copy_btn()

        self._sync_text_height()
        self.adjustSize()
        self._clamp_to_screen()

        if not self.isVisible():
            self.background_copied.emit(text)

    def _on_failed(self, err: str) -> None:
        self._loading = False
        self._has_text = False
        self._is_dirty = False
        self._banner_mode = "hidden"
        self._text_edit.setReadOnly(True)
        self._set_plain_text_silently(err)
        self._set_action_buttons_enabled(False)
        self._status_lbl.setText("未提取到文字")
        self._refresh_banner_and_copy_btn()
        self._sync_text_height()

    def _selected_or_all_text(self) -> tuple[str, bool]:
        if not self._has_text:
            return "", False
        cursor = self._text_edit.textCursor()
        if cursor.hasSelection():
            selected = cursor.selectedText().replace("\u2029", "\n").strip()
            if selected:
                return selected, True
        return self._text_edit.toPlainText().strip(), False

    def _copy_text(self) -> None:
        text, is_partial = self._selected_or_all_text()
        if not text:
            return
        QGuiApplication.clipboard().setText(text)
        play_sfx("copy", self._cfg.sound_effects_enabled)
        if is_partial:
            self._banner_mode = "copied_partial"
        else:
            self._last_copied_text = text
            self._is_dirty = False
            self._banner_mode = "copied"
        self._refresh_banner_and_copy_btn()
        self._btn_copy.setText("已复制选中 ✓" if is_partial else "已复制 ✓")
        QTimer.singleShot(1200, self._refresh_banner_and_copy_btn)

    def _speak_text(self) -> None:
        if self._tts.is_speaking and self._speaking_here:
            self._tts.stop()
            return
        text, _ = self._selected_or_all_text()
        if not text:
            return
        if self._tts.is_speaking:
            self._tts.stop()
        self._speaking_here = True
        self._tts.speak(text, self._cfg.tts)

    def _on_tts_state(self, speaking: bool) -> None:
        if speaking and self._speaking_here:
            self._btn_speak.setText("⏹ 停止")
        else:
            if not speaking:
                self._speaking_here = False
            self._btn_speak.setText("🔊 朗读")

    def _translate_text(self) -> None:
        text, _ = self._selected_or_all_text()
        if not text:
            return
        if not self._pinned:
            self.hide()
        self.translate_requested.emit(text)

    def _toggle_pin(self, checked: bool) -> None:
        self._pinned = checked

    def _close_and_cancel(self) -> None:
        self._detach_current_worker(cancel=True)
        self._loading = False
        self.hide()

    def changeEvent(self, event) -> None:
        if (
            event.type() == QEvent.Type.ActivationChange
            and not self.isActiveWindow()
            and not self._pinned
        ):
            self.hide()
        super().changeEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._close_and_cancel()
            return
        super().keyPressEvent(event)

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
