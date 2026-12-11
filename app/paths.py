"""集中管理所有项目内路径，确保所有运行数据不出 SnapRead 文件夹（兼容源码运行与打包 exe）。"""

import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    APP_ROOT = Path(sys.executable).resolve().parent
else:
    APP_ROOT = Path(__file__).resolve().parent.parent

CONFIG_PATH = APP_ROOT / "config.json"
CACHE_DIR = APP_ROOT / "cache"
TTS_CACHE_DIR = CACHE_DIR / "tts"
RECORDINGS_DIR = APP_ROOT / "recordings"
SCREENSHOTS_DIR = APP_ROOT / "screenshots"
LOGS_DIR = APP_ROOT / "logs"
LOG_FILE = LOGS_DIR / "snapread.log"


def ensure_dirs() -> None:
    for d in (CACHE_DIR, TTS_CACHE_DIR, RECORDINGS_DIR, SCREENSHOTS_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)
