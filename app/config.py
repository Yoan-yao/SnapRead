"""配置读写与默认值管理，配置文件始终保存在项目根目录 config.json。"""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .paths import CONFIG_PATH, ensure_dirs
from .secret_store import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

HOTKEY_LABELS: dict[str, str] = {
    "screenshot": "截图 / 标注 / 原位翻译",
    "selection_translate": "划词翻译（极简气泡）",
    "selection_tts": "划词直接朗读（无窗口）",
    "main_window": "打开 / 隐藏翻译小窗",
    "stop_tts": "停止当前朗读（可选）",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "hotkeys": {
        "screenshot": "Alt+A",
        "selection_translate": "Alt+Q",
        "selection_tts": "Alt+R",
        "main_window": "Alt+T",
        "stop_tts": "",
    },
    "translator": {
        "provider": "auto",  # auto | bing | google | openai
        "target_lang": "auto",  # auto | zh-Hans | en | ja | ko
        "openai_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "openai_api_key": "",
        "openai_model": "glm-4.7-flash",
        "show_phonetics": True,  # 小窗与划词翻译时显示音标（支持点击听美/英音）
        "explain_terms": True,  # 遇到人名、公司名、文件格式、专业术语时附带简短中文解释
        "disable_thinking": True,  # 关闭深度思考模式（如 GLM-4.7-Flash / Qwen3），显著提速
    },
    "ocr": {
        "merge_paragraphs": True,
    },
    "tts": {
        "engine": "edge",  # edge | windows
        "voice_zh": "zh-CN-XiaoxiaoNeural",
        "voice_en": "en-US-AriaNeural",
        "voice_ja": "ja-JP-NanamiNeural",
        "rate": "+0%",
    },
    "recorder": {
        "format": "mp4",  # mp4 | gif
        "fps": 24,
        "gif_fps": 12,
        "draw_cursor": True,
        "record_system_audio": True,  # 录制电脑内部系统声音（WASAPI Loopback，仅 MP4 有效）
        "record_mic_audio": False,  # 录制麦克风人声（仅 MP4 有效）
        "mic_device_id": "",  # 留空默认使用 Windows 默认麦克风
        "system_volume": 1.0,  # 系统声音音量倍率 (0.25 ~ 1.0)
        "mic_gain": 3.2,  # 麦克风增益倍率 (默认 3.2 ≈ +10dB，解决无线麦/耳麦偏小问题)
        "duck_system_audio": True,  # 说话时自动平滑压低系统声音（人声优先）
        "save_dir": "",  # 留空默认保存到 SnapRead/recordings
    },
    "screenshot": {
        "save_mode": "ask",  # ask (弹窗另存为) | auto (一键静默保存)
        "also_save_on_copy": False,  # 点复制剪贴板时是否顺带保存一份文件
        "save_dir": "",  # 留空默认保存到 SnapRead/screenshots
    },
    "ui": {
        "theme": "default",  # default | macos | christmas | minimal_white
        "sound_effects": True,  # 操作反馈轻音效（截图复制/保存、原位翻译完成、录屏保存完成）
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


@dataclass
class AppConfig:
    data: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_CONFIG))

    @classmethod
    def load(cls) -> "AppConfig":
        ensure_dirs()
        if CONFIG_PATH.exists():
            try:
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged = _deep_merge(DEFAULT_CONFIG, raw)
                    stored_key = merged["translator"].get("openai_api_key", "")
                    needs_migrate = bool(stored_key and not str(stored_key).startswith("dpapi:"))
                    merged["translator"]["openai_api_key"] = decrypt_secret(stored_key)
                    cfg = cls(data=merged)
                    if needs_migrate:
                        cfg.save()
                    return cfg
            except Exception as exc:
                logger.warning("读取 config.json 失败，使用默认配置: %s", exc)
        cfg = cls(data=copy.deepcopy(DEFAULT_CONFIG))
        cfg.save()
        return cfg

    def save(self) -> None:
        ensure_dirs()
        disk_data = copy.deepcopy(self.data)
        plain_key = (disk_data.get("translator", {}).get("openai_api_key") or "").strip()
        disk_data["translator"]["openai_api_key"] = encrypt_secret(plain_key) if plain_key else ""
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(disk_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(CONFIG_PATH)

    def reset_hotkeys(self) -> None:
        self.data["hotkeys"] = copy.deepcopy(DEFAULT_CONFIG["hotkeys"])

    @property
    def hotkeys(self) -> dict[str, str]:
        return self.data["hotkeys"]

    @property
    def translator(self) -> dict[str, Any]:
        return self.data["translator"]

    @property
    def ocr(self) -> dict[str, Any]:
        return self.data["ocr"]

    @property
    def tts(self) -> dict[str, Any]:
        return self.data["tts"]

    @property
    def recorder(self) -> dict[str, Any]:
        return self.data["recorder"]

    @property
    def screenshot(self) -> dict[str, Any]:
        return self.data["screenshot"]

    @property
    def ui(self) -> dict[str, Any]:
        return self.data["ui"]

    @property
    def theme_id(self) -> str:
        return str(self.data.get("ui", {}).get("theme") or "default")

    @property
    def sound_effects_enabled(self) -> bool:
        return bool(self.data.get("ui", {}).get("sound_effects", True))
