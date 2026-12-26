"""轻量级操作反馈轻音效模块（基于 Qt QSoundEffect，低延迟异步播放、不走系统提示音通道、不阻塞界面）。

仅在关键完成节点播放极克制的柔和反馈音：
- copy: 截图复制/保存成功（清脆克制的确认音）
- translate_done: 原位翻译完成（轻柔通透的双音泛音）
- record_done: 录屏保存完成（温暖干净的收尾和弦）
"""

from __future__ import annotations

import logging
import wave
from pathlib import Path

import numpy as np
from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QSoundEffect

from .paths import CACHE_DIR, ensure_dirs

logger = logging.getLogger(__name__)

_SR = 44100
_SFX_VER = "v2"
_SFX_DIR = CACHE_DIR / "sfx"
_EFFECTS: dict[str, QSoundEffect] = {}
_PENDING_PLAY: set[str] = set()


def _write_wav(path: Path, mono_f32: np.ndarray, gain: float = 0.58) -> None:
    peak = float(np.max(np.abs(mono_f32))) if mono_f32.size else 1.0
    norm = mono_f32 / max(peak, 1e-6) * gain
    pcm = np.round(np.clip(norm, -1.0, 1.0) * 32767.0).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SR)
        wf.writeframes(pcm.tobytes())


def _synth_copy() -> np.ndarray:
    """截图复制/保存成功：清脆克制的苹果风格轻快门/确认双点音（~110ms）。"""
    n = int(_SR * 0.11)
    t = np.arange(n, dtype=np.float32) / _SR
    rng = np.random.default_rng(11)
    hp_noise = np.diff(rng.standard_normal(n).astype(np.float32), prepend=0.0)

    p1 = (
        np.sin(2 * np.pi * (560 * np.exp(-t * 42) + 230) * t) * np.exp(-t * 68) * 0.65
        + hp_noise * np.exp(-t * 240) * 0.30
    ) * (1.0 - np.exp(-t * 2600))

    t2 = np.maximum(0.0, t - 0.030)
    m2 = (t >= 0.030).astype(np.float32)
    p2 = (
        0.70 * np.sin(2 * np.pi * 1318.5 * t2) + 0.30 * np.sin(2 * np.pi * 1975.5 * t2)
    ) * np.exp(-t2 * 42) * m2 * (1.0 - np.exp(-t2 * 2200))

    return (p1 * 0.75 + p2 * 0.90).astype(np.float32)


def _synth_translate_done() -> np.ndarray:
    """原位翻译完成：轻柔通透的上行两音泛音（C6 -> G6，~230ms）。"""
    n = int(_SR * 0.23)
    t = np.arange(n, dtype=np.float32) / _SR

    n1 = (
        0.75 * np.sin(2 * np.pi * 1046.5 * t) + 0.25 * np.sin(2 * np.pi * 2093.0 * t)
    ) * np.exp(-t * 20) * (1.0 - np.exp(-t * 1500))

    t2 = np.maximum(0.0, t - 0.070)
    m2 = (t >= 0.070).astype(np.float32)
    n2 = (
        0.75 * np.sin(2 * np.pi * 1568.0 * t2) + 0.25 * np.sin(2 * np.pi * 3136.0 * t2)
    ) * np.exp(-t2 * 17) * m2 * (1.0 - np.exp(-t2 * 1500))

    return (n1 * 0.68 + n2 * 0.95).astype(np.float32)


def _synth_record_done() -> np.ndarray:
    """录屏保存完成：温暖柔和的拨弦收束和弦（~210ms）。"""
    n = int(_SR * 0.21)
    t = np.arange(n, dtype=np.float32) / _SR

    s1 = (
        0.65 * np.sin(2 * np.pi * 784.0 * t) + 0.35 * np.sin(2 * np.pi * 1568.0 * t)
    ) * np.exp(-t * 22) * (1.0 - np.exp(-t * 1600))

    t2 = np.maximum(0.0, t - 0.060)
    m2 = (t >= 0.060).astype(np.float32)
    s2 = (
        0.65 * np.sin(2 * np.pi * 1046.5 * t2) + 0.35 * np.sin(2 * np.pi * 1318.5 * t2)
    ) * np.exp(-t2 * 19) * m2 * (1.0 - np.exp(-t2 * 1600))

    return (s1 * 0.72 + s2 * 0.95).astype(np.float32)


def _ensure_wav_file(name: str) -> Path | None:
    builders = {
        "copy": (_synth_copy, 0.62),
        "translate_done": (_synth_translate_done, 0.52),
        "record_done": (_synth_record_done, 0.58),
    }
    item = builders.get(name)
    if item is None:
        return None
    ensure_dirs()
    wav_path = _SFX_DIR / f"{name}_{_SFX_VER}.wav"
    if not wav_path.exists() or wav_path.stat().st_size <= 44:
        fn, gain = item
        _write_wav(wav_path, fn(), gain=gain)
    return wav_path


def _get_effect(name: str) -> QSoundEffect | None:
    eff = _EFFECTS.get(name)
    if eff is not None:
        return eff
    try:
        wav_path = _ensure_wav_file(name)
        if wav_path is None:
            return None
        eff = QSoundEffect()
        eff.setSource(QUrl.fromLocalFile(str(wav_path)))
        eff.setLoopCount(1)
        eff.setVolume(0.75)

        def _on_loaded(n=name, e=eff) -> None:
            if e.isLoaded() and n in _PENDING_PLAY:
                _PENDING_PLAY.discard(n)
                try:
                    e.play()
                except Exception:
                    pass

        eff.loadedChanged.connect(_on_loaded)
        _EFFECTS[name] = eff
        return eff
    except Exception as exc:
        logger.warning("初始化轻音效失败 (%s): %s", name, exc)
        return None


def prewarm_sfx() -> None:
    """后台预热 3 个轻音效到 Qt 音频缓冲，确保首次触发 0 延迟。"""
    for name in ("copy", "translate_done", "record_done"):
        _get_effect(name)


def play_sfx(name: str, enabled: bool = True) -> None:
    """低延迟异步播放操作轻音效，不阻塞界面。"""
    if not enabled:
        return
    eff = _get_effect(name)
    if eff is None:
        return
    try:
        if not eff.isLoaded():
            _PENDING_PLAY.add(name)
            return
        if eff.isPlaying():
            eff.stop()
        eff.play()
    except Exception as exc:
        logger.warning("播放轻音效失败 (%s): %s", name, exc)
