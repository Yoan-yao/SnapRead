"""独立音标展示条组件：支持美/英式 IPA 清晰渲染、自动折行、鼠标选中复制及一键点读。"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .phonetics import PhoneticInfo
from .theme import build_phonetic_bar_qss, get_theme


def _clear_layout(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        child_widget = item.widget()
        child_layout = item.layout()
        if child_widget is not None:
            child_widget.setParent(None)
            child_widget.deleteLater()
        elif child_layout is not None:
            _clear_layout(child_layout)


class PhoneticBar(QFrame):
    """紧贴译文上方的紧凑音标条；无音标时自动隐藏不占空间。"""

    # (text_to_speak, accent) -> accent: "us" | "uk" | "auto"
    speak_requested = Signal(str, str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        compact: bool = True,
        show_source_tag: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("phoneticBar")
        self._compact = compact
        self._show_source_tag = show_source_tag
        self._info: PhoneticInfo | None = None
        self._theme_id = "default"
        self._active_accent: str | None = None
        self._speak_btns: dict[str, tuple[QPushButton, str, str]] = {}

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self._root = QVBoxLayout(self)
        if compact:
            self._root.setContentsMargins(8, 5, 8, 5)
            self._root.setSpacing(4)
        else:
            self._root.setContentsMargins(10, 6, 10, 6)
            self._root.setSpacing(5)

        self.hide()

    @property
    def current_info(self) -> PhoneticInfo | None:
        return self._info

    def apply_theme(self, theme_id: str) -> None:
        self._theme_id = theme_id
        surface = "bubble" if self._compact else "window"
        self.setStyleSheet(build_phonetic_bar_qss(get_theme(theme_id), surface=surface))

    def clear_phonetic(self) -> None:
        if self._info is None and self.isHidden():
            return
        self._info = None
        self._active_accent = None
        self._speak_btns.clear()
        _clear_layout(self._root)
        self.hide()

    def set_active_accent(self, accent: str | None) -> None:
        """同步音标朗读按钮的播放/停止视觉状态（accent: 'us' | 'uk' | 'auto' | None）。"""
        self._active_accent = accent
        for acc, (btn, idle_label, active_label) in list(self._speak_btns.items()):
            is_active = accent == acc
            btn.blockSignals(True)
            btn.setChecked(is_active)
            btn.setText(active_label if is_active else idle_label)
            btn.blockSignals(False)

    def set_phonetic(self, info: PhoneticInfo | None) -> bool:
        """更新音标内容，返回可见性或内容是否发生变化。"""
        if info is None or not info.has_content:
            was_visible = not self.isHidden()
            self.clear_phonetic()
            return was_visible

        if self._info == info and not self.isHidden():
            return False

        self._info = info
        self._speak_btns.clear()
        _clear_layout(self._root)
        self._rebuild_content(info)
        if self._active_accent is not None:
            self.set_active_accent(self._active_accent)
        self.show()
        return True

    def _make_tag_label(self, info: PhoneticInfo) -> QLabel | None:
        if self._show_source_tag:
            text = "译文音标" if info.source == "trans" else "原文音标"
        elif info.source == "trans":
            text = "译文音标"
        else:
            return None
        lbl = QLabel(text, self)
        lbl.setObjectName("phoneticTag")
        lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return lbl

    def _make_speak_btn(self, label: str, tooltip: str, text: str, accent: str) -> QPushButton:
        btn = QPushButton(label, self)
        btn.setObjectName("phoneticSpeakBtn")
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        active_label = "⏹ 美" if accent == "us" else ("⏹ 英" if accent == "uk" else "⏹ 停止")
        self._speak_btns[accent] = (btn, label, active_label)

        def _on_clicked(_checked: bool = False, b: QPushButton = btn, t: str = text, a: str = accent) -> None:
            # 选中态交由 TTS 状态回调统一管理，避免点击瞬间闪烁错位
            b.blockSignals(True)
            b.setChecked(self._active_accent == a)
            b.blockSignals(False)
            self.speak_requested.emit(t, a)

        btn.clicked.connect(_on_clicked)
        return btn

    def _make_ipa_label(self, text: str, *, wrap: bool = False) -> QLabel:
        lbl = QLabel(text, self)
        lbl.setObjectName("phoneticIpa")
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl.setCursor(Qt.CursorShape.IBeamCursor)
        lbl.setWordWrap(wrap)
        if wrap:
            lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        else:
            lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        return lbl

    def _rebuild_content(self, info: PhoneticInfo) -> None:
        tag = self._make_tag_label(info)

        # 情况 1：英美双音标（或单一美/英标）
        if info.us or info.uk:
            us_text = f"/{info.us}/" if info.us else ""
            uk_text = f"/{info.uk}/" if info.uk else ""
            max_one_row_chars = 20 if self._compact else 34
            stack_two_rows = bool(info.us and info.uk and (len(info.us) + len(info.uk) > max_one_row_chars))

            if stack_two_rows:
                row1 = QHBoxLayout()
                row1.setContentsMargins(0, 0, 0, 0)
                row1.setSpacing(6)
                if tag is not None:
                    row1.addWidget(tag)
                row1.addWidget(
                    self._make_speak_btn("🔊 美", "点击听美式发音", info.target_text, "us")
                )
                row1.addWidget(self._make_ipa_label(us_text, wrap=True), 1)
                self._root.addLayout(row1)

                row2 = QHBoxLayout()
                row2.setContentsMargins(0, 0, 0, 0)
                row2.setSpacing(6)
                if tag is not None:
                    spacer = QLabel("", self)
                    spacer.setFixedWidth(tag.sizeHint().width())
                    row2.addWidget(spacer)
                row2.addWidget(
                    self._make_speak_btn("🔊 英", "点击听英式发音", info.target_text, "uk")
                )
                row2.addWidget(self._make_ipa_label(uk_text, wrap=True), 1)
                self._root.addLayout(row2)
                return

            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            if tag is not None:
                row.addWidget(tag)
            if info.us:
                row.addWidget(
                    self._make_speak_btn("🔊 美", "点击听美式发音", info.target_text, "us")
                )
                row.addWidget(self._make_ipa_label(us_text, wrap=False))
            if info.us and info.uk:
                row.addSpacing(8)
            if info.uk:
                row.addWidget(
                    self._make_speak_btn("🔊 英", "点击听英式发音", info.target_text, "uk")
                )
                row.addWidget(self._make_ipa_label(uk_text, wrap=False))
            row.addStretch(1)
            self._root.addLayout(row)
            return

        # 情况 2：短语/短句音标，或日语假名/罗马音
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        if tag is not None:
            row.addWidget(tag, 0, Qt.AlignmentFlag.AlignTop)

        if info.lang == "en":
            btn_lbl = "🔊 读音"
            tip = "点击听英文朗读"
            accent = "auto"
            display = f"/{info.general}/" if not info.general.startswith("/") else info.general
        else:
            btn_lbl = "🔊 读音"
            tip = "点击听原声朗读"
            accent = "auto"
            display = info.general

        row.addWidget(
            self._make_speak_btn(btn_lbl, tip, info.target_text, accent),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        row.addWidget(self._make_ipa_label(display, wrap=True), 1)
        self._root.addLayout(row)
