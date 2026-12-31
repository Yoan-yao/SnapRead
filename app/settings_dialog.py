"""设置与自定义快捷键窗口：支持按键录制与 Windows 系统级冲突实时检测。"""

from __future__ import annotations

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .audio_recorder import list_capture_devices, test_mic_level
from .autostart import is_autostart_enabled, set_autostart_enabled
from .config import AppConfig, DEFAULT_CONFIG, HOTKEY_LABELS
from .hotkeys import HotkeyManager, HotkeyStatus, qt_event_to_hotkey_str
from .paths import RECORDINGS_DIR, SCREENSHOTS_DIR
from .screen_recorder import find_ffmpeg
from .sfx import play_sfx
from .theme import (
    THEMES,
    THEME_ORDER,
    ThemeSpec,
    build_bar_decor_widget,
    build_floating_bar_qss,
    build_popup_bubble_qss,
    build_settings_dialog_qss,
    get_theme,
)
from .translator import TranslatorEngine
from .tts_engine import TtsEngine

ZH_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓（女声，自然推荐）"),
    ("zh-CN-YunxiNeural", "云希（男声，清晰）"),
    ("zh-CN-XiaoyiNeural", "晓伊（女声，轻快）"),
    ("zh-CN-YunjianNeural", "云健（男声，沉稳）"),
]

EN_VOICES = [
    ("en-US-AriaNeural", "Aria（美式女声，推荐）"),
    ("en-US-GuyNeural", "Guy（美式男声）"),
    ("en-GB-SoniaNeural", "Sonia（英式女声）"),
]

JA_VOICES = [
    ("ja-JP-NanamiNeural", "Nanami（日语女声，推荐）"),
    ("ja-JP-KeitaNeural", "Keita（日语男声）"),
]

RATE_OPTIONS = [
    ("-20%", "较慢 (-20%)"),
    ("-10%", "稍慢 (-10%)"),
    ("+0%", "正常 (0%)"),
    ("+10%", "稍快 (+10%)"),
    ("+20%", "较快 (+20%)"),
    ("+35%", "快速 (+35%)"),
]

