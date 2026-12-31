"""全局外观主题引擎：统一管理悬浮条、划词气泡、原位贴图、翻译小窗与设置窗口的 4 套皮肤。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ThemeSpec:
    id: str
    name: str
    subtitle: str
    badge: str  # 主题卡片上的小图标/装饰
    # 预览色卡三色条（悬浮条底色、主强调色、窗口底色）
    swatches: tuple[str, str, str]

    # 悬浮条（截图工具条、录屏控制条、录完条、原位译图条）
    bar_bg: str
    bar_border: str
    bar_border_width: str
    bar_radius: int
    bar_text: str
    bar_muted: str
    bar_sep: str
    bar_btn_bg: str
    bar_btn_hover: str
    bar_btn_radius: int
    bar_accent_bg: str
    bar_accent_hover: str
    bar_accent_text: str
    bar_copy_bg: str
    bar_copy_hover: str
    bar_copy_text: str
    bar_record_bg: str
    bar_record_hover: str
    bar_record_text: str
    bar_decor: str  # "" | "macos_dots" | "christmas_tree"

    # 截图选区框 & 原位贴图边框 & 提示胶囊
    sel_border: str
    sel_handle_fill: str
    sel_handle_border: str
    pill_bg_rgba: tuple[int, int, int, int]
    pill_text: str

    # 划词翻译气泡
    bubble_bg: str
    bubble_border: str
    bubble_border_width: str
    bubble_radius: int
    bubble_orig_text: str
    bubble_edit_bg: str
    bubble_edit_border: str
    bubble_edit_text: str
    bubble_btn_bg: str
    bubble_btn_hover: str
    bubble_btn_text: str
    bubble_accent_bg: str
    bubble_accent_text: str
    bubble_engine_text: str

    # 主窗口（翻译小窗）& 设置窗口
    win_bg: str
    win_surface: str
    win_text: str
    win_muted: str
    win_border: str
    win_radius: int
    win_input_bg: str
    win_input_border: str
    win_input_focus: str
    win_btn_bg: str
    win_btn_hover: str
    win_btn_text: str
    win_primary_bg: str
    win_primary_hover: str
    win_primary_text: str
    win_tab_bg: str
    win_tab_selected_bg: str
    win_tab_selected_text: str
    win_sep: str


THEMES: dict[str, ThemeSpec] = {
    "default": ThemeSpec(
        id="default",
        name="经典默认",
        subtitle="深空灰悬浮条 + 清爽浅灰窗口，耐看高对比",
        badge="🌌",
        swatches=("#1F2937", "#2563EB", "#F8FAFC"),
        bar_bg="#1F2937",
        bar_border="#374151",
        bar_border_width="1px",
        bar_radius=8,
        bar_text="#F3F4F6",
        bar_muted="#9CA3AF",
        bar_sep="#4B5563",
        bar_btn_bg="#374151",
        bar_btn_hover="#4B5563",
        bar_btn_radius=5,
        bar_accent_bg="#2563EB",
        bar_accent_hover="#1D4ED8",
        bar_accent_text="#FFFFFF",
        bar_copy_bg="#10B981",
        bar_copy_hover="#059669",
        bar_copy_text="#FFFFFF",
        bar_record_bg="#DC2626",
        bar_record_hover="#B91C1C",
        bar_record_text="#FFFFFF",
        bar_decor="",
        sel_border="#3B82F6",
        sel_handle_fill="#3B82F6",
        sel_handle_border="#FFFFFF",
        pill_bg_rgba=(17, 24, 39, 218),
        pill_text="#F9FAFB",
        bubble_bg="#FFFFFF",
        bubble_border="#CBD5E1",
        bubble_border_width="1px",
        bubble_radius=10,
        bubble_orig_text="#64748B",
        bubble_edit_bg="#F8FAFC",
        bubble_edit_border="#E2E8F0",
        bubble_edit_text="#0F172A",
        bubble_btn_bg="#F1F5F9",
        bubble_btn_hover="#E2E8F0",
        bubble_btn_text="#1E293B",
        bubble_accent_bg="#2563EB",
        bubble_accent_text="#FFFFFF",
        bubble_engine_text="#94A3B8",
        win_bg="#F8FAFC",
        win_surface="#FFFFFF",
        win_text="#0F172A",
        win_muted="#64748B",
        win_border="#CBD5E1",
        win_radius=8,
        win_input_bg="#FFFFFF",
        win_input_border="#CBD5E1",
        win_input_focus="#3B82F6",
        win_btn_bg="#E2E8F0",
        win_btn_hover="#CBD5E1",
        win_btn_text="#0F172A",
        win_primary_bg="#2563EB",
        win_primary_hover="#1D4ED8",
        win_primary_text="#FFFFFF",
        win_tab_bg="#E2E8F0",
        win_tab_selected_bg="#FFFFFF",
        win_tab_selected_text="#2563EB",
        win_sep="#E2E8F0",
    ),
    "macos": ThemeSpec(
        id="macos",
        name="macOS 风格",
        subtitle="苹果磨砂半透明胶囊条 + 红黄绿三色点 + 系统蓝",
        badge="",
        swatches=("#F2F2F7", "#007AFF", "#FFFFFF"),
        bar_bg="rgba(246, 246, 249, 242)",
        bar_border="rgba(60, 60, 67, 46)",
        bar_border_width="1px",
        bar_radius=14,
        bar_text="#1D1D1F",
        bar_muted="#6E6E73",
        bar_sep="rgba(60, 60, 67, 40)",
        bar_btn_bg="rgba(0, 0, 0, 14)",
        bar_btn_hover="rgba(0, 0, 0, 26)",
        bar_btn_radius=8,
        bar_accent_bg="#007AFF",
        bar_accent_hover="#0062CC",
        bar_accent_text="#FFFFFF",
        bar_copy_bg="#34C759",
        bar_copy_hover="#248A3D",
        bar_copy_text="#FFFFFF",
        bar_record_bg="#FF3B30",
        bar_record_hover="#D70015",
        bar_record_text="#FFFFFF",
        bar_decor="macos_dots",
        sel_border="#007AFF",
        sel_handle_fill="#FFFFFF",
        sel_handle_border="#007AFF",
        pill_bg_rgba=(246, 246, 249, 240),
        pill_text="#1D1D1F",
        bubble_bg="rgba(250, 250, 253, 246)",
        bubble_border="rgba(60, 60, 67, 46)",
        bubble_border_width="1px",
        bubble_radius=14,
        bubble_orig_text="#6E6E73",
        bubble_edit_bg="#FFFFFF",
        bubble_edit_border="#E5E5EA",
        bubble_edit_text="#1D1D1F",
        bubble_btn_bg="#ECECF0",
        bubble_btn_hover="#DCDCE2",
        bubble_btn_text="#1D1D1F",
        bubble_accent_bg="#007AFF",
        bubble_accent_text="#FFFFFF",
        bubble_engine_text="#8E8E93",
        win_bg="#F5F5F7",
        win_surface="#FFFFFF",
        win_text="#1D1D1F",
        win_muted="#6E6E73",
        win_border="#D2D2D7",
        win_radius=10,
        win_input_bg="#FFFFFF",
        win_input_border="#D2D2D7",
        win_input_focus="#007AFF",
        win_btn_bg="#E8E8ED",
        win_btn_hover="#D8D8DF",
        win_btn_text="#1D1D1F",
        win_primary_bg="#007AFF",
        win_primary_hover="#0062CC",
        win_primary_text="#FFFFFF",
        win_tab_bg="#E8E8ED",
        win_tab_selected_bg="#FFFFFF",
        win_tab_selected_text="#007AFF",
        win_sep="#E5E5EA",
    ),
    "christmas": ThemeSpec(
        id="christmas",
        name="圣诞限定",
        subtitle="松针深绿 + 暖金描边 + 圣诞红 + 奶油雪白窗口",
        badge="🎄",
        swatches=("#143528", "#C81E2B", "#D9A441"),
        bar_bg="#143528",
        bar_border="#D9A441",
        bar_border_width="1.5px",
        bar_radius=11,
        bar_text="#FEF9EC",
        bar_muted="#C9DBC8",
        bar_sep="#2B5B46",
        bar_btn_bg="#1F4D3A",
        bar_btn_hover="#2A634C",
        bar_btn_radius=6,
        bar_accent_bg="#C81E2B",
        bar_accent_hover="#A61722",
        bar_accent_text="#FFFDF7",
        bar_copy_bg="#2E8B57",
        bar_copy_hover="#246E45",
        bar_copy_text="#FFFDF7",
        bar_record_bg="#C81E2B",
        bar_record_hover="#9E1620",
        bar_record_text="#FFFDF7",
        bar_decor="christmas_tree",
        sel_border="#D9A441",
        sel_handle_fill="#C81E2B",
        sel_handle_border="#FEF9EC",
        pill_bg_rgba=(20, 53, 40, 232),
        pill_text="#FEF3C7",
        bubble_bg="#FFFBF2",
        bubble_border="#D9A441",
        bubble_border_width="1.5px",
        bubble_radius=12,
        bubble_orig_text="#7A5B2B",
        bubble_edit_bg="#FFFFFF",
        bubble_edit_border="#EADBC0",
        bubble_edit_text="#1D3327",
        bubble_btn_bg="#F3E9D6",
        bubble_btn_hover="#E8D8BA",
        bubble_btn_text="#1D3327",
        bubble_accent_bg="#C81E2B",
        bubble_accent_text="#FFFDF7",
        bubble_engine_text="#9C7A3C",
        win_bg="#FBF6EC",
        win_surface="#FFFDF8",
        win_text="#1B3327",
        win_muted="#6E6555",
        win_border="#E2CFA9",
        win_radius=10,
        win_input_bg="#FFFFFF",
        win_input_border="#DFCA9F",
        win_input_focus="#C81E2B",
        win_btn_bg="#EFE4CE",
        win_btn_hover="#E2D1B3",
        win_btn_text="#1B3327",
        win_primary_bg="#C81E2B",
        win_primary_hover="#A61722",
        win_primary_text="#FFFDF7",
        win_tab_bg="#EFE4CE",
        win_tab_selected_bg="#FFFDF8",
        win_tab_selected_text="#C81E2B",
        win_sep="#E8D9BC",
    ),
    "minimal_white": ThemeSpec(
        id="minimal_white",
        name="极简白",
        subtitle="纯白通透悬浮条 + 利落炭黑强调，干净克制",
        badge="◻",
        swatches=("#FFFFFF", "#18181B", "#E4E4E7"),
        bar_bg="#FFFFFF",
        bar_border="#E4E4E7",
        bar_border_width="1px",
        bar_radius=10,
        bar_text="#18181B",
        bar_muted="#71717A",
        bar_sep="#E4E4E7",
        bar_btn_bg="#F4F4F5",
        bar_btn_hover="#E4E4E7",
        bar_btn_radius=6,
        bar_accent_bg="#18181B",
        bar_accent_hover="#3F3F46",
        bar_accent_text="#FFFFFF",
        bar_copy_bg="#18181B",
        bar_copy_hover="#3F3F46",
        bar_copy_text="#FFFFFF",
        bar_record_bg="#EF4444",
        bar_record_hover="#DC2626",
        bar_record_text="#FFFFFF",
        bar_decor="",
        sel_border="#18181B",
        sel_handle_fill="#FFFFFF",
        sel_handle_border="#18181B",
        pill_bg_rgba=(255, 255, 255, 238),
        pill_text="#18181B",
        bubble_bg="#FFFFFF",
        bubble_border="#E4E4E7",
        bubble_border_width="1px",
        bubble_radius=10,
        bubble_orig_text="#71717A",
        bubble_edit_bg="#FAFAFA",
        bubble_edit_border="#E4E4E7",
        bubble_edit_text="#18181B",
        bubble_btn_bg="#F4F4F5",
        bubble_btn_hover="#E4E4E7",
        bubble_btn_text="#18181B",
        bubble_accent_bg="#18181B",
        bubble_accent_text="#FFFFFF",
        bubble_engine_text="#A1A1AA",
        win_bg="#FFFFFF",
        win_surface="#FAFAFA",
        win_text="#18181B",
        win_muted="#71717A",
        win_border="#E4E4E7",
        win_radius=8,
        win_input_bg="#FFFFFF",
        win_input_border="#D4D4D8",
        win_input_focus="#18181B",
        win_btn_bg="#F4F4F5",
        win_btn_hover="#E4E4E7",
        win_btn_text="#18181B",
        win_primary_bg="#18181B",
        win_primary_hover="#3F3F46",
        win_primary_text="#FFFFFF",
        win_tab_bg="#F4F4F5",
        win_tab_selected_bg="#FFFFFF",
        win_tab_selected_text="#18181B",
        win_sep="#E4E4E7",
    ),
}

THEME_ORDER: tuple[str, ...] = ("default", "macos", "christmas", "minimal_white")


def get_theme(theme_id: str | None) -> ThemeSpec:
    tid = (theme_id or "default").strip().lower()
    return THEMES.get(tid, THEMES["default"])


def build_floating_bar_qss(
    theme: ThemeSpec,
    *,
    ghost_buttons: bool = True,
    btn_padding: str = "5px 9px",
) -> str:
    """生成悬浮工具条 QSS（适用于截图底栏、录屏控制条、录完条、原位译图条及预览条）。"""
    base_btn_bg = "transparent" if ghost_buttons else theme.bar_btn_bg
    return f"""
        QFrame#floatingBar {{
            background-color: {theme.bar_bg};
            border: {theme.bar_border_width} solid {theme.bar_border};
            border-radius: {theme.bar_radius}px;
        }}
        QLabel {{
            color: {theme.bar_text};
            background: transparent;
            font-family: "Microsoft YaHei UI";
            font-size: 12px;
        }}
        QLabel#mutedLbl {{
            color: {theme.bar_muted};
            font-size: 11px;
        }}
        QPushButton {{
            background-color: {base_btn_bg};
            color: {theme.bar_text};
            border: none;
            border-radius: {theme.bar_btn_radius}px;
            padding: {btn_padding};
            font-family: "Microsoft YaHei UI";
            font-size: 12px;
        }}
        QPushButton:hover {{
            background-color: {theme.bar_btn_hover};
        }}
        QPushButton:checked {{
            background-color: {theme.bar_accent_bg};
            color: {theme.bar_accent_text};
        }}
        QPushButton#btnTranslate {{
            background-color: {theme.bar_accent_bg};
            color: {theme.bar_accent_text};
            font-weight: 600;
        }}
        QPushButton#btnTranslate:hover {{
            background-color: {theme.bar_accent_hover};
        }}
        QPushButton#btnCopy, QPushButton#copyBtn {{
            background-color: {theme.bar_copy_bg};
            color: {theme.bar_copy_text};
            font-weight: 600;
        }}
        QPushButton#btnCopy:hover, QPushButton#copyBtn:hover {{
            background-color: {theme.bar_copy_hover};
        }}
        QPushButton#btnRecord, QPushButton#stopBtn {{
            background-color: {theme.bar_record_bg};
            color: {theme.bar_record_text};
            font-weight: 600;
        }}
        QPushButton#btnRecord:hover, QPushButton#stopBtn:hover {{
            background-color: {theme.bar_record_hover};
        }}
    """


def build_popup_bubble_qss(theme: ThemeSpec) -> str:
    """生成划词翻译气泡 QSS。"""
    return f"""
        QFrame#card {{
            background-color: {theme.bubble_bg};
            border: {theme.bubble_border_width} solid {theme.bubble_border};
            border-radius: {theme.bubble_radius}px;
        }}
        QLabel#origLbl {{
            color: {theme.bubble_orig_text};
            background: transparent;
            font-family: "Microsoft YaHei UI";
            font-size: 13px;
            font-weight: 500;
            padding: 2px 4px;
        }}
        QTextEdit {{
            background-color: {theme.bubble_edit_bg};
            color: {theme.bubble_edit_text};
            border: 1px solid {theme.bubble_edit_border};
            border-radius: {max(6, theme.bubble_radius - 4)}px;
            padding: 6px 8px;
            font-family: "Microsoft YaHei UI";
            font-size: 15px;
        }}
        QPushButton {{
            background-color: {theme.bubble_btn_bg};
            color: {theme.bubble_btn_text};
            border: none;
            border-radius: {theme.bar_btn_radius}px;
            padding: 4px 8px;
            font-family: "Microsoft YaHei UI";
            font-size: 12px;
        }}
        QPushButton:hover {{ background-color: {theme.bubble_btn_hover}; }}
        QPushButton:checked {{
            background-color: {theme.bubble_accent_bg};
            color: {theme.bubble_accent_text};
        }}
        QLabel#engineLbl {{
            color: {theme.bubble_engine_text};
            background: transparent;
            font-family: "Microsoft YaHei UI";
            font-size: 11px;
        }}
    """


def build_phonetic_bar_qss(theme: ThemeSpec, *, surface: str = "bubble") -> str:
    """生成独立音标条 QSS（适配划词气泡与翻译小窗，专为 IPA 音标字形优化字体与间距）。"""
    if surface == "window":
        bg = theme.win_surface
        border = theme.win_border
        radius = max(6, theme.win_radius - 1)
        text_color = theme.win_text
        muted_color = theme.win_muted
        btn_bg = theme.win_btn_bg
        btn_hover = theme.win_btn_hover
        btn_text = theme.win_text
        accent = theme.win_primary_bg
        accent_text = theme.win_primary_text
        ipa_size = "16px"
    else:
        bg = theme.bubble_edit_bg
        border = theme.bubble_edit_border
        radius = max(6, theme.bubble_radius - 4)
        text_color = theme.bubble_edit_text
        muted_color = theme.bubble_orig_text
        btn_bg = theme.bubble_btn_bg
        btn_hover = theme.bubble_btn_hover
        btn_text = theme.bubble_btn_text
        accent = theme.bubble_accent_bg
        accent_text = theme.bubble_accent_text
        ipa_size = "15px"

    return f"""
        QFrame#phoneticBar {{
            background-color: {bg};
            border: 1px solid {border};
            border-radius: {radius}px;
        }}
        QLabel#phoneticTag {{
            background-color: {btn_bg};
            color: {muted_color};
            border-radius: 4px;
            padding: 2px 6px;
            font-family: "Microsoft YaHei UI";
            font-size: 11px;
            font-weight: 600;
        }}
        QPushButton#phoneticSpeakBtn {{
            background-color: {btn_bg};
            color: {btn_text};
            border: none;
            border-radius: 5px;
            padding: 3px 8px;
            font-family: "Microsoft YaHei UI";
            font-size: 12px;
            font-weight: 600;
        }}
        QPushButton#phoneticSpeakBtn:hover, QPushButton#phoneticSpeakBtn:checked {{
            background-color: {accent};
            color: {accent_text};
        }}
        QLabel#phoneticIpa {{
            color: {text_color};
            background: transparent;
            font-family: "Segoe UI", "Arial", "Lucida Sans Unicode", "Microsoft YaHei UI";
            font-size: {ipa_size};
            letter-spacing: 0.4px;
            padding: 0 2px;
        }}
        QLabel#phoneticSep {{
            color: {muted_color};
            background: transparent;
            font-size: 11px;
        }}
    """


def build_main_window_qss(theme: ThemeSpec) -> str:
    """生成翻译小窗 QSS。"""
    return f"""
        QWidget {{
            background-color: {theme.win_bg};
            color: {theme.win_text};
            font-family: "Microsoft YaHei UI";
            font-size: 13px;
        }}
        QTextEdit {{
            background-color: {theme.win_input_bg};
            color: {theme.win_text};
            border: 1px solid {theme.win_input_border};
            border-radius: {theme.win_radius}px;
            padding: 8px;
            font-size: 15px;
        }}
        QTextEdit:focus {{ border: 1.5px solid {theme.win_input_focus}; }}
        QPushButton {{
            background-color: {theme.win_btn_bg};
            color: {theme.win_btn_text};
            border: none;
            border-radius: {max(6, theme.win_radius - 2)}px;
            padding: 6px 12px;
        }}
        QPushButton:hover {{ background-color: {theme.win_btn_hover}; }}
        QPushButton#primaryBtn {{
            background-color: {theme.win_primary_bg};
            color: {theme.win_primary_text};
            font-weight: 600;
        }}
        QPushButton#primaryBtn:hover {{ background-color: {theme.win_primary_hover}; }}
        QComboBox {{
            background-color: {theme.win_input_bg};
            color: {theme.win_text};
            border: 1px solid {theme.win_input_border};
            border-radius: {max(6, theme.win_radius - 2)}px;
            padding: 4px 8px;
        }}
        QLabel#mutedLbl {{ color: {theme.win_muted}; font-size: 12px; }}
        QLabel#tipLbl {{ color: {theme.win_muted}; font-size: 11px; }}
    """


def build_settings_dialog_qss(theme: ThemeSpec) -> str:
    """生成设置窗口 QSS。"""
    return f"""
        QDialog {{
            background-color: {theme.win_bg};
            color: {theme.win_text};
            font-family: "Microsoft YaHei UI";
            font-size: 13px;
        }}
        QTabWidget::pane {{
            border: 1px solid {theme.win_border};
            border-radius: {theme.win_radius}px;
            background: {theme.win_surface};
        }}
        QTabBar::tab {{
            background: {theme.win_tab_bg};
            color: {theme.win_text};
            padding: 7px 14px;
            margin-right: 4px;
            border-top-left-radius: {max(6, theme.win_radius - 2)}px;
            border-top-right-radius: {max(6, theme.win_radius - 2)}px;
        }}
        QTabBar::tab:selected {{
            background: {theme.win_tab_selected_bg};
            font-weight: 600;
            color: {theme.win_tab_selected_text};
        }}
        QWidget#tabPage {{
            background-color: {theme.win_surface};
            color: {theme.win_text};
        }}
        QLabel {{
            color: {theme.win_text};
            background: transparent;
        }}
        QCheckBox {{
            color: {theme.win_text};
            background: transparent;
        }}
        QPushButton {{
            background-color: {theme.win_btn_bg};
            color: {theme.win_btn_text};
            border: none;
            border-radius: {max(6, theme.win_radius - 2)}px;
            padding: 6px 12px;
        }}
        QPushButton:hover {{ background-color: {theme.win_btn_hover}; }}
        QPushButton#saveBtn {{
            background-color: {theme.win_primary_bg};
            color: {theme.win_primary_text};
            font-weight: 600;
            padding: 7px 20px;
        }}
        QPushButton#saveBtn:hover {{ background-color: {theme.win_primary_hover}; }}
        QLineEdit, QComboBox {{
            background: {theme.win_input_bg};
            color: {theme.win_text};
            border: 1px solid {theme.win_input_border};
            border-radius: {max(6, theme.win_radius - 2)}px;
            padding: 5px 8px;
        }}
        QLineEdit:focus, QComboBox:focus {{
            border: 1.5px solid {theme.win_input_focus};
        }}
    """


def build_bar_decor_widget(theme: ThemeSpec, parent):
    """根据主题在悬浮条左侧生成标志性小装饰（macOS 红黄绿三点 / 圣诞小树），其他主题返回 None。"""
    from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

    if theme.bar_decor == "macos_dots":
        box = QWidget(parent)
        box.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(box)
        lay.setContentsMargins(4, 0, 4, 0)
        lay.setSpacing(5)
        for color in ("#FF5F56", "#FFBD2E", "#27C93F"):
            dot = QLabel("", box)
            dot.setFixedSize(9, 9)
            dot.setStyleSheet(f"background-color: {color}; border-radius: 4px;")
            lay.addWidget(dot)
        return box

    if theme.bar_decor == "christmas_tree":
        lbl = QLabel("🎄", parent)
        lbl.setStyleSheet("background: transparent; font-size: 13px; padding: 0 2px;")
        return lbl

    return None
