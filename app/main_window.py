"""备用的手动输入翻译与朗读小窗（双击托盘或按快捷键呼出）。"""

from __future__ import annotations

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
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

TARGET_OPTIONS = [
    ("auto", "自动（中译英 / 外译中）"),
    ("zh-Hans", "简体中文"),
    ("en", "英语"),
    ("ja", "日语"),
    ("ko", "韩语"),
]


class _ManualTranslateWorker(QThread):
    done = Signal(str, str)
    failed = Signal(str)

    def __init__(
        self,
        text: str,
        target: str,
        translator: TranslatorEngine,
        cfg: AppConfig,
    ) -> None:
        super().__init__()
        self._text = text
        self._target = target
        self._translator = translator
        self._cfg = cfg

    def run(self) -> None:
        try:
            res, used = self._translator.translate(
                self._text,
                self._cfg.translator,
                target_override=self._target,
            )
            self.done.emit(res, used)
        except Exception as exc:
            self.failed.emit(str(exc))


class MainWindow(QWidget):
    open_settings_requested = Signal()
    start_screenshot_requested = Signal()

    def __init__(
        self,
        translator: TranslatorEngine,
        tts_engine: TtsEngine,
        cfg: AppConfig,
    ) -> None:
        super().__init__()
        self._translator = translator
        self._tts = tts_engine
        self._cfg = cfg
        self._worker: _ManualTranslateWorker | None = None

        self.setWindowTitle("SnapRead - 翻译与朗读")
        self.resize(520, 440)
        self.setStyleSheet(
            """
            QWidget {
                background-color: #F8FAFC;
                color: #0F172A;
                font-family: "Microsoft YaHei UI";
                font-size: 13px;
            }
            QTextEdit {
                background-color: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 8px;
                padding: 8px;
                font-size: 14px;
            }
            QTextEdit:focus { border: 1px solid #3B82F6; }
            QPushButton {
                background-color: #E2E8F0;
                color: #0F172A;
                border: none;
                border-radius: 6px;
                padding: 6px 12px;
            }
            QPushButton:hover { background-color: #CBD5E1; }
            QPushButton#primaryBtn {
                background-color: #2563EB;
                color: #FFFFFF;
                font-weight: 600;
            }
            QPushButton#primaryBtn:hover { background-color: #1D4ED8; }
            QComboBox {
                background-color: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 6px;
                padding: 4px 8px;
            }
            """
        )
        self._build_ui()
        self._tts.state_changed.connect(self._on_tts_state)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._do_translate)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._do_translate)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        # 顶栏快捷操作
        top = QHBoxLayout()
        btn_shot = QPushButton("✂ 截图 / 原位翻译", self)
        btn_shot.clicked.connect(self._trigger_screenshot)
        top.addWidget(btn_shot)

        top.addStretch(1)
        top.addWidget(QLabel("目标语言：", self))
        self._lang_combo = QComboBox(self)
        for code, label in TARGET_OPTIONS:
            self._lang_combo.addItem(label, code)
        top.addWidget(self._lang_combo)

        btn_settings = QPushButton("⚙ 设置与快捷键", self)
        btn_settings.clicked.connect(self.open_settings_requested.emit)
        top.addWidget(btn_settings)
        lay.addLayout(top)

        # 原文输入框
        self._src_edit = QTextEdit(self)
        self._src_edit.setPlaceholderText("输入或粘贴文本，按 Ctrl+Enter 翻译...")
        lay.addWidget(self._src_edit, 1)

        # 中间动作行
        mid = QHBoxLayout()
        self._btn_translate = QPushButton("翻译 (Ctrl+Enter)", self)
        self._btn_translate.setObjectName("primaryBtn")
        self._btn_translate.clicked.connect(self._do_translate)
        mid.addWidget(self._btn_translate)

        self._btn_speak_src = QPushButton("🔊 读原文", self)
        self._btn_speak_src.clicked.connect(self._speak_src)
        mid.addWidget(self._btn_speak_src)

        btn_clear = QPushButton("清空", self)
        btn_clear.clicked.connect(self._clear_all)
        mid.addWidget(btn_clear)

        mid.addStretch(1)
        self._status_lbl = QLabel("", self)
        self._status_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
        mid.addWidget(self._status_lbl)
        lay.addLayout(mid)

        # 译文输出框
        self._dst_edit = QTextEdit(self)
        self._dst_edit.setReadOnly(True)
        self._dst_edit.setPlaceholderText("译文将显示在这里...")
        lay.addWidget(self._dst_edit, 1)

        # 底部操作行
        bottom = QHBoxLayout()
        self._btn_speak_dst = QPushButton("🔊 读译文", self)
        self._btn_speak_dst.clicked.connect(self._speak_dst)
        bottom.addWidget(self._btn_speak_dst)

        self._btn_copy = QPushButton("📋 复制译文", self)
        self._btn_copy.clicked.connect(self._copy_dst)
        bottom.addWidget(self._btn_copy)

        bottom.addStretch(1)
        tip = QLabel("关闭窗口将最小化到右下角托盘继续待命", self)
        tip.setStyleSheet("color: #94A3B8; font-size: 11px;")
        bottom.addWidget(tip)
        lay.addLayout(bottom)

    def _trigger_screenshot(self) -> None:
        self.hide()
        QTimer.singleShot(160, self.start_screenshot_requested.emit)

    def _do_translate(self) -> None:
        text = self._src_edit.toPlainText().strip()
        if not text:
            return
        self._status_lbl.setText("正在翻译...")
        self._btn_translate.setEnabled(False)
        target = self._lang_combo.currentData()

        if self._worker is not None and self._worker.isRunning():
            self._worker.quit()
            self._worker.wait(200)

        self._worker = _ManualTranslateWorker(text, target, self._translator, self._cfg)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_done(self, translated: str, used: str) -> None:
        self._dst_edit.setPlainText(translated)
        self._status_lbl.setText(f"完成（{used}）")
        self._btn_translate.setEnabled(True)

    def _on_failed(self, err: str) -> None:
        self._dst_edit.setPlainText(f"翻译失败：{err}")
        self._status_lbl.setText("失败")
        self._btn_translate.setEnabled(True)

    def _on_tts_state(self, speaking: bool) -> None:
        self._btn_speak_dst.setText("⏹ 停止朗读" if speaking else "🔊 读译文")

    def _speak_src(self) -> None:
        if self._tts.is_speaking:
            self._tts.stop()
            return
        text = self._src_edit.toPlainText().strip()
        if text:
            self._tts.speak(text, self._cfg.tts)

    def _speak_dst(self) -> None:
        if self._tts.is_speaking:
            self._tts.stop()
            return
        text = self._dst_edit.toPlainText().strip()
        if text:
            self._tts.speak(text, self._cfg.tts)

    def _copy_dst(self) -> None:
        text = self._dst_edit.toPlainText().strip()
        if text:
            QGuiApplication.clipboard().setText(text)
            self._btn_copy.setText("已复制 ✓")
            QTimer.singleShot(1200, lambda: self._btn_copy.setText("📋 复制译文"))

    def _clear_all(self) -> None:
        self._src_edit.clear()
        self._dst_edit.clear()
        self._status_lbl.setText("")

    def closeEvent(self, event) -> None:
        event.ignore()
        self.hide()