LLM_PRESETS = [
    ("custom", "选择常用平台快速填入...", "", ""),
    ("zhipu47", "智谱 BigModel（免费 glm-4.7-flash，推荐，国内直连）", "https://open.bigmodel.cn/api/paas/v4", "glm-4.7-flash"),
    ("zhipu4", "智谱 BigModel（免费 glm-4-flash，国内直连）", "https://open.bigmodel.cn/api/paas/v4", "glm-4-flash"),
    ("deepseek", "DeepSeek（高性价比推荐，国内直连）", "https://api.deepseek.com/v1", "deepseek-chat"),
    ("siliconflow", "硅基流动 SiliconFlow（国内直连）", "https://api.siliconflow.cn/v1", "Qwen/Qwen2.5-7B-Instruct"),
    ("dashscope", "阿里云百炼 DashScope（国内直连）", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-turbo"),
    ("gemini", "Google Gemini（OpenAI 兼容接口）", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
    ("ollama", "本地 Ollama（离线免费）", "http://127.0.0.1:11434/v1", "qwen2.5:7b"),
]


class HotkeyRecorderEdit(QLineEdit):
    """点击后直接按组合键即可录制的快捷键输入框，支持 Esc 取消、Backspace 清空。"""

    hotkey_changed = Signal(str)

    def __init__(self, initial: str = "", parent=None) -> None:
        super().__init__(parent)
        self._value = (initial or "").strip()
        self._recording = False
        self.setReadOnly(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedWidth(155)
        self._refresh_display()

    def value(self) -> str:
        return self._value

    def set_value(self, combo: str) -> None:
        self._value = (combo or "").strip()
        self._recording = False
        self._refresh_display()

    def _refresh_display(self) -> None:
        if self._recording:
            self.setText("请按下组合键...")
            self.setStyleSheet(
                "QLineEdit { background: #EFF6FF; border: 2px solid #2563EB; "
                "border-radius: 6px; padding: 5px; color: #1D4ED8; font-weight: 600; }"
            )
        else:
            self.setText(self._value if self._value else "点击设置")
            color = "#0F172A" if self._value else "#94A3B8"
            self.setStyleSheet(
                f"QLineEdit {{ background: #FFFFFF; border: 1px solid #CBD5E1; "
                f"border-radius: 6px; padding: 5px; color: {color}; font-weight: 600; }}"
            )

    def mousePressEvent(self, event) -> None:
        super().mousePressEvent(event)
        self._recording = True
        self._refresh_display()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if self._recording:
            self._recording = False
            self._refresh_display()

    def keyPressEvent(self, event) -> None:
        if not self._recording:
            return

        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._recording = False
            self._refresh_display()
            return

        if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete) and not event.modifiers():
            self._value = ""
            self._recording = False
            self._refresh_display()
            self.hotkey_changed.emit(self._value)
            return

        combo = qt_event_to_hotkey_str(key, event.modifiers())
        if combo:
            self._value = combo
            self._recording = False
            self._refresh_display()
            self.hotkey_changed.emit(self._value)


class _TestTranslateThread(QThread):
    result = Signal(bool, str)

    def __init__(self, translator: TranslatorEngine, draft_cfg: dict) -> None:
        super().__init__()
        self._translator = translator
        self._cfg = draft_cfg

    def run(self) -> None:
        try:
            res, used = self._translator.translate("Hello world", self._cfg, target_override="zh-Hans")
            self.result.emit(True, f"测试成功（{used}）：Hello world → {res}")
        except Exception as exc:
            self.result.emit(False, f"测试失败：{exc}")


class _TestMicThread(QThread):
    result = Signal(bool, str)

    def __init__(self, device_id: str, mic_gain: float) -> None:
        super().__init__()
        self._device_id = device_id
        self._mic_gain = mic_gain

    def run(self) -> None:
        try:
            ok, _raw_db, _boosted_db, msg = test_mic_level(
                device_id=self._device_id,
                mic_gain=self._mic_gain,
                duration_sec=1.8,
            )
            self.result.emit(ok, msg)
        except Exception as exc:
            self.result.emit(False, f"测麦异常：{exc}")


class SettingsDialog(QDialog):
    settings_saved = Signal()

    def __init__(
        self,
        cfg: AppConfig,
        hotkey_manager: HotkeyManager,
        translator: TranslatorEngine,
        tts_engine: TtsEngine,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._cfg = cfg
        self._hk_mgr = hotkey_manager
        self._translator = translator
        self._tts = tts_engine
        self._test_thread: _TestTranslateThread | None = None
        self._mic_test_thread: _TestMicThread | None = None
        self._selected_theme_id: str = cfg.theme_id
        self._theme_cards: dict[str, QFrame] = {}

        self.setWindowTitle("SnapRead 设置与快捷键")
        self.resize(670, 625)

        self._hk_edits: dict[str, HotkeyRecorderEdit] = {}
        self._hk_badges: dict[str, QLabel] = {}

        self._build_ui()
        self._apply_dialog_theme(self._selected_theme_id)
        self._validate_all_hotkeys()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(12)

        self._tabs = QTabWidget(self)
        self._tabs.addTab(self._build_hotkey_tab(), "快捷键（含冲突检测）")
        self._tabs.addTab(self._build_translator_tab(), "翻译引擎")
        self._tabs.addTab(self._build_tts_ocr_tab(), "OCR 与朗读")
        self._tabs.addTab(self._build_record_general_tab(), "截图 · 录屏 · 自启")
        self._tabs.addTab(self._build_theme_tab(), "🎨 外观主题")
        root.addWidget(self._tabs, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        bottom.addWidget(btn_cancel)

        btn_save = QPushButton("保存并立即生效", self)
        btn_save.setObjectName("saveBtn")
        btn_save.clicked.connect(self._on_save)
        bottom.addWidget(btn_save)
        root.addLayout(bottom)

    def _build_hotkey_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        tip = QLabel(
            "点击输入框后直接按下想要的组合键（例如 Ctrl+Shift+A、Alt+1、F4）。\n"
            "系统会实时向 Windows 检测是否被微信、QQ、浏览器或其他工具占用，冲突会立刻标红提示。",
            page,
        )
        tip.setStyleSheet("color: #475569; font-size: 12px;")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        for action, label_text in HOTKEY_LABELS.items():
            row = QHBoxLayout()
            row.setSpacing(8)

            lbl = QLabel(label_text, page)
            lbl.setFixedWidth(160)
            row.addWidget(lbl)

            edit = HotkeyRecorderEdit(self._cfg.hotkeys.get(action, ""), page)
            edit.hotkey_changed.connect(lambda _v, _a=action: self._validate_all_hotkeys())
            self._hk_edits[action] = edit
            row.addWidget(edit)

            btn_clear = QPushButton("清空", page)
            btn_clear.setFixedWidth(48)
            btn_clear.clicked.connect(lambda _c=False, a=action: self._clear_hotkey(a))
            row.addWidget(btn_clear)

            badge = QLabel("", page)
            badge.setWordWrap(True)
            self._hk_badges[action] = badge
            row.addWidget(badge, 1)

            lay.addLayout(row)

            if action == "selection_tts":
                tts_hint = QLabel(
                    "提示：朗读完后无需重新划词，直接再按一次该快捷键即可重读上次内容。",
                    page,
                )
                tts_hint.setStyleSheet(
                    "color: #64748B; font-size: 11px; padding-left: 168px;"
                )
                tts_hint.setWordWrap(True)
                lay.addWidget(tts_hint)

        lay.addStretch(1)

        foot = QHBoxLayout()
        btn_recheck = QPushButton("🔄 重新检测系统冲突", page)
        btn_recheck.clicked.connect(self._validate_all_hotkeys)
        foot.addWidget(btn_recheck)

        btn_reset = QPushButton("恢复默认快捷键", page)
        btn_reset.clicked.connect(self._reset_default_hotkeys)
        foot.addWidget(btn_reset)
        foot.addStretch(1)
        lay.addLayout(foot)

        return page

    def _build_translator_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        self._provider_combo = QComboBox(page)
        providers = [
            ("auto", "自动（Bing 免费优先，失败切 Google，免 Key）"),
            ("bing", "仅 Bing 免费翻译（免 Key）"),
            ("google", "仅 Google 免费翻译（免 Key）"),
            ("openai", "OpenAI 兼容接口（DeepSeek / Gemini / 智谱 / Ollama）"),
        ]
        cur_p = self._cfg.translator.get("provider", "auto")
        for idx, (val, text) in enumerate(providers):
            self._provider_combo.addItem(text, val)
            if val == cur_p:
                self._provider_combo.setCurrentIndex(idx)
        self._provider_combo.currentIndexChanged.connect(self._toggle_openai_fields)
        form.addRow("翻译引擎：", self._provider_combo)

        self._target_combo = QComboBox(page)
        targets = [
            ("auto", "自动（中文→英文，外文→简体中文）"),
            ("zh-Hans", "总是译为简体中文"),
            ("en", "总是译为英语"),
            ("ja", "总是译为日语"),
            ("ko", "总是译为韩语"),
        ]
        cur_t = self._cfg.translator.get("target_lang", "auto")
        for idx, (val, text) in enumerate(targets):
            self._target_combo.addItem(text, val)
            if val == cur_t:
                self._target_combo.setCurrentIndex(idx)
        form.addRow("目标语言：", self._target_combo)

        self._chk_phonetics = QCheckBox(
            "小窗与划词翻译显示音标（支持点击朗读美/英音）",
            page,
        )
        self._chk_phonetics.setChecked(bool(self._cfg.translator.get("show_phonetics", True)))
        form.addRow("音标辅助：", self._chk_phonetics)

        self._openai_frame = QFrame(page)
        oa_form = QFormLayout(self._openai_frame)
        oa_form.setContentsMargins(0, 6, 0, 0)
        oa_form.setSpacing(8)

        self._preset_combo = QComboBox(self._openai_frame)
        for pid, label, url, model in LLM_PRESETS:
            self._preset_combo.addItem(label, (pid, url, model))
        self._preset_combo.currentIndexChanged.connect(self._apply_llm_preset)
        oa_form.addRow("快速预设：", self._preset_combo)

        self._oa_url = QLineEdit(self._cfg.translator.get("openai_base_url", ""), self._openai_frame)
        self._oa_url.setPlaceholderText("例如 https://open.bigmodel.cn/api/paas/v4")
        oa_form.addRow("API Base URL：", self._oa_url)

        key_row = QHBoxLayout()
        self._oa_key = QLineEdit(self._cfg.translator.get("openai_api_key", ""), self._openai_frame)
        self._oa_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._oa_key.setPlaceholderText("粘贴你的大模型 API Key")
        key_row.addWidget(self._oa_key, 1)

        self._btn_eye = QPushButton("显示", self._openai_frame)
        self._btn_eye.setCheckable(True)
        self._btn_eye.setFixedWidth(52)
        self._btn_eye.toggled.connect(self._toggle_key_visibility)
        key_row.addWidget(self._btn_eye)
        oa_form.addRow("API Key：", key_row)

        self._oa_model = QLineEdit(self._cfg.translator.get("openai_model", ""), self._openai_frame)
        self._oa_model.setPlaceholderText("例如 glm-4.7-flash / deepseek-chat")
        oa_form.addRow("模型名称：", self._oa_model)

        self._chk_no_think = QCheckBox(
            "关闭深度思考模式（GLM-4.7-Flash 等支持关闭思考的模型翻译更快）",
            self._openai_frame,
        )
        self._chk_no_think.setChecked(bool(self._cfg.translator.get("disable_thinking", True)))
        oa_form.addRow("", self._chk_no_think)

        self._chk_explain = QCheckBox(
            "划词/主窗翻译附带词性、专业术语与用法解释（原位截图保持精炼不撑框）",
            self._openai_frame,
        )
        self._chk_explain.setChecked(bool(self._cfg.translator.get("explain_terms", True)))
        oa_form.addRow("", self._chk_explain)

        sec_tip = QLabel(
            "🔒 安全保护：API Key 将通过 Windows 系统 DPAPI 加密后存入本项目 config.json，不以明文保存。",
            self._openai_frame,
        )
        sec_tip.setWordWrap(True)
        sec_tip.setStyleSheet("color: #15803D; font-size: 11px;")
        oa_form.addRow("", sec_tip)

        lay.addLayout(form)
        lay.addWidget(self._openai_frame)

        test_row = QHBoxLayout()
        self._btn_test_tr = QPushButton("测试当前翻译配置", page)
        self._btn_test_tr.clicked.connect(self._run_translate_test)
        test_row.addWidget(self._btn_test_tr)

        self._test_tr_lbl = QLabel("", page)
        self._test_tr_lbl.setWordWrap(True)
        test_row.addWidget(self._test_tr_lbl, 1)
        lay.addLayout(test_row)

        lay.addStretch(1)
        self._toggle_openai_fields()
        return page

    def _build_tts_ocr_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        self._chk_merge = QCheckBox("智能合并同一段落的多行文字（推荐开启，原位翻译更通顺）", page)
        self._chk_merge.setChecked(bool(self._cfg.ocr.get("merge_paragraphs", True)))
        form.addRow("本地 OCR：", self._chk_merge)

        self._tts_engine_combo = QComboBox(page)
        engines = [
            ("edge", "Edge TTS（免费自然人声，断网自动回退本地语音）"),
            ("windows", "仅 Windows 本地语音（纯离线）"),
        ]
        cur_e = self._cfg.tts.get("engine", "edge")
        for idx, (val, label) in enumerate(engines):
            self._tts_engine_combo.addItem(label, val)
            if val == cur_e:
                self._tts_engine_combo.setCurrentIndex(idx)
        self._tts_engine_combo.currentIndexChanged.connect(self._toggle_tts_voice_fields)
        form.addRow("朗读引擎：", self._tts_engine_combo)

        self._voice_zh = QComboBox(page)
        for idx, (val, label) in enumerate(ZH_VOICES):
            self._voice_zh.addItem(label, val)
            if val == self._cfg.tts.get("voice_zh"):
                self._voice_zh.setCurrentIndex(idx)
        form.addRow("中文音色：", self._voice_zh)

        self._voice_en = QComboBox(page)
        for idx, (val, label) in enumerate(EN_VOICES):
            self._voice_en.addItem(label, val)
            if val == self._cfg.tts.get("voice_en"):
                self._voice_en.setCurrentIndex(idx)
        form.addRow("英文音色：", self._voice_en)

        self._voice_ja = QComboBox(page)
        for idx, (val, label) in enumerate(JA_VOICES):
            self._voice_ja.addItem(label, val)
            if val == self._cfg.tts.get("voice_ja"):
                self._voice_ja.setCurrentIndex(idx)
        form.addRow("日语音色：", self._voice_ja)

        self._rate_combo = QComboBox(page)
        cur_r = self._cfg.tts.get("rate", "+0%")
        for idx, (val, label) in enumerate(RATE_OPTIONS):
            self._rate_combo.addItem(label, val)
            if val == cur_r:
                self._rate_combo.setCurrentIndex(idx)
        form.addRow("朗读语速：", self._rate_combo)

        self._tts_voice_tip = QLabel("", page)
        self._tts_voice_tip.setStyleSheet("color: #64748B; font-size: 11px;")
        form.addRow("", self._tts_voice_tip)

        lay.addLayout(form)

        row = QHBoxLayout()
        btn_preview = QPushButton("🔊 试听朗读效果", page)
        btn_preview.clicked.connect(self._preview_tts)
        row.addWidget(btn_preview)

        btn_stop = QPushButton("⏹ 停止试听", page)
        btn_stop.clicked.connect(self._tts.stop)
        row.addWidget(btn_stop)
        row.addStretch(1)
        lay.addLayout(row)

        lay.addStretch(1)
        self._toggle_tts_voice_fields()
        return page

    def _build_record_general_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")

        page = QWidget()
        page.setObjectName("tabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        # 开机自启区块
        self._chk_autostart = QCheckBox("开机自动启动 SnapRead（静默驻留右下角托盘）", page)
        self._chk_autostart.setChecked(is_autostart_enabled())
        lay.addWidget(self._chk_autostart)

        auto_tip = QLabel(
            "默认关闭。勾选后仅写入当前 Windows 用户的启动项（无需管理员权限）；"
            "取消勾选或准备删除本文件夹前取消它，即可立刻移除启动项。",
            page,
        )
        auto_tip.setWordWrap(True)
        auto_tip.setStyleSheet("color: #64748B; font-size: 12px; margin-left: 22px;")
        lay.addWidget(auto_tip)

        sep = QFrame(page)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("background-color: #E2E8F0;")
        lay.addWidget(sep)

        # 截图保存设置区块
        shot_title = QLabel("截图保存设置（底栏「✓ 复制」进剪贴板，「💾 保存」或 Ctrl+S 存文件）", page)
        shot_title.setStyleSheet("font-weight: 600; color: #1E293B;")
        lay.addWidget(shot_title)

        shot_form = QFormLayout()
        shot_form.setSpacing(8)
        shot_cfg = self._cfg.screenshot

        self._shot_mode = QComboBox(page)
        mode_opts = [
            ("ask", "弹窗另存为（自由选目录与格式 PNG/JPG，类似微信）"),
            ("auto", "一键静默保存到默认目录（免弹窗，极速保存）"),
        ]
        cur_mode = shot_cfg.get("save_mode", "ask")
        for idx, (val, label) in enumerate(mode_opts):
            self._shot_mode.addItem(label, val)
            if val == cur_mode:
                self._shot_mode.setCurrentIndex(idx)
        shot_form.addRow("点击保存时：", self._shot_mode)

        self._chk_also_save = QCheckBox("点击「✓ 复制」到剪贴板时，同时自动保存一份 PNG 到截图目录", page)
        self._chk_also_save.setChecked(bool(shot_cfg.get("also_save_on_copy", False)))
        shot_form.addRow("", self._chk_also_save)

        sdir_row = QHBoxLayout()
        self._shot_dir = QLineEdit(shot_cfg.get("save_dir", ""), page)
        self._shot_dir.setPlaceholderText(f"留空默认保存至：{SCREENSHOTS_DIR}")
        sdir_row.addWidget(self._shot_dir, 1)

        btn_sbrowse = QPushButton("浏览...", page)
        btn_sbrowse.clicked.connect(self._choose_shot_dir)
        sdir_row.addWidget(btn_sbrowse)

        btn_sdef = QPushButton("默认", page)
        btn_sdef.clicked.connect(lambda: self._shot_dir.clear())
        sdir_row.addWidget(btn_sdef)
        shot_form.addRow("截图目录：", sdir_row)
        lay.addLayout(shot_form)

        sep2 = QFrame(page)
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet("background-color: #E2E8F0;")
        lay.addWidget(sep2)

        # 区域录屏区块
        rec_title = QLabel("区域录屏设置（按截图快捷键框选区域后，点击底栏「⏺ 录屏」即可开始）", page)
        rec_title.setStyleSheet("font-weight: 600; color: #1E293B;")
        lay.addWidget(rec_title)

        form = QFormLayout()
        form.setSpacing(10)

        rec_cfg = self._cfg.recorder

        self._rec_fmt = QComboBox(page)
        fmt_opts = [
            ("mp4", "MP4 视频（推荐，画质清晰、支持长时间录制）"),
            ("gif", "GIF 动图（适合短演示，文件小、方便直接贴聊天）"),
        ]
        cur_fmt = rec_cfg.get("format", "mp4")
        for idx, (val, label) in enumerate(fmt_opts):
            self._rec_fmt.addItem(label, val)
            if val == cur_fmt:
                self._rec_fmt.setCurrentIndex(idx)
        self._rec_fmt.currentIndexChanged.connect(self._toggle_rec_audio_fields)
        form.addRow("输出格式：", self._rec_fmt)

        audio_row = QHBoxLayout()
        audio_row.setSpacing(12)
        self._chk_sys_audio = QCheckBox("系统声音（内录）", page)
        self._chk_sys_audio.setChecked(bool(rec_cfg.get("record_system_audio", True)))
        self._chk_sys_audio.toggled.connect(self._toggle_rec_audio_fields)
        audio_row.addWidget(self._chk_sys_audio)

        self._chk_mic_audio = QCheckBox("麦克风（人声）", page)
        self._chk_mic_audio.setChecked(bool(rec_cfg.get("record_mic_audio", False)))
        self._chk_mic_audio.toggled.connect(self._toggle_rec_audio_fields)
        audio_row.addWidget(self._chk_mic_audio)

        self._chk_duck_sys = QCheckBox("说话时自动压低系统音", page)
        self._chk_duck_sys.setChecked(bool(rec_cfg.get("duck_system_audio", True)))
        self._chk_duck_sys.setToolTip("同时录系统声音与麦克风时，开口说话自动平滑降低背景音，避免人声被盖住")
        audio_row.addWidget(self._chk_duck_sys)
        audio_row.addStretch(1)
        form.addRow("录制声音：", audio_row)

        mic_dev_row = QHBoxLayout()
        mic_dev_row.setSpacing(6)
        self._mic_dev_combo = QComboBox(page)
        cap_devs = list_capture_devices()
        default_name = next((name for _did, name, is_def in cap_devs if is_def), "系统默认")
        self._mic_dev_combo.addItem(f"跟随系统默认（{default_name}）", "")
        cur_mic_id = str(rec_cfg.get("mic_device_id", "") or "").strip()
        for did, name, is_def in cap_devs:
            label = f"{name}（默认）" if is_def else name
            self._mic_dev_combo.addItem(label, did)
            if did == cur_mic_id:
                self._mic_dev_combo.setCurrentIndex(self._mic_dev_combo.count() - 1)
        mic_dev_row.addWidget(self._mic_dev_combo, 1)

        self._btn_test_mic = QPushButton("🎙 测麦", page)
        self._btn_test_mic.setToolTip("点击后正常说话约 2 秒，实时检测麦克风电平是否足够清晰")
        self._btn_test_mic.clicked.connect(self._run_mic_test)
        mic_dev_row.addWidget(self._btn_test_mic)
        form.addRow("麦克风设备：", mic_dev_row)

        vol_row = QHBoxLayout()
        vol_row.setSpacing(8)
        vol_row.addWidget(QLabel("系统音量：", page))
        self._sys_vol_combo = QComboBox(page)
        sys_vol_opts = [
            (1.0, "100%（原声）"),
            (0.8, "80%（推荐兼顾人声）"),
            (0.6, "60%（柔和背景音）"),
            (0.4, "40%（低背景音）"),
            (0.25, "25%（极低背景音）"),
        ]
        cur_svol = float(rec_cfg.get("system_volume", 1.0))
        best_sv_idx = min(range(len(sys_vol_opts)), key=lambda i: abs(sys_vol_opts[i][0] - cur_svol))
        for val, label in sys_vol_opts:
            self._sys_vol_combo.addItem(label, val)
        self._sys_vol_combo.setCurrentIndex(best_sv_idx)
        vol_row.addWidget(self._sys_vol_combo, 1)

        vol_row.addWidget(QLabel("麦克风增益：", page))
        self._mic_gain_combo = QComboBox(page)
        mic_gain_opts = [
            (1.0, "原声 (0 dB)"),
            (2.0, "适中 (+6 dB)"),
            (3.2, "清晰 (+10 dB，推荐)"),
            (5.0, "强力 (+14 dB)"),
            (8.0, "超强 (+18 dB)"),
        ]
        cur_mgain = float(rec_cfg.get("mic_gain", 3.2))
        best_mg_idx = min(range(len(mic_gain_opts)), key=lambda i: abs(mic_gain_opts[i][0] - cur_mgain))
        for val, label in mic_gain_opts:
            self._mic_gain_combo.addItem(label, val)
        self._mic_gain_combo.setCurrentIndex(best_mg_idx)
        vol_row.addWidget(self._mic_gain_combo, 1)
        form.addRow("音量平衡：", vol_row)

        self._rec_audio_tip = QLabel("", page)
        self._rec_audio_tip.setWordWrap(True)
        self._rec_audio_tip.setStyleSheet("color: #64748B; font-size: 11px;")
        form.addRow("", self._rec_audio_tip)

        self._rec_fps = QComboBox(page)
        fps_opts = [(15, "15 FPS（省体积）"), (24, "24 FPS（流畅推荐）"), (30, "30 FPS（高流畅）")]
        cur_fps = int(rec_cfg.get("fps", 24))
        for idx, (val, label) in enumerate(fps_opts):
            self._rec_fps.addItem(label, val)
            if val == cur_fps:
                self._rec_fps.setCurrentIndex(idx)
        form.addRow("MP4 帧率：", self._rec_fps)

        self._rec_gif_fps = QComboBox(page)
        gif_opts = [(10, "10 FPS（更小体积）"), (12, "12 FPS（均衡推荐）"), (15, "15 FPS（更顺滑）")]
        cur_gfps = int(rec_cfg.get("gif_fps", 12))
        for idx, (val, label) in enumerate(gif_opts):
            self._rec_gif_fps.addItem(label, val)
            if val == cur_gfps:
                self._rec_gif_fps.setCurrentIndex(idx)
        form.addRow("GIF 帧率：", self._rec_gif_fps)

        self._chk_cursor = QCheckBox("录屏画面中显示鼠标光标", page)
        self._chk_cursor.setChecked(bool(rec_cfg.get("draw_cursor", True)))
        form.addRow("鼠标光标：", self._chk_cursor)

        dir_row = QHBoxLayout()
        self._rec_dir = QLineEdit(rec_cfg.get("save_dir", ""), page)
        self._rec_dir.setPlaceholderText(f"留空默认保存至：{RECORDINGS_DIR}")
        dir_row.addWidget(self._rec_dir, 1)

        btn_browse = QPushButton("浏览...", page)
        btn_browse.clicked.connect(self._choose_rec_dir)
        dir_row.addWidget(btn_browse)

        btn_def = QPushButton("默认", page)
        btn_def.clicked.connect(lambda: self._rec_dir.clear())
        dir_row.addWidget(btn_def)

        form.addRow("保存目录：", dir_row)
        lay.addLayout(form)
        lay.addStretch(1)
        self._toggle_rec_audio_fields()
        scroll.setWidget(page)
        return scroll

    def _build_theme_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        tip = QLabel(
            "选择一套喜欢的皮肤，悬浮工具条、划词气泡、原位翻译贴图、翻译小窗与设置窗口将同步切换，保存后即时生效。",
            page,
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color: #64748B; font-size: 12px;")
        lay.addWidget(tip)

        grid = QGridLayout()
        grid.setSpacing(10)
        for idx, tid in enumerate(THEME_ORDER):
            spec = THEMES[tid]
            card = self._create_theme_card(spec, page)
            self._theme_cards[tid] = card
            grid.addWidget(card, idx // 2, idx % 2)
        lay.addLayout(grid)

        preview_title = QLabel("实时样式预览（点击上方主题卡片即时切换）", page)
        preview_title.setStyleSheet("font-weight: 600; font-size: 12px;")
        lay.addWidget(preview_title)

        self._preview_stage = QFrame(page)
        self._preview_stage.setObjectName("previewStage")
        stage_lay = QVBoxLayout(self._preview_stage)
        stage_lay.setContentsMargins(14, 14, 14, 14)
        stage_lay.setSpacing(12)

        # 预览 1：悬浮工具条
        bar_wrap = QHBoxLayout()
        bar_wrap.addStretch(1)
        self._preview_bar = QFrame(self._preview_stage)
        self._preview_bar.setObjectName("floatingBar")
        self._preview_bar_lay = QHBoxLayout(self._preview_bar)
        self._preview_bar_lay.setContentsMargins(8, 5, 8, 5)
        self._preview_bar_lay.setSpacing(5)
        bar_wrap.addWidget(self._preview_bar)
        bar_wrap.addStretch(1)
        stage_lay.addLayout(bar_wrap)

        # 预览 2：划词翻译气泡
        bub_wrap = QHBoxLayout()
        bub_wrap.addStretch(1)
        self._preview_bubble = QFrame(self._preview_stage)
        self._preview_bubble.setObjectName("card")
        self._preview_bubble.setFixedWidth(340)
        bub_lay = QVBoxLayout(self._preview_bubble)
        bub_lay.setContentsMargins(10, 8, 10, 8)
        bub_lay.setSpacing(6)

        bub_top = QHBoxLayout()
        orig = QLabel("SnapRead · Screen Translate", self._preview_bubble)
        orig.setObjectName("origLbl")
        bub_top.addWidget(orig, 1)
        pin_btn = QPushButton("钉住", self._preview_bubble)
        pin_btn.setCheckable(True)
        pin_btn.setChecked(True)
        bub_top.addWidget(pin_btn)
        bub_lay.addLayout(bub_top)

        bub_body = QFrame(self._preview_bubble)
        bub_body.setObjectName("previewBubBody")
        bb_lay = QVBoxLayout(bub_body)
        bb_lay.setContentsMargins(8, 6, 8, 6)
        self._preview_bub_text = QLabel("轻盈顺手的桌面截图、翻译与录屏小工具。", bub_body)
        bb_lay.addWidget(self._preview_bub_text)
        bub_lay.addWidget(bub_body)

        bub_bot = QHBoxLayout()
        bub_bot.addWidget(QPushButton("🔊 读原文", self._preview_bubble))
        bub_bot.addWidget(QPushButton("读译文", self._preview_bubble))
        bub_bot.addWidget(QPushButton("复制译文", self._preview_bubble))
        bub_bot.addStretch(1)
        eng = QLabel("预览样式", self._preview_bubble)
        eng.setObjectName("engineLbl")
        bub_bot.addWidget(eng)
        bub_lay.addLayout(bub_bot)

        bub_wrap.addWidget(self._preview_bubble)
        bub_wrap.addStretch(1)
        stage_lay.addLayout(bub_wrap)

        lay.addWidget(self._preview_stage)

        sfx_row = QHBoxLayout()
        sfx_row.setSpacing(8)
        self._chk_sfx = QCheckBox(
            "开启操作反馈轻音效（截图复制/保存、原位翻译完成、录屏保存完成）",
            page,
        )
        self._chk_sfx.setChecked(self._cfg.sound_effects_enabled)
        sfx_row.addWidget(self._chk_sfx)
        sfx_row.addStretch(1)

        btn_test_sfx = QPushButton("🔊 试听", page)
        btn_test_sfx.clicked.connect(lambda: play_sfx("copy", True))
        sfx_row.addWidget(btn_test_sfx)
        lay.addLayout(sfx_row)

        lay.addStretch(1)
        return page

    def _create_theme_card(self, spec: ThemeSpec, parent: QWidget) -> QFrame:
        card = QFrame(parent)
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        card.setObjectName(f"themeCard_{spec.id}")
        card.mousePressEvent = lambda _e, tid=spec.id: self._select_theme(tid)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        title = QLabel(f"{spec.badge}  {spec.name}", card)
        title.setStyleSheet("font-weight: 600; font-size: 13px; background: transparent;")
        top.addWidget(title)
        top.addStretch(1)

        # 三色预览色块
        for color in spec.swatches:
            sw = QLabel("", card)
            sw.setFixedSize(16, 16)
            sw.setStyleSheet(
                f"background-color: {color}; border: 1px solid rgba(100,116,139,120); border-radius: 8px;"
            )
            top.addWidget(sw)
        lay.addLayout(top)

        desc = QLabel(spec.subtitle, card)
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #64748B; font-size: 11px; background: transparent;")
        lay.addWidget(desc)
        return card

    def _select_theme(self, theme_id: str) -> None:
        self._selected_theme_id = theme_id
        self._apply_dialog_theme(theme_id)

    def _apply_dialog_theme(self, theme_id: str) -> None:
        theme = get_theme(theme_id)
        self.setStyleSheet(build_settings_dialog_qss(theme))

        # 刷新四张主题卡片选中高亮
        for tid, card in self._theme_cards.items():
            selected = tid == theme.id
            border_color = theme.win_primary_bg if selected else theme.win_border
            border_w = "2px" if selected else "1px"
            bg = theme.win_input_bg if selected else theme.win_surface
            card.setStyleSheet(
                f"QFrame#themeCard_{tid} {{ "
                f"background-color: {bg}; "
                f"border: {border_w} solid {border_color}; "
                f"border-radius: {theme.win_radius}px; }}"
            )

        # 刷新预览区底板
        self._preview_stage.setStyleSheet(
            f"QFrame#previewStage {{ "
            f"background-color: {theme.win_bg}; "
            f"border: 1px dashed {theme.win_border}; "
            f"border-radius: {theme.win_radius}px; }}"
        )

        # 重建预览悬浮条内容（含 macOS 三色点或圣诞小树）
        while self._preview_bar_lay.count():
            item = self._preview_bar_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        decor = build_bar_decor_widget(theme, self._preview_bar)
        if decor is not None:
            self._preview_bar_lay.addWidget(decor)

        for text, obj_name in (
            ("□ 矩形", ""),
            ("↗ 箭头", ""),
            ("译 原位翻译", "btnTranslate"),
            ("⏺ 录屏", "btnRecord"),
            ("✓ 复制", "btnCopy"),
        ):
            btn = QPushButton(text, self._preview_bar)
            if obj_name:
                btn.setObjectName(obj_name)
            self._preview_bar_lay.addWidget(btn)

        self._preview_bar.setStyleSheet(build_floating_bar_qss(theme, ghost_buttons=True, btn_padding="4px 8px"))

        # 刷新预览气泡
        self._preview_bubble.setStyleSheet(
            build_popup_bubble_qss(theme)
            + f"""
            QFrame#previewBubBody {{
                background-color: {theme.bubble_edit_bg};
                border: 1px solid {theme.bubble_edit_border};
                border-radius: {max(6, theme.bubble_radius - 4)}px;
            }}
            """
        )
        self._preview_bub_text.setStyleSheet(
            f"color: {theme.bubble_edit_text}; background: transparent; font-size: 12px;"
        )

    def _toggle_rec_audio_fields(self) -> None:
        is_mp4 = self._rec_fmt.currentData() == "mp4"
        sys_on = is_mp4 and self._chk_sys_audio.isChecked()
        mic_on = is_mp4 and self._chk_mic_audio.isChecked()
        self._chk_sys_audio.setEnabled(is_mp4)
        self._chk_mic_audio.setEnabled(is_mp4)
        self._chk_duck_sys.setEnabled(sys_on and mic_on)
        self._mic_dev_combo.setEnabled(mic_on)
        self._btn_test_mic.setEnabled(mic_on)
        self._sys_vol_combo.setEnabled(sys_on)
        self._mic_gain_combo.setEnabled(mic_on)

        if not is_mp4:
            self._rec_audio_tip.setText("GIF 动图不支持音轨，切换为 MP4 即可录制系统声音与麦克风。")
            self._rec_audio_tip.setStyleSheet("color: #64748B; font-size: 11px;")
        elif find_ffmpeg():
            self._rec_audio_tip.setText(
                "已就绪：已内置人声居中+防爆音压缩；若觉得人声偏小可调高「麦克风增益」或点「🎙 测麦」检查。"
            )
            self._rec_audio_tip.setStyleSheet("color: #15803D; font-size: 11px;")
        else:
            self._rec_audio_tip.setText("提示：未检测到 ffmpeg，当前仅录画面；安装 ffmpeg 到 PATH 或目录即可录声音。")
            self._rec_audio_tip.setStyleSheet("color: #C2410C; font-size: 11px;")

    def _run_mic_test(self) -> None:
        if self._mic_test_thread is not None and self._mic_test_thread.isRunning():
            return
        self._btn_test_mic.setEnabled(False)
        self._btn_test_mic.setText("测麦中...")
        self._rec_audio_tip.setText("请对着麦克风正常说一句话（约 2 秒）...")
        self._rec_audio_tip.setStyleSheet("color: #2563EB; font-size: 11px;")

        dev_id = str(self._mic_dev_combo.currentData() or "")
        gain = float(self._mic_gain_combo.currentData() or 3.2)
        self._mic_test_thread = _TestMicThread(dev_id, gain)
        self._mic_test_thread.result.connect(self._on_mic_test_done)
        self._mic_test_thread.start()

    def _on_mic_test_done(self, ok: bool, msg: str) -> None:
        self._btn_test_mic.setText("🎙 测麦")
        self._btn_test_mic.setEnabled(self._rec_fmt.currentData() == "mp4" and self._chk_mic_audio.isChecked())
        self._rec_audio_tip.setText(msg)
        if not ok or "很低" in msg or "偏小" in msg:
            self._rec_audio_tip.setStyleSheet("color: #C2410C; font-size: 11px;")
        else:
            self._rec_audio_tip.setStyleSheet("color: #15803D; font-size: 11px;")

    def _choose_rec_dir(self) -> None:
        start_dir = self._rec_dir.text().strip() or str(RECORDINGS_DIR)
        chosen = QFileDialog.getExistingDirectory(self, "选择录屏保存文件夹", start_dir)
        if chosen:
            self._rec_dir.setText(chosen)

    def _choose_shot_dir(self) -> None:
        start_dir = self._shot_dir.text().strip() or str(SCREENSHOTS_DIR)
        chosen = QFileDialog.getExistingDirectory(self, "选择截图保存文件夹", start_dir)
        if chosen:
            self._shot_dir.setText(chosen)

    def _toggle_openai_fields(self) -> None:
        is_oa = self._provider_combo.currentData() == "openai"
        self._openai_frame.setVisible(is_oa)

    def _toggle_tts_voice_fields(self) -> None:
        is_edge = self._tts_engine_combo.currentData() == "edge"
        for combo in (self._voice_zh, self._voice_en, self._voice_ja):
            combo.setEnabled(is_edge)
        if is_edge:
            self._tts_voice_tip.setText("Edge TTS 已开启按句分段边播边下与本地缓存，重复朗读秒播。")
        else:
            self._tts_voice_tip.setText("Windows 本地语音使用系统内置发音人，上方三个 Edge 音色选项不生效（语速仍有效）。")

    def _apply_llm_preset(self) -> None:
        data = self._preset_combo.currentData()
        if not data:
            return
        pid, url, model = data
        if pid != "custom" and url:
            self._oa_url.setText(url)
            self._oa_model.setText(model)

    def _toggle_key_visibility(self, checked: bool) -> None:
        self._oa_key.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        self._btn_eye.setText("隐藏" if checked else "显示")

    def _draft_hotkeys(self) -> dict[str, str]:
        return {a: edit.value() for a, edit in self._hk_edits.items()}

    def _clear_hotkey(self, action: str) -> None:
        self._hk_edits[action].set_value("")
        self._validate_all_hotkeys()

    def _reset_default_hotkeys(self) -> None:
        for action, default_val in DEFAULT_CONFIG["hotkeys"].items():
            if action in self._hk_edits:
                self._hk_edits[action].set_value(default_val)
        self._validate_all_hotkeys()

    def _validate_all_hotkeys(self) -> dict[str, HotkeyStatus]:
        draft = self._draft_hotkeys()
        results: dict[str, HotkeyStatus] = {}
        for action in HOTKEY_LABELS:
            st = self._hk_mgr.test_combo(action, draft.get(action, ""), draft)
            results[action] = st
            badge = self._hk_badges[action]
            if st.state == "ok":
                badge.setText(f"✅ {st.message}")
                badge.setStyleSheet("color: #15803D; font-size: 12px;")
            elif st.state == "disabled":
                badge.setText(f"⚪ {st.message}")
                badge.setStyleSheet("color: #64748B; font-size: 12px;")
            elif st.state == "duplicate":
                badge.setText(f"⚠️ {st.message}")
                badge.setStyleSheet("color: #C2410C; font-size: 12px; font-weight: 600;")
            else:
                badge.setText(f"❌ {st.message}")
                badge.setStyleSheet("color: #DC2626; font-size: 12px; font-weight: 600;")
        return results

    def _draft_translator_cfg(self) -> dict:
        return {
            "provider": self._provider_combo.currentData(),
            "target_lang": self._target_combo.currentData(),
            "openai_base_url": self._oa_url.text().strip(),
            "openai_api_key": self._oa_key.text().strip(),
            "openai_model": self._oa_model.text().strip(),
            "show_phonetics": self._chk_phonetics.isChecked(),
            "explain_terms": self._chk_explain.isChecked(),
            "disable_thinking": self._chk_no_think.isChecked(),
        }

    def _draft_tts_cfg(self) -> dict:
        return {
            "engine": self._tts_engine_combo.currentData(),
            "voice_zh": self._voice_zh.currentData(),
            "voice_en": self._voice_en.currentData(),
            "voice_ja": self._voice_ja.currentData(),
            "rate": self._rate_combo.currentData(),
        }

    def _run_translate_test(self) -> None:
        self._btn_test_tr.setEnabled(False)
        self._test_tr_lbl.setText("测试连接中...")
        self._test_tr_lbl.setStyleSheet("color: #475569; font-size: 12px;")
        self._test_thread = _TestTranslateThread(self._translator, self._draft_translator_cfg())
        self._test_thread.result.connect(self._on_translate_test_done)
        self._test_thread.start()

    def _on_translate_test_done(self, ok: bool, msg: str) -> None:
        self._btn_test_tr.setEnabled(True)
        self._test_tr_lbl.setText(msg)
        self._test_tr_lbl.setStyleSheet(
            "color: #15803D; font-size: 12px;" if ok else "color: #DC2626; font-size: 12px;"
        )

    def _preview_tts(self) -> None:
        self._tts.speak("你好，SnapRead 语音朗读测试正常。Hello world!", self._draft_tts_cfg())

    def _on_save(self) -> None:
        statuses = self._validate_all_hotkeys()
        problems = [s for s in statuses.values() if s.state in ("conflict", "duplicate", "invalid")]
        if problems:
            lines = [
                f"• {HOTKEY_LABELS.get(p.action, p.action)}（{p.combo}）：{p.message}"
                for p in problems
            ]
            reply = QMessageBox.warning(
                self,
                "存在快捷键冲突",
                "以下快捷键当前存在冲突或无效，保存后它们将暂时无法触发：\n\n"
                + "\n".join(lines)
                + "\n\n是否仍要保存？建议点“否”先修改冲突的快捷键。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                self._tabs.setCurrentIndex(0)
                return

        self._cfg.data["hotkeys"] = self._draft_hotkeys()
        self._cfg.data["translator"] = self._draft_translator_cfg()
        self._cfg.data["ocr"]["merge_paragraphs"] = self._chk_merge.isChecked()
        self._cfg.data["tts"] = self._draft_tts_cfg()
        self._cfg.data["recorder"] = {
            "format": self._rec_fmt.currentData(),
            "fps": int(self._rec_fps.currentData()),
            "gif_fps": int(self._rec_gif_fps.currentData()),
            "draw_cursor": self._chk_cursor.isChecked(),
            "record_system_audio": self._chk_sys_audio.isChecked(),
            "record_mic_audio": self._chk_mic_audio.isChecked(),
            "mic_device_id": str(self._mic_dev_combo.currentData() or ""),
            "system_volume": float(self._sys_vol_combo.currentData() or 1.0),
            "mic_gain": float(self._mic_gain_combo.currentData() or 3.2),
            "duck_system_audio": self._chk_duck_sys.isChecked(),
            "save_dir": self._rec_dir.text().strip(),
        }
        self._cfg.data["screenshot"] = {
            "save_mode": self._shot_mode.currentData(),
            "also_save_on_copy": self._chk_also_save.isChecked(),
            "save_dir": self._shot_dir.text().strip(),
        }
        self._cfg.data["ui"] = {
            "theme": self._selected_theme_id,
            "sound_effects": self._chk_sfx.isChecked(),
        }
        self._cfg.save()

        ok, msg = set_autostart_enabled(self._chk_autostart.isChecked())
        if not ok:
            QMessageBox.warning(self, "开机自启设置失败", msg)

        self.settings_saved.emit()
        self.accept()
