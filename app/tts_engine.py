"""语音朗读引擎：默认 Edge TTS（免登录自然音色），断网/异常自动回退 Windows 系统语音。"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

from .paths import TTS_CACHE_DIR, ensure_dirs
from .translator import detect_primary_lang

logger = logging.getLogger(__name__)


def _choose_voice(text: str, tts_cfg: dict[str, Any]) -> str:
    lang = detect_primary_lang(text)
    if lang == "zh":
        return tts_cfg.get("voice_zh") or "zh-CN-XiaoxiaoNeural"
    if lang == "ja":
        return tts_cfg.get("voice_ja") or "ja-JP-NanamiNeural"
    return tts_cfg.get("voice_en") or "en-US-AriaNeural"


def _rate_to_sapi(rate_str: str) -> int:
    """将 Edge TTS 语速字符串（如 +20%、-10%）近似映射到 Windows SAPI (-10..10)。"""
    try:
        val = int(rate_str.replace("%", "").replace("+", "").strip())
        return max(-6, min(6, round(val / 15.0)))
    except Exception:
        return 0


class TtsEngine(QObject):
    """线程安全、可随时打断的 TTS 朗读控制器（所有临时音频均保存在项目内 cache/tts）。"""

    state_changed = Signal(bool)  # True = 正在朗读/准备中, False = 空闲
    error_occurred = Signal(str)
    _audio_ready = Signal(int, str)

    def __init__(self) -> None:
        super().__init__()
        ensure_dirs()
        self._player = QMediaPlayer(self)
        self._audio_output = QAudioOutput(self)
        self._audio_output.setVolume(1.0)
        self._player.setAudioOutput(self._audio_output)
        self._player.playbackStateChanged.connect(self._on_playback_state_changed)
        self._player.mediaStatusChanged.connect(self._on_media_status_changed)
        self._player.errorOccurred.connect(self._on_player_error)
        self._audio_ready.connect(self._play_file)

        self._lock = threading.Lock()
        self._req_id = 0
        self._is_busy = False
        self._is_loading_source = False
        self._current_file: Path | None = None
        self._sapi_proc: subprocess.Popen | None = None

    @property
    def is_speaking(self) -> bool:
        return self._is_busy

    def stop(self) -> None:
        with self._lock:
            self._req_id += 1
            proc = self._sapi_proc
            self._sapi_proc = None

        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

        try:
            self._player.stop()
            self._player.setSource(QUrl())
        except Exception:
            pass

        self._set_busy(False)
        self._cleanup_old_files(keep_current=False)

    def speak(self, text: str, tts_cfg: dict[str, Any]) -> None:
        clean = (text or "").strip()
        if not clean:
            return

        # 先打断上一次朗读
        self.stop()

        with self._lock:
            self._req_id += 1
            my_id = self._req_id

        self._set_busy(True)
        engine = (tts_cfg.get("engine") or "edge").lower()
        if engine == "windows":
            threading.Thread(
                target=self._speak_windows_sapi,
                args=(my_id, clean, tts_cfg),
                daemon=True,
            ).start()
            return

        threading.Thread(
            target=self._synthesize_edge,
            args=(my_id, clean, tts_cfg),
            daemon=True,
        ).start()

    def _set_busy(self, busy: bool) -> None:
        if self._is_busy != busy:
            self._is_busy = busy
            self.state_changed.emit(busy)

    def _synthesize_edge(self, req_id: int, text: str, tts_cfg: dict[str, Any]) -> None:
        ensure_dirs()
        voice = _choose_voice(text, tts_cfg)
        rate = (tts_cfg.get("rate") or "+0%").strip() or "+0%"
        out_path = TTS_CACHE_DIR / f"tts_{req_id}_{int(time.time() * 1000)}.mp3"

        try:
            import edge_tts

            async def _run() -> None:
                comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
                await comm.save(str(out_path))

            asyncio.run(_run())

            with self._lock:
                if req_id != self._req_id:
                    out_path.unlink(missing_ok=True)
                    return

            if not out_path.exists() or out_path.stat().st_size == 0:
                raise RuntimeError("生成的音频文件为空")

            self._audio_ready.emit(req_id, str(out_path))
        except Exception as exc:
            logger.warning("Edge TTS 失败，自动回退到 Windows 本地语音: %s", exc)
            out_path.unlink(missing_ok=True)
            with self._lock:
                if req_id != self._req_id:
                    return
            self._speak_windows_sapi(req_id, text, tts_cfg)

    def _play_file(self, req_id: int, file_path: str) -> None:
        target = Path(file_path)
        with self._lock:
            if req_id != self._req_id:
                target.unlink(missing_ok=True)
                return

        self._current_file = target
        self._cleanup_old_files(keep_current=True)
        self._is_loading_source = True
        try:
            self._player.setSource(QUrl.fromLocalFile(str(target)))
            self._player.play()
        finally:
            self._is_loading_source = False

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._player.setSource(QUrl())
            self._set_busy(False)
            self._cleanup_old_files(keep_current=False)

    def _on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if self._is_loading_source:
            return
        if state == QMediaPlayer.PlaybackState.StoppedState:
            # 只有当前没有运行 SAPI 进程且播放器已播完/停止时才置空闲
            with self._lock:
                sapi_running = self._sapi_proc is not None
            if not sapi_running and self._player.mediaStatus() in (
                QMediaPlayer.MediaStatus.EndOfMedia,
                QMediaPlayer.MediaStatus.NoMedia,
                QMediaPlayer.MediaStatus.InvalidMedia,
            ):
                self._set_busy(False)
                self._cleanup_old_files(keep_current=False)

    def _on_player_error(self, error, error_string: str) -> None:
        logger.warning("QMediaPlayer 播放错误: %s %s", error, error_string)
        self._set_busy(False)
        self.error_occurred.emit(f"音频播放失败：{error_string}")

    def _speak_windows_sapi(self, req_id: int, text: str, tts_cfg: dict[str, Any]) -> None:
        rate_val = _rate_to_sapi(tts_cfg.get("rate") or "+0%")
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {rate_val}; "
            "$t = $env:SNAPREAD_TTS_TEXT; "
            "if ($t) { $s.Speak($t) }"
        )
        env = os.environ.copy()
        env["SNAPREAD_TTS_TEXT"] = text[:4000]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        try:
            proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            with self._lock:
                if req_id != self._req_id:
                    proc.terminate()
                    return
                self._sapi_proc = proc

            proc.wait()
        except Exception as exc:
            logger.error("Windows 本地语音朗读失败: %s", exc)
            self.error_occurred.emit(f"朗读失败：{exc}")
        finally:
            with self._lock:
                if self._sapi_proc is not None and self._sapi_proc.poll() is not None:
                    self._sapi_proc = None
                still_mine = req_id == self._req_id
            if still_mine:
                self._set_busy(False)

    def _cleanup_old_files(self, keep_current: bool = True) -> None:
        if not TTS_CACHE_DIR.exists():
            return
        cur_resolved = self._current_file.resolve() if self._current_file else None
        for f in TTS_CACHE_DIR.glob("tts_*.mp3"):
            if keep_current and cur_resolved is not None and f.resolve() == cur_resolved:
                continue
            try:
                f.unlink(missing_ok=True)
            except Exception:
                pass

    def cleanup(self) -> None:
        self.stop()
        self._cleanup_old_files(keep_current=False)
