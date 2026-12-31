"""划词翻译极简气泡窗：跟随鼠标位置弹出，支持朗读、复制、钉住，点空白处自动关闭。"""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QEvent, QPoint, QThread, Qt, Signal
from PySide6.QtGui import QCursor, QGuiApplication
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
from .phonetic_bar import PhoneticBar
from .phonetics import PhoneticInfo, strip_pos_for_tts
from .theme import build_bar_decor_widget, build_popup_bubble_qss, get_theme
from .translator import TranslatorEngine
from .tts_engine import TtsEngine, tts_cfg_for_accent

logger = logging.getLogger(__name__)
_DETACHED_WORKERS: set[QThread] = set()


class _TranslateWorker(QThread):
    partial = Signal(str)
    phonetic = Signal(object)  # PhoneticInfo
    done = Signal(str, str, object)  # translated, engine_name, PhoneticInfo | None
    failed = Signal(str)

    def __init__(self, text: str, translator: TranslatorEngine, cfg: AppConfig) -> None:
        super().__init__()
        self._text = text
        self._translator = translator
        self._cfg = cfg
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            translated, used, ph_info = self._translator.translate_detailed_stream(
                self._text,
                self._cfg.translator,
                on_delta=lambda text: self.partial.emit(text) if not self._cancel_event.is_set() else None,
                on_phonetic=lambda info: self.phonetic.emit(info) if not self._cancel_event.is_set() else None,
                cancel_event=self._cancel_event,
            )
            if not self._cancel_event.is_set():
                self.done.emit(translated, used, ph_info)
        except Exception as exc:
            if not self._cancel_event.is_set():
                logger.warning("划词翻译失败: %s", exc)
                self.failed.emit(str(exc))


