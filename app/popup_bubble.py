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
from .translator import TranslatorEngine
from .tts_engine import TtsEngine

logger = logging.getLogger(__name__)
_DETACHED_WORKERS: set[QThread] = set()


class _TranslateWorker(QThread):
    partial = Signal(str)
    done = Signal(str, str)  # translated, engine_name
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
            translated, used = self._translator.translate_stream(
                self._text,
                self._cfg.translator,
                on_delta=lambda text: self.partial.emit(text) if not self._cancel_event.is_set() else None,
                cancel_event=self._cancel_event,
            )
            if not self._cancel_event.is_set():
                self.done.emit(translated, used)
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
        self._drag_offset: QPoint | None = None
        self._worker: _TranslateWorker | None = None

        self._build_ui()
        self._tts.state_changed.connect(self._on_tts_state)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)

        card = QFrame(self)
        card.setObjectName("card")
        card.setStyleSheet(
            """
            QFrame#card {
                background-color: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 10px;
            }
            QLabel#origLbl {
                color: #64748B;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
                padding: 2px 4px;
            }
            QTextEdit {
                background-color: #F8FAFC;
                color: #0F172A;
                border: 1px solid #E2E8F0;
                border-radius: 6px;
                padding: 6px;
                font-family: "Microsoft YaHei UI";
                font-size: 13px;
            }
            QPushButton {
                background-color: #F1F5F9;
                color: #1E293B;
                border: none;
                border-radius: 5px;
                padding: 4px 8px;
                font-family: "Microsoft YaHei UI";
                font-size: 12px;
            }
            QPushButton:hover { background-color: #E2E8F0; }
            QPushButton:checked { background-color: #2563EB; color: #FFFFFF; }
            QLabel#engineLbl {
                color: #94A3B8;
                font-family: "Microsoft YaHei UI";
                font-size: 11px;
            }
            """
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        # 顶栏（原文摘要 + 钉住/关闭）
        top = QHBoxLayout()
        top.setSpacing(4)
        self._orig_lbl = QLabel("", card)
        self._orig_lbl.setObjectName("origLbl")
        self._orig_lbl.setWordWrap(False)
        top.addWidget(self._orig_lbl, 1)

        self._btn_pin = QPushButton("钉住", card)
        self._btn_pin.setCheckable(True)
        self._btn_pin.clicked.connect(self._toggle_pin)
        top.addWidget(self._btn_pin)

        btn_close = QPushButton("✕", card)
        btn_close.setFixedWidth(26)
        btn_close.clicked.connect(self.hide)
        top.addWidget(btn_close)
        lay.addLayout(top)

        # 译文展示区
        self._result_edit = QTextEdit(card)
        self._result_edit.setReadOnly(True)
        self._result_edit.setMinimumSize(320, 78)
        self._result_edit.setMaximumSize(440, 220)
        lay.addWidget(self._result_edit)

        # 底部工具按钮
        bottom = QHBoxLayout()
        bottom.setSpacing(5)

        self._btn_speak_trans = QPushButton("🔊 读译文", card)
        self._btn_speak_trans.clicked.connect(self._speak_translated)
        bottom.addWidget(self._btn_speak_trans)

        self._btn_speak_orig = QPushButton("读原文", card)
        self._btn_speak_orig.clicked.connect(self._speak_original)
        bottom.addWidget(self._btn_speak_orig)

        self._btn_copy = QPushButton("复制译文", card)
        self._btn_copy.clicked.connect(self._copy_translated)
        bottom.addWidget(self._btn_copy)

        bottom.addStretch(1)
        self._engine_lbl = QLabel("", card)
        self._engine_lbl.setObjectName("engineLbl")
        bottom.addWidget(self._engine_lbl)

        lay.addLayout(bottom)
        root.addWidget(card)
        self.setFixedWidth(370)

    def show_for_text(self, text: str) -> None:
        self._source_text = text.strip()
        self._translated_text = ""

        preview = self._source_text.replace("\n", " ")
        if len(preview) > 32:
            preview = preview[:32] + "…"
        self._orig_lbl.setText(preview)
        self._result_edit.setPlainText("正在翻译...")
        self._engine_lbl.setText("")

        self.adjustSize()
        self._move_near_cursor()
        self.show()
        self.raise_()
        self.activateWindow()

        self._detach_current_worker()

        self._worker = _TranslateWorker(self._source_text, self._translator, self._cfg)
        self._worker.partial.connect(self._on_partial)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _detach_current_worker(self) -> None:
        w = self._worker
        self._worker = None
        if w is not None and w.isRunning():
            w.cancel()
            for sig in (w.partial, w.done, w.failed):
                try:
                    sig.disconnect()
                except Exception:
                    pass
            _DETACHED_WORKERS.add(w)
            w.finished.connect(lambda worker=w: _DETACHED_WORKERS.discard(worker))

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

    def _on_partial(self, text: str) -> None:
        self._translated_text = text
        self._result_edit.setPlainText(text)
        self._engine_lbl.setText("生成中...")

    def _on_done(self, translated: str, used: str) -> None:
        self._translated_text = translated
        self._result_edit.setPlainText(translated)
        self._engine_lbl.setText(used)

    def _on_failed(self, err: str) -> None:
        self._result_edit.setPlainText(f"翻译失败：{err}")
        self._engine_lbl.setText("错误")

    def _toggle_pin(self, checked: bool) -> None:
        self._pinned = checked

    def _on_tts_state(self, speaking: bool) -> None:
        self._btn_speak_trans.setText("⏹ 停止" if speaking else "🔊 读译文")

    def _speak_translated(self) -> None:
        if self._tts.is_speaking:
            self._tts.stop()
            return
        if self._translated_text:
            self._tts.speak(self._translated_text, self._cfg.tts)

    def _speak_original(self) -> None:
        if self._tts.is_speaking:
            self._tts.stop()
            return
        if self._source_text:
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
