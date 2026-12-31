"""语音朗读引擎：Edge TTS（按句分段 + 并发边播边下 + 本地缓存），断网自动回退 Windows 系统语音。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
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

_MAX_CACHE_FILES = 80
_MAX_CACHE_BYTES = 15 * 1024 * 1024  # 15 MB 上限，防止缓存膨胀


def _choose_voice(text: str, tts_cfg: dict[str, Any]) -> str:
    lang = detect_primary_lang(text)
    if lang == "zh":
        return tts_cfg.get("voice_zh") or "zh-CN-XiaoxiaoNeural"
    if lang == "ja":
        return tts_cfg.get("voice_ja") or "ja-JP-NanamiNeural"
    return tts_cfg.get("voice_en") or "en-US-AriaNeural"


def tts_cfg_for_accent(tts_cfg: dict[str, Any], accent: str) -> dict[str, Any]:
    """根据点选的美式/英式音标返回对应英文音色的 TTS 配置副本。"""
    cfg = dict(tts_cfg)
    cur_en = str(cfg.get("voice_en") or "en-US-AriaNeural")
    acc = (accent or "auto").lower()
    if acc == "us":
        if not cur_en.lower().startswith("en-us-"):
            cfg["voice_en"] = "en-US-AriaNeural"
    elif acc == "uk":
        if not cur_en.lower().startswith("en-gb-"):
            cfg["voice_en"] = "en-GB-SoniaNeural"
    return cfg


def _rate_to_sapi(rate_str: str) -> int:
    """将 Edge TTS 语速字符串（如 +20%、-10%）近似映射到 Windows SAPI (-10..10)。"""
    try:
        val = int(rate_str.replace("%", "").replace("+", "").strip())
        return max(-6, min(6, round(val / 15.0)))
    except Exception:
        return 0


def split_tts_sentences(text: str) -> list[str]:
    """按句切分文本：首段偏短以尽快开口，后续适度合并减少请求次数。"""
    clean = re.sub(r"\r\n?", "\n", (text or "").strip())
    if not clean:
        return []

    # 先按换行与句末标点切分成自然句
    raw_units: list[str] = []
    for para in clean.split("\n"):
        para = para.strip()
        if not para:
            continue
        parts = re.split(r"(?<=[。！？；!?;\.])\s*", para)
        for p in parts:
            p = p.strip()
            if p:
                raw_units.append(p)

    if not raw_units:
        return [clean]

    # 若第一句太长（例如无句号长句 > 45 字），再按逗号/顿号拆分首句以加速首字出声
    first = raw_units[0]
    if len(first) > 45:
        sub = [s.strip() for s in re.split(r"(?<=[，,、：:])\s*", first) if s.strip()]
        if len(sub) > 1:
            raw_units = sub + raw_units[1:]

    chunks: list[str] = []
    buf = ""
    for unit in raw_units:
        # 首块尽量控制在 35 字以内尽快出声，后续块合并到 ~140 字减少衔接停顿
        limit = 35 if not chunks else 140
        if not buf:
            buf = unit
        elif len(buf) + len(unit) + 1 <= limit:
            sep = "" if detect_primary_lang(buf[-1:] + unit[:1]) in ("zh", "ja") else " "
            buf = f"{buf}{sep}{unit}"
        else:
            chunks.append(buf)
            buf = unit
    if buf:
        chunks.append(buf)

    return chunks


def _cache_path_for(voice: str, rate: str, text: str) -> Path:
    digest = hashlib.sha1(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()[:16]
    return TTS_CACHE_DIR / f"c_{digest}.mp3"


def _prune_cache(exclude: set[Path] | None = None) -> None:
    if not TTS_CACHE_DIR.exists():
        return
    keep = {p.resolve() for p in (exclude or set())}
    files: list[tuple[float, int, Path]] = []
    total_bytes = 0
    for f in TTS_CACHE_DIR.glob("*.mp3"):
        try:
            st = f.stat()
            files.append((st.st_mtime, st.st_size, f))
            total_bytes += st.st_size
        except Exception:
            pass

    # 按最久未使用（mtime 升序）淘汰超出数量或容量上限的缓存
    files.sort(key=lambda item: item[0])
    count = len(files)
    for _mtime, size, path in files:
        if count <= _MAX_CACHE_FILES and total_bytes <= _MAX_CACHE_BYTES:
            break
        if path.resolve() in keep:
            continue
        try:
            path.unlink(missing_ok=True)
            count -= 1
            total_bytes -= size
        except Exception:
            pass


class TtsEngine(QObject):
    """线程安全、可随时打断的 TTS 控制器（支持按句流式衔接与本地缓存）。"""

    state_changed = Signal(bool)  # True = 正在朗读/准备中, False = 空闲
    error_occurred = Signal(str)
    _chunk_ready = Signal(int, int, int, str)  # req_id, chunk_idx, total_chunks, file_path
    _edge_failed = Signal(int, str)  # req_id, full_text

    def __init__(self) -> None:
        super().__init__()
        ensure_dirs()
        self._player = QMediaPlayer(self)
        self._audio_output = QAudioOutput(self)
        self._audio_output.setVolume(1.0)
        self._player.setAudioOutput(self._audio_output)
        self._player.mediaStatusChanged.connect(self._on_media_status_changed)
        self._player.playbackStateChanged.connect(self._on_playback_state_changed)
        self._player.errorOccurred.connect(self._on_player_error)

        self._chunk_ready.connect(self._on_chunk_ready)
        self._edge_failed.connect(self._on_edge_failed)

        self._lock = threading.Lock()
        self._req_id = 0
        self._is_busy = False
        self._is_loading_source = False
        self._current_tts_cfg: dict[str, Any] = {}

        # 分段播放队列状态（仅主线程访问）
        self._active_req_id = 0
        self._total_chunks = 0
        self._next_play_idx = 0
        self._is_playing_chunk = False
        self._ready_chunks: dict[int, Path] = {}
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

        self._active_req_id = 0
        self._total_chunks = 0
        self._next_play_idx = 0
        self._is_playing_chunk = False
        self._ready_chunks.clear()
        self._current_file = None

        try:
            self._player.stop()
            self._player.setSource(QUrl())
        except Exception:
            pass

        self._set_busy(False)

    def speak(self, text: str, tts_cfg: dict[str, Any]) -> None:
        clean = (text or "").strip()
        if not clean:
            return

        # 先打断上一次朗读
        self.stop()

        with self._lock:
            self._req_id += 1
            my_id = self._req_id

        self._current_tts_cfg = dict(tts_cfg)
        self._active_req_id = my_id
        self._set_busy(True)

        engine = (tts_cfg.get("engine") or "edge").lower()
        if engine == "windows":
            threading.Thread(
                target=self._speak_windows_sapi,
                args=(my_id, clean, dict(tts_cfg)),
                daemon=True,
            ).start()
            return

        chunks = split_tts_sentences(clean)
        self._total_chunks = len(chunks)
        self._next_play_idx = 0
        self._is_playing_chunk = False
        self._ready_chunks.clear()

        threading.Thread(
            target=self._synthesize_edge_pipeline,
            args=(my_id, chunks, clean, dict(tts_cfg)),
            daemon=True,
        ).start()

    def _set_busy(self, busy: bool) -> None:
        if self._is_busy != busy:
            self._is_busy = busy
            self.state_changed.emit(busy)

    def _is_stale(self, req_id: int) -> bool:
        with self._lock:
            return req_id != self._req_id

    def _synthesize_edge_pipeline(
        self,
        req_id: int,
        chunks: list[str],
        full_text: str,
        tts_cfg: dict[str, Any],
    ) -> None:
        ensure_dirs()
        rate = (tts_cfg.get("rate") or "+0%").strip() or "+0%"
        total = len(chunks)

        async def _synth_one(idx: int, chunk_text: str, sem: asyncio.Semaphore) -> bool:
            if self._is_stale(req_id):
                return False
            voice = _choose_voice(chunk_text, tts_cfg)
            cache_file = _cache_path_for(voice, rate, chunk_text)

            # 1. 命中本地缓存，直接秒播
            if cache_file.exists() and cache_file.stat().st_size > 200:
                try:
                    os.utime(cache_file, None)
                except Exception:
                    pass
                if not self._is_stale(req_id):
                    self._chunk_ready.emit(req_id, idx, total, str(cache_file))
                return True

            # 2. 未命中缓存，通过 Edge TTS 合成到临时文件后原子落盘
            import edge_tts

            async with sem:
                if self._is_stale(req_id):
                    return False
                tmp_file = TTS_CACHE_DIR / f"tmp_{req_id}_{idx}_{int(time.time() * 1000)}.mp3"
                try:
                    comm = edge_tts.Communicate(text=chunk_text, voice=voice, rate=rate)
                    await comm.save(str(tmp_file))
                    if self._is_stale(req_id):
                        tmp_file.unlink(missing_ok=True)
                        return False
                    if not tmp_file.exists() or tmp_file.stat().st_size <= 200:
                        tmp_file.unlink(missing_ok=True)
                        raise RuntimeError("生成的音频为空")
                    try:
                        tmp_file.replace(cache_file)
                        final_path = cache_file
                    except Exception:
                        # 极少数并发同名文件被占用时直接使用临时文件
                        final_path = tmp_file

                    self._chunk_ready.emit(req_id, idx, total, str(final_path))
                    return True
                except Exception:
                    tmp_file.unlink(missing_ok=True)
                    raise

        async def _run_all() -> None:
            sem = asyncio.Semaphore(3)
            # 先优先合成首句，避免并发抢占带宽拖慢首字出声
            await _synth_one(0, chunks[0], sem)
            if total > 1 and not self._is_stale(req_id):
                tasks = [
                    asyncio.create_task(_synth_one(i, chunks[i], sem))
                    for i in range(1, total)
                ]
                await asyncio.gather(*tasks)

        try:
            asyncio.run(_run_all())
            _prune_cache(exclude={self._current_file} if self._current_file else None)
        except Exception as exc:
            logger.warning("Edge TTS 合成失败，自动回退到 Windows 本地语音: %s", exc)
            if not self._is_stale(req_id):
                self._edge_failed.emit(req_id, full_text)

    def _on_chunk_ready(self, req_id: int, idx: int, total: int, file_path: str) -> None:
        if req_id != self._active_req_id or self._is_stale(req_id):
            return
        self._total_chunks = total
        self._ready_chunks[idx] = Path(file_path)
        if not self._is_playing_chunk and self._next_play_idx in self._ready_chunks:
            self._play_next_chunk()

    def _play_next_chunk(self) -> None:
        if self._next_play_idx >= self._total_chunks:
            self._is_playing_chunk = False
            self._set_busy(False)
            return

        target = self._ready_chunks.pop(self._next_play_idx, None)
        if target is None or not target.exists():
            self._is_playing_chunk = False
            return

        self._current_file = target
        self._is_playing_chunk = True
        self._is_loading_source = True
        try:
            self._player.setSource(QUrl.fromLocalFile(str(target)))
            self._player.play()
        finally:
            self._is_loading_source = False

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._player.setSource(QUrl())
            self._is_playing_chunk = False
            self._next_play_idx += 1
            if self._next_play_idx < self._total_chunks:
                if self._next_play_idx in self._ready_chunks:
                    self._play_next_chunk()
                # 否则保持 busy=True，等待下一句就绪后自动衔接播放
            else:
                self._set_busy(False)

    def _on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if self._is_loading_source:
            return
        if state == QMediaPlayer.PlaybackState.StoppedState:
            with self._lock:
                sapi_running = self._sapi_proc is not None
            if (
                not sapi_running
                and not self._is_playing_chunk
                and self._next_play_idx >= self._total_chunks
            ):
                self._set_busy(False)

    def _on_player_error(self, error, error_string: str) -> None:
        logger.warning("QMediaPlayer 播放错误: %s %s", error, error_string)
        self._is_playing_chunk = False
        self._set_busy(False)
        self.error_occurred.emit(f"音频播放失败：{error_string}")

    def _on_edge_failed(self, req_id: int, full_text: str) -> None:
        if req_id != self._active_req_id or self._is_stale(req_id):
            return
        # 如果已经播出一部分就不重复从头读，只在首句彻底失败时回退 Windows 本地语音
        if self._next_play_idx == 0 and not self._is_playing_chunk:
            threading.Thread(
                target=self._speak_windows_sapi,
                args=(req_id, full_text, dict(self._current_tts_cfg)),
                daemon=True,
            ).start()
        else:
            self._set_busy(False)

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

    def cleanup(self) -> None:
        self.stop()
        # 清理未落盘的临时文件，保留有效缓存供下次秒播
        if TTS_CACHE_DIR.exists():
            for f in TTS_CACHE_DIR.glob("tmp_*.mp3"):
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass
