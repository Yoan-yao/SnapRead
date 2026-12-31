"""备用的手动输入翻译与朗读小窗（双击托盘或按快捷键呼出）。"""

from __future__ import annotations

import threading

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
from .phonetic_bar import PhoneticBar
from .phonetics import PhoneticInfo, strip_pos_for_tts
from .theme import build_main_window_qss, get_theme
from .translator import TranslatorEngine
from .tts_engine import TtsEngine, tts_cfg_for_accent

TARGET_OPTIONS = [
    ("auto", "自动（中译英 / 外译中）"),
    ("zh-Hans", "简体中文"),
    ("en", "英语"),
    ("ja", "日语"),
    ("ko", "韩语"),
]


_DETACHED_WORKERS: set[QThread] = set()


class _ManualTranslateWorker(QThread):
    partial = Signal(str)
    phonetic = Signal(object)  # PhoneticInfo
    done = Signal(str, str, object)  # translated, engine_name, PhoneticInfo | None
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
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            res, used, ph_info = self._translator.translate_detailed_stream(
                self._text,
                self._cfg.translator,
                target_override=self._target,
                on_delta=lambda text: self.partial.emit(text) if not self._cancel_event.is_set() else None,
                on_phonetic=lambda info: self.phonetic.emit(info) if not self._cancel_event.is_set() else None,
                cancel_event=self._cancel_event,
            )
            if not self._cancel_event.is_set():
                self.done.emit(res, used, ph_info)
        except Exception as exc:
            if not self._cancel_event.is_set():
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
        self._speaking_target: str | None = None

        self.setWindowTitle("SnapRead - 翻译与朗读")
        self.resize(520, 460)
        self._build_ui()
        self.apply_theme()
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
        self._status_lbl.setObjectName("mutedLbl")
        mid.addWidget(self._status_lbl)
        lay.addLayout(mid)

        # 独立音标条（位于操作行与译文框之间，有音标时自动展开）
        self._phonetic_bar = PhoneticBar(self, compact=False, show_source_tag=True)
        self._phonetic_bar.speak_requested.connect(self._speak_phonetic)
        lay.addWidget(self._phonetic_bar)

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
        tip.setObjectName("tipLbl")
        bottom.addWidget(tip)
        lay.addLayout(bottom)

    def apply_theme(self) -> None:
        self.setStyleSheet(build_main_window_qss(get_theme(self._cfg.theme_id)))
        self._phonetic_bar.apply_theme(self._cfg.theme_id)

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

        self._detach_current_worker()
        self._phonetic_bar.clear_phonetic()
        self._dst_edit.clear()

        self._worker = _ManualTranslateWorker(text, target, self._translator, self._cfg)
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

    def _on_phonetic(self, info: PhoneticInfo | None) -> None:
        self._phonetic_bar.set_phonetic(info)

    def _on_partial(self, text: str) -> None:
        self._dst_edit.setPlainText(text)
        self._status_lbl.setText("正在生成...")

    def _on_done(self, translated: str, used: str, ph_info: PhoneticInfo | None) -> None:
        self._dst_edit.setPlainText(translated)
        if ph_info is not None and ph_info.has_content:
            self._phonetic_bar.set_phonetic(ph_info)
        self._status_lbl.setText(f"完成（{used}）")
        self._btn_translate.setEnabled(True)

    def _on_failed(self, err: str) -> None:
        self._phonetic_bar.clear_phonetic()
        self._dst_edit.setPlainText(f"翻译失败：{err}")
        self._status_lbl.setText("失败")
        self._btn_translate.setEnabled(True)

    def _on_tts_state(self, speaking: bool) -> None:
        if speaking:
            if self._speaking_target == "src":
                self._btn_speak_src.setText("⏹ 停止朗读")
                self._btn_speak_dst.setText("🔊 读译文")
                self._phonetic_bar.set_active_accent(None)
            elif self._speaking_target == "dst":
                self._btn_speak_dst.setText("⏹ 停止朗读")
                self._btn_speak_src.setText("🔊 读原文")
                self._phonetic_bar.set_active_accent(None)
            elif self._speaking_target and self._speaking_target.startswith("phonetic:"):
                parts = self._speaking_target.split(":", 2)
                accent = parts[1] if len(parts) >= 2 else "auto"
                self._btn_speak_src.setText("🔊 读原文")
                self._btn_speak_dst.setText("🔊 读译文")
                self._phonetic_bar.set_active_accent(accent)
            else:
                self._btn_speak_src.setText("🔊 读原文")
                self._btn_speak_dst.setText("🔊 读译文")
                self._phonetic_bar.set_active_accent(None)
        else:
            self._speaking_target = None
            self._btn_speak_src.setText("🔊 读原文")
            self._btn_speak_dst.setText("🔊 读译文")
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

    def _speak_src(self) -> None:
        if self._tts.is_speaking and self._speaking_target == "src":
            self._tts.stop()
            return
        text = self._src_edit.toPlainText().strip()
        if text:
            if self._tts.is_speaking:
                self._tts.stop()
            self._speaking_target = "src"
            self._tts.speak(text, self._cfg.tts)

    def _speak_dst(self) -> None:
        if self._tts.is_speaking and self._speaking_target == "dst":
            self._tts.stop()
            return
        text = self._dst_edit.toPlainText().strip()
        if text:
            if self._tts.is_speaking:
                self._tts.stop()
            self._speaking_target = "dst"
            self._tts.speak(strip_pos_for_tts(text), self._cfg.tts)

    def _copy_dst(self) -> None:
        text = self._dst_edit.toPlainText().strip()
        if text:
            QGuiApplication.clipboard().setText(text)
            self._btn_copy.setText("已复制 ✓")
            QTimer.singleShot(1200, lambda: self._btn_copy.setText("📋 复制译文"))

    def _clear_all(self) -> None:
        self._detach_current_worker()
        self._btn_translate.setEnabled(True)
        self._src_edit.clear()
        self._phonetic_bar.clear_phonetic()
        self._dst_edit.clear()
        self._status_lbl.setText("")

    def closeEvent(self, event) -> None:
        event.ignore()
        self.hide()