class PopupBubble(QWidget):
    """划词翻译轻量浮窗。"""

    def __init__(
        self,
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

        self._translator = translator
        self._tts = tts_engine
        self._cfg = cfg
        self._source_text = ""
        self._translated_text = ""
        self._pinned = False
        self._speaking_target: str | None = None
        self._drag_offset: QPoint | None = None
        self._worker: _TranslateWorker | None = None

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

        # 顶栏（主题装饰 + 原文摘要 + 钉住/关闭）
        self._top_lay = QHBoxLayout()
        self._top_lay.setSpacing(4)
        self._decor_widget: QWidget | None = None

        self._orig_lbl = QLabel("", card)
        self._orig_lbl.setObjectName("origLbl")
        self._orig_lbl.setWordWrap(False)
        self._top_lay.addWidget(self._orig_lbl, 1)

        self._btn_pin = QPushButton("钉住", card)
        self._btn_pin.setCheckable(True)
        self._btn_pin.clicked.connect(self._toggle_pin)
        self._top_lay.addWidget(self._btn_pin)

        btn_close = QPushButton("✕", card)
        btn_close.setFixedWidth(26)
        btn_close.clicked.connect(self.hide)
        self._top_lay.addWidget(btn_close)
        lay.addLayout(self._top_lay)

        # 独立音标条（紧贴原文与译文之间，无音标时自动隐藏）
        self._phonetic_bar = PhoneticBar(card, compact=True, show_source_tag=False)
        self._phonetic_bar.speak_requested.connect(self._speak_phonetic)
        lay.addWidget(self._phonetic_bar)

        # 译文展示区（按内容行数自适应高度，减少短译文底部留白）
        self._result_edit = QTextEdit(card)
        self._result_edit.setReadOnly(True)
        self._result_edit.document().setDocumentMargin(2)
        self._result_edit.setFixedHeight(48)
        lay.addWidget(self._result_edit)

        # 底部工具按钮
        bottom = QHBoxLayout()
        bottom.setSpacing(5)

        self._btn_speak_orig = QPushButton("🔊 读原文", card)
        self._btn_speak_orig.clicked.connect(self._speak_original)
        bottom.addWidget(self._btn_speak_orig)

        self._btn_speak_trans = QPushButton("读译文", card)
        self._btn_speak_trans.clicked.connect(self._speak_translated)
        bottom.addWidget(self._btn_speak_trans)

        self._btn_copy = QPushButton("复制译文", card)
        self._btn_copy.clicked.connect(self._copy_translated)
        bottom.addWidget(self._btn_copy)

        bottom.addStretch(1)
        self._engine_lbl = QLabel("", card)
        self._engine_lbl.setObjectName("engineLbl")
        bottom.addWidget(self._engine_lbl)

        lay.addLayout(bottom)
        root.addWidget(card)
        self.setFixedWidth(420)
        self.apply_theme()

    def apply_theme(self) -> None:
        theme = get_theme(self._cfg.theme_id)
        self._card.setStyleSheet(build_popup_bubble_qss(theme))
        self._phonetic_bar.apply_theme(self._cfg.theme_id)
        if self._decor_widget is not None:
            self._top_lay.removeWidget(self._decor_widget)
            self._decor_widget.deleteLater()
            self._decor_widget = None
        decor = build_bar_decor_widget(theme, self._card)
        if decor is not None:
            self._top_lay.insertWidget(0, decor)
            self._decor_widget = decor

    def show_for_text(self, text: str) -> None:
        self._source_text = text.strip()
        self._translated_text = ""

        preview = self._source_text.replace("\n", " ")
        if len(preview) > 32:
            preview = preview[:32] + "…"
        self._orig_lbl.setText(preview)
        self._orig_lbl.setToolTip(self._source_text)
        self._phonetic_bar.clear_phonetic()
        self._result_edit.setPlainText("正在翻译...")
        self._engine_lbl.setText("")
        self._sync_result_height(clamp=False)

        self.adjustSize()
        self._move_near_cursor()
        self.show()
        self.raise_()
        self.activateWindow()

        self._detach_current_worker()

        self._worker = _TranslateWorker(self._source_text, self._translator, self._cfg)
        self._worker.partial.connect(self._on_partial)
        self._worker.phonetic.connect(self._on_phonetic)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _detach_current_worker(self) -> None:
        w = self._worker
        self._worker = None
        if w is not None and w.isRunning():
            w.cancel()
            for sig in (w.partial, w.phonetic, w.done, w.failed):
                try:
                    sig.disconnect()
                except Exception:
                    pass
            _DETACHED_WORKERS.add(w)
            w.finished.connect(lambda worker=w: _DETACHED_WORKERS.discard(worker))

    def _clamp_to_screen(self) -> None:
        screen = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = self.x()
        y = self.y()
        if x + self.width() > avail.right():
            x = max(avail.left(), avail.right() - self.width())
        if y + self.height() > avail.bottom():
            y = max(avail.top(), avail.bottom() - self.height())
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _move_near_cursor(self) -> None:
        cursor = QCursor.pos()
        screen = QGuiApplication.screenAt(cursor) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        x = cursor.x() + 14
        y = cursor.y() + 18
        if x + self.width() > avail.right():
            x = max(avail.left(), cursor.x() - self.width() - 12)
        if y + self.height() > avail.bottom():
            y = max(avail.top(), cursor.y() - self.height() - 12)
        self.move(x, y)

    def _sync_result_height(self, *, clamp: bool = True) -> None:
        doc = self._result_edit.document()
        expected_vw = max(320, self.width() - 56)
        vw = self._result_edit.viewport().width()
        if vw < expected_vw - 30:
            vw = expected_vw
        doc.setTextWidth(float(vw))
        doc_h = int(doc.size().height())
        # 1 行短译文紧凑 ~48px，多行/术语展开自适应增高，上限 240px 超出滚动
        target_h = max(48, min(240, doc_h + 22))
        if self._result_edit.height() != target_h:
            self._result_edit.setFixedHeight(target_h)
            self.adjustSize()
            if clamp:
                self._clamp_to_screen()

    def _on_phonetic(self, info: PhoneticInfo | None) -> None:
        if self._phonetic_bar.set_phonetic(info):
            self.adjustSize()
            self._clamp_to_screen()

    def _on_partial(self, text: str) -> None:
        self._translated_text = text
        self._result_edit.setPlainText(text)
        self._sync_result_height()
        self._engine_lbl.setText("生成中...")

    def _on_done(self, translated: str, used: str, ph_info: PhoneticInfo | None) -> None:
        self._translated_text = translated
        self._result_edit.setPlainText(translated)
        self._engine_lbl.setText(used)
        if ph_info is not None and ph_info.has_content:
            self._phonetic_bar.set_phonetic(ph_info)
        self._sync_result_height()
        self.adjustSize()
        self._clamp_to_screen()

    def _on_failed(self, err: str) -> None:
        self._phonetic_bar.clear_phonetic()
        self._result_edit.setPlainText(f"翻译失败：{err}")
        self._sync_result_height()
        self._engine_lbl.setText("错误")

    def _toggle_pin(self, checked: bool) -> None:
        self._pinned = checked

    def _on_tts_state(self, speaking: bool) -> None:
        if speaking:
            if self._speaking_target == "trans":
                self._btn_speak_trans.setText("⏹ 停止")
                self._btn_speak_orig.setText("🔊 读原文")
                self._phonetic_bar.set_active_accent(None)
            elif self._speaking_target == "orig":
                self._btn_speak_orig.setText("⏹ 停止")
                self._btn_speak_trans.setText("读译文")
                self._phonetic_bar.set_active_accent(None)
            elif self._speaking_target and self._speaking_target.startswith("phonetic:"):
                parts = self._speaking_target.split(":", 2)
                accent = parts[1] if len(parts) >= 2 else "auto"
                self._btn_speak_orig.setText("🔊 读原文")
                self._btn_speak_trans.setText("读译文")
                self._phonetic_bar.set_active_accent(accent)
            else:
                self._btn_speak_orig.setText("🔊 读原文")
                self._btn_speak_trans.setText("读译文")
                self._phonetic_bar.set_active_accent(None)
        else:
            self._speaking_target = None
            self._btn_speak_orig.setText("🔊 读原文")
            self._btn_speak_trans.setText("读译文")
            self._phonetic_bar.set_active_accent(None)

    def _speak_phonetic(self, text: str, accent: str) -> None:
        key = f"phonetic:{accent}:{text}"
        if self._tts.is_speaking and self._speaking_target == key:
            self._tts.stop()
            return
        if text:
            if self._tts.is_speaking:
                self._tts.stop()
            self._speaking_target = key
            self._phonetic_bar.set_active_accent(accent)
            self._tts.speak(text, tts_cfg_for_accent(self._cfg.tts, accent))

    def _speak_translated(self) -> None:
        if self._tts.is_speaking and self._speaking_target == "trans":
            self._tts.stop()
            return
        if self._translated_text:
            if self._tts.is_speaking:
                self._tts.stop()
            self._speaking_target = "trans"
            self._tts.speak(strip_pos_for_tts(self._translated_text), self._cfg.tts)

    def _speak_original(self) -> None:
        if self._tts.is_speaking and self._speaking_target == "orig":
            self._tts.stop()
            return
        if self._source_text:
            if self._tts.is_speaking:
                self._tts.stop()
            self._speaking_target = "orig"
            self._tts.speak(self._source_text, self._cfg.tts)

    def _copy_translated(self) -> None:
        if self._translated_text:
            QGuiApplication.clipboard().setText(self._translated_text)
            self._btn_copy.setText("已复制 ✓")
            from PySide6.QtCore import QTimer

            QTimer.singleShot(1200, lambda: self._btn_copy.setText("复制译文"))

    def hideEvent(self, event) -> None:
        self._detach_current_worker()
        super().hideEvent(event)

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
            self.hide()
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
