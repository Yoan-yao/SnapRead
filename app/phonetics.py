"""音标解析、在线词典查询与本地缓存：支持英美 IPA、短语/短句音标及日语读音。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .paths import CACHE_DIR, ensure_dirs

logger = logging.getLogger(__name__)

_EN_SINGLE_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'\-]{0,38}[A-Za-z]?$")
_EN_TOKEN_RE = re.compile(r"[A-Za-z]+(?:['\-][A-Za-z]+)*")
_URL_OR_PATH_RE = re.compile(r"^(?:https?://|www\.|[A-Za-z]:\\|/)", re.I)

_PHONETIC_PREFIX_RE = re.compile(
    r"^\s*(?:【\s*音标\s*】|\[\s*音标\s*\]|音标\s*[：:]|\[\s*phonetic\s*\]|phonetic\s*[：:])\s*(.*)$",
    re.I,
)
_INLINE_PHONETIC_TAG_RE = re.compile(
    r"(?:【\s*音标\s*】|\[\s*音标\s*\]|\[\s*phonetic\s*\])\s*(.*)$",
    re.I,
)
_POSSIBLE_PREFIXES = (
    "【音标】",
    "[音标]",
    "音标：",
    "音标:",
    "[phonetic]",
    "phonetic:",
    "phonetic：",
)
_INLINE_PARTIAL_TAGS = ("【音标】", "[音标]", "[phonetic]")

_US_PATTERNS = (
    re.compile(r"(?:美式?|US|AmE)\s*[：:]?\s*/([^/\n]+)/", re.I),
    re.compile(r"(?:美式?|US|AmE)\s*[：:]?\s*\[([^\]\n]+)\]", re.I),
)
_UK_PATTERNS = (
    re.compile(r"(?:英式?|UK|BrE)\s*[：:]?\s*/([^/\n]+)/", re.I),
    re.compile(r"(?:英式?|UK|BrE)\s*[：:]?\s*\[([^\]\n]+)\]", re.I),
)
_ANY_IPA_RE = re.compile(r"/([^/\n]{1,220})/|\[([^\]\n]{1,220})\]")


@dataclass(frozen=True)
class PhoneticInfo:
    """结构化音标信息。"""

    target_text: str  # 对应的外文文本（点击音标朗读时使用）
    source: str  # "orig"（原文音标） | "trans"（译文音标）
    lang: str  # "en" | "ja" | "ko" | ...
    us: str = ""  # 美式 IPA（不含外层斜杠）
    uk: str = ""  # 英式 IPA（不含外层斜杠）
    general: str = ""  # 短语/短句音标或日语假名罗马音
    provider: str = ""  # "dict" | "llm" | "cache"

    @property
    def has_content(self) -> bool:
        return bool(self.us or self.uk or self.general)

    def with_target(self, target_text: str, source: str | None = None) -> "PhoneticInfo":
        return PhoneticInfo(
            target_text=target_text or self.target_text,
            source=source or self.source,
            lang=self.lang,
            us=self.us,
            uk=self.uk,
            general=self.general,
            provider=self.provider,
        )


def clean_ipa(raw: str, *, primary_only: bool = False) -> str:
    """清理音标字符串外层斜杠、方括号与多余空白。"""
    s = (raw or "").strip()
    s = s.replace("`", "").replace("**", "").strip()
    if primary_only:
        for sep in (";", "；"):
            if sep in s:
                first = s.split(sep, 1)[0].strip()
                if first:
                    s = first
                    break
    while len(s) >= 2 and ((s[0] == "/" and s[-1] == "/") or (s[0] == "[" and s[-1] == "]")):
        s = s[1:-1].strip()
    s = re.sub(r"\s+", " ", s)
    return s


def strip_word_punctuation(text: str) -> str:
    """去除词首尾常见标点与引号，保留内部连字符/撇号。"""
    return (text or "").strip().strip(".,!?;:\"'`()[]{}<>《》「」『』（）—–…")


def is_english_single_word(text: str) -> bool:
    clean = strip_word_punctuation(text)
    if not clean or _URL_OR_PATH_RE.match(clean):
        return False
    if " " in clean or "\n" in clean or "\t" in clean:
        return False
    return bool(_EN_SINGLE_WORD_RE.match(clean))


def extract_short_english_words(text: str, max_words: int = 4) -> list[str]:
    """如果文本是 1~max_words 个英文词组成的短语，返回词列表；否则返回空列表。"""
    s = (text or "").strip()
    if not s or "\n" in s or _URL_OR_PATH_RE.match(s) or len(s) > 80:
        return []
    # 包含中文/日文/韩文时不当作纯英文短语
    for ch in s:
        code = ord(ch)
        if 0x3040 <= code <= 0x30FF or 0x4E00 <= code <= 0x9FFF or 0xAC00 <= code <= 0xD7AF:
            return []
    # 如果包含数字或代码符号（_ / \ @ =），不强查词典
    if re.search(r"[0-9_\\/@=<>]", s):
        return []
    words = _EN_TOKEN_RE.findall(s)
    if 1 <= len(words) <= max_words:
        return words
    return []


def extract_speakable_english(translated_body: str) -> str:
    """从中译英的详细输出中提取干净的可朗读英文主译文。"""
    text = (translated_body or "").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    first = lines[0]
    # 去掉诸如 "n. " / "adj. " / "v. " 词性前缀
    first = re.sub(r"^(?:(?:n|v|vt|vi|adj|adv|prep|conj|pron|int|num|art)\.\s*)+", "", first, flags=re.I)
    # 去掉末尾补充括号注释
    first = re.sub(r"\s*[（(][^()（）]{1,40}[)）]\s*$", "", first).strip()
    # 如果用分号/斜杠列了多个近义译法，取第一个最核心的朗读
    for sep in ("；", ";", " / "):
        if sep in first:
            cand = first.split(sep, 1)[0].strip()
            if cand:
                first = cand
                break
    return first or lines[0]


def strip_pos_for_tts(text: str) -> str:
    """清理词典格式中的词性缩写与列表符号，供「读译文」更自然朗读（不改动显示与复制文本）。"""
    if not text:
        return ""
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 去掉行首词性缩写（如 n. / adj. / vt.）
        line = re.sub(
            r"^(?:(?:n|v|vt|vi|adj|adv|prep|conj|pron|int|num|art)\.\s*)+",
            "",
            line,
            flags=re.I,
        )
        # 去掉项目符号与方括号，避免 TTS 念出多余符号
        line = re.sub(r"^[·•\-]\s*", "", line)
        line = line.replace("【", "").replace("】", "：")
        line = re.sub(r"：{2,}", "：", line).strip("： ").strip()
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines) or text.strip()


def parse_phonetic_payload(
    payload: str,
    *,
    target_text: str,
    source: str,
    lang: str,
    provider: str = "llm",
) -> PhoneticInfo | None:
    """将单行音标文本（如 `美 /.../ 英 /.../` 或 `/.../` 或 `ありがとう / arigatō`）解析为 PhoneticInfo。"""
    clean = (payload or "").strip()
    clean = clean.replace("**", "").replace("`", "").strip()
    if not clean or clean in ("无", "无音标", "N/A", "none", "-"):
        return None

    us = ""
    uk = ""
    for pat in _US_PATTERNS:
        m = pat.search(clean)
        if m:
            us = clean_ipa(m.group(1))
            break
    for pat in _UK_PATTERNS:
        m = pat.search(clean)
        if m:
            uk = clean_ipa(m.group(1))
            break

    if us or uk:
        return PhoneticInfo(
            target_text=target_text,
            source=source,
            lang=lang,
            us=us,
            uk=uk,
            provider=provider,
        )

    # 非美英双标情况：短语/短句 IPA，或日语假名/罗马音
    if lang == "en":
        matches = _ANY_IPA_RE.findall(clean)
        if matches:
            parts = [clean_ipa(a or b) for a, b in matches if clean_ipa(a or b)]
            if parts:
                joined = " ".join(parts)
                return PhoneticInfo(
                    target_text=target_text,
                    source=source,
                    lang="en",
                    general=joined,
                    provider=provider,
                )
        # 兜底：若模型直接输出了含 IPA 符号的读音串
        if len(clean) <= 220:
            return PhoneticInfo(
                target_text=target_text,
                source=source,
                lang="en",
                general=clean_ipa(clean),
                provider=provider,
            )
        return None

    # 日语/韩语等读音（假名 / 罗马音）
    if len(clean) <= 220:
        return PhoneticInfo(
            target_text=target_text,
            source=source,
            lang=lang,
            general=clean,
            provider=provider,
        )
    return None


def split_phonetic_and_body(
    raw_text: str,
    *,
    target_text: str,
    source: str,
    lang: str,
    is_final: bool = True,
) -> tuple[PhoneticInfo | None, str]:
    """从大模型输出中分离 `【音标】...`（支持尾行、首行或同行内联）与干净的正文译文，支持流式防闪烁。"""
    if not raw_text:
        return None, ""

    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    info: PhoneticInfo | None = None
    body_lines: list[str] = []

    for idx, line in enumerate(lines):
        is_last_line = idx == len(lines) - 1
        stripped = line.strip()
        if not stripped:
            body_lines.append("")
            continue

        # 1. 整行就是音标行
        m = _PHONETIC_PREFIX_RE.match(stripped)
        if m:
            payload = m.group(1).strip()
            if not is_last_line or is_final:
                parsed = parse_phonetic_payload(
                    payload,
                    target_text=target_text,
                    source=source,
                    lang=lang,
                    provider="llm",
                )
                if parsed is not None:
                    info = parsed
            continue

        # 2. 同行内联（如 "partner【音标】美 /.../ 英 /.../"）
        im = _INLINE_PHONETIC_TAG_RE.search(line)
        if im:
            left = line[: im.start()].rstrip()
            if left:
                body_lines.append(left)
            payload = im.group(1).strip()
            if not is_last_line or is_final:
                parsed = parse_phonetic_payload(
                    payload,
                    target_text=target_text,
                    source=source,
                    lang=lang,
                    provider="llm",
                )
                if parsed is not None:
                    info = parsed
            continue

        # 3. 流式阶段最后一行若正在输出音标前缀（整行或同行末尾），暂缓显示防闪烁
        if not is_final and is_last_line:
            low = stripped.lower()
            if len(stripped) <= 12 and any(pref.startswith(low) for pref in _POSSIBLE_PREFIXES):
                continue
            trimmed = line
            low_line = line.lower()
            for tag in _INLINE_PARTIAL_TAGS:
                for k in range(min(len(tag) - 1, len(low_line)), 0, -1):
                    if tag.startswith(low_line[-k:]):
                        trimmed = line[:-k].rstrip()
                        break
                if trimmed != line:
                    break
            if trimmed:
                body_lines.append(trimmed)
            continue

        body_lines.append(line)

    while body_lines and not body_lines[0].strip():
        body_lines.pop(0)
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()

    return info, "\n".join(body_lines).strip()


def is_phonetic_only_output(raw_text: str) -> bool:
    """判断大模型输出是否异常地只包含音标行而缺失正文译文。"""
    if not (raw_text or "").strip():
        return False
    _info, body = split_phonetic_and_body(
        raw_text, target_text="", source="orig", lang="en", is_final=True
    )
    return not body.strip()


class _PhoneticCache:
    """线程安全的本地 LRU 词典音标缓存（持久化至 cache/phonetics.json）。"""

    def __init__(self, path: Path, max_entries: int = 3000) -> None:
        self._path = path
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._data: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._dirty = 0
        self._last_save = 0.0
        self._load()

    def _load(self) -> None:
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(k, str) and isinstance(v, dict):
                        us = clean_ipa(str(v.get("us") or ""))
                        uk = clean_ipa(str(v.get("uk") or ""))
                        if us or uk:
                            self._data[k] = {"us": us, "uk": uk}
                while len(self._data) > self._max_entries:
                    self._data.popitem(last=False)
        except Exception as exc:
            logger.debug("加载本地音标缓存失败（将忽略）: %s", exc)

    def _save_locked(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (self._dirty < 1 or (now - self._last_save) < 2.0):
            return
        try:
            ensure_dirs()
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(self._path)
            self._dirty = 0
            self._last_save = now
        except Exception as exc:
            logger.debug("保存本地音标缓存失败: %s", exc)

    def get(self, word_key: str) -> tuple[str, str] | None:
        with self._lock:
            val = self._data.get(word_key)
            if val is not None:
                self._data.move_to_end(word_key)
                return val.get("us", ""), val.get("uk", "")
            return None

    def put(self, word_key: str, us: str, uk: str) -> None:
        us_c = clean_ipa(us)
        uk_c = clean_ipa(uk)
        if not us_c and not uk_c:
            return
        with self._lock:
            self._data[word_key] = {"us": us_c, "uk": uk_c}
            self._data.move_to_end(word_key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)
            self._dirty += 1
            self._save_locked(force=False)

    def flush(self) -> None:
        with self._lock:
            if self._dirty > 0:
                self._save_locked(force=True)


class PhoneticResolver:
    """英文词典音标查询器（有道词典 JSON 优先 + Free Dictionary API 兜底 + 本地持久化缓存）。"""

    def __init__(self) -> None:
        self._http = httpx.Client(
            timeout=httpx.Timeout(4.0, connect=2.5),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/132.0.0.0 Safari/537.36"
                )
            },
        )
        self._cache = _PhoneticCache(CACHE_DIR / "phonetics.json")
        self._miss_lock = threading.Lock()
        self._miss_cache: OrderedDict[str, float] = OrderedDict()
        self._miss_max_entries = 500
        self._miss_ttl_sec = 1800.0

    def _is_known_miss(self, key: str) -> bool:
        now = time.monotonic()
        with self._miss_lock:
            ts = self._miss_cache.get(key)
            if ts is None:
                return False
            if now - ts > self._miss_ttl_sec:
                self._miss_cache.pop(key, None)
                return False
            self._miss_cache.move_to_end(key)
            return True

    def _record_miss(self, key: str) -> None:
        now = time.monotonic()
        with self._miss_lock:
            self._miss_cache[key] = now
            self._miss_cache.move_to_end(key)
            while len(self._miss_cache) > self._miss_max_entries:
                self._miss_cache.popitem(last=False)

    def close(self) -> None:
        self._cache.flush()
        try:
            self._http.close()
        except Exception:
            pass

    def _query_youdao(self, word: str) -> tuple[str, str]:
        resp = self._http.get(
            "https://dict.youdao.com/jsonapi",
            params={
                "q": word,
                "dicts": '{"count":1,"dicts":[["ec"]]}',
            },
        )
        resp.raise_for_status()
        data = resp.json()
        ec = data.get("ec") if isinstance(data, dict) else None
        words = ec.get("word") if isinstance(ec, dict) else None
        if not isinstance(words, list) or not words:
            return "", ""
        entry = words[0] if isinstance(words[0], dict) else {}
        us = clean_ipa(str(entry.get("usphone") or ""), primary_only=True)
        uk = clean_ipa(str(entry.get("ukphone") or ""), primary_only=True)
        if not us and not uk:
            gen = clean_ipa(str(entry.get("phone") or ""), primary_only=True)
            if gen:
                us = gen
        return us, uk

    def _query_free_dict(self, word: str) -> tuple[str, str]:
        resp = self._http.get(
            f"https://api.dictionaryapi.dev/api/v2/entries/en/{word}",
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list) or not data:
            return "", ""
        us = ""
        uk = ""
        fallback = ""
        for entry in data:
            if not isinstance(entry, dict):
                continue
            if not fallback and entry.get("phonetic"):
                fallback = clean_ipa(str(entry.get("phonetic") or ""))
            for item in entry.get("phonetics") or []:
                if not isinstance(item, dict):
                    continue
                txt = clean_ipa(str(item.get("text") or ""))
                if not txt:
                    continue
                audio = str(item.get("audio") or "").lower()
                if ("-us." in audio or "_us." in audio) and not us:
                    us = txt
                elif ("-uk." in audio or "_uk." in audio or "-gb." in audio) and not uk:
                    uk = txt
                elif not fallback:
                    fallback = txt
            if us and uk:
                break
        if not us and not uk and fallback:
            us = fallback
        return us, uk

    def lookup_english_word(
        self,
        word: str,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str, str]:
        """查询单个英文词的 (us, uk, provider)，未命中返回 ("", "", "")。"""
        clean = strip_word_punctuation(word)
        if not is_english_single_word(clean):
            return "", "", ""
        key = clean.lower()

        cached = self._cache.get(key)
        if cached is not None:
            return cached[0], cached[1], "cache"

        if self._is_known_miss(key):
            return "", "", ""

        if cancel_event is not None and cancel_event.is_set():
            return "", "", ""

        confirmed_miss = True
        for fn in (self._query_youdao, self._query_free_dict):
            if cancel_event is not None and cancel_event.is_set():
                return "", "", ""
            try:
                us, uk = fn(key)
                if us or uk:
                    self._cache.put(key, us, uk)
                    return us, uk, "dict"
            except httpx.HTTPStatusError as exc:
                # 404 表示词典确认未收录，其他服务端错误视为临时失败不记负缓存
                if exc.response is None or exc.response.status_code != 404:
                    confirmed_miss = False
                logger.debug(
                    "词典音标查询状态异常 (%s, %s): %s",
                    getattr(fn, "__name__", repr(fn)),
                    key,
                    exc,
                )
            except Exception as exc:
                confirmed_miss = False
                logger.debug(
                    "词典音标查询失败 (%s, %s): %s",
                    getattr(fn, "__name__", repr(fn)),
                    key,
                    exc,
                )

        if confirmed_miss and not (cancel_event is not None and cancel_event.is_set()):
            self._record_miss(key)

        return "", "", ""

    def lookup_english_text(
        self,
        text: str,
        *,
        source: str = "orig",
        allow_phrase: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> PhoneticInfo | None:
        """查询单个英文词（返回美/英双音标）或 2~4 词英文短语（拼接音标）。"""
        clean = (text or "").strip()
        if not clean:
            return None

        if is_english_single_word(clean):
            word = strip_word_punctuation(clean)
            us, uk, prov = self.lookup_english_word(word, cancel_event=cancel_event)
            if us or uk:
                return PhoneticInfo(
                    target_text=word,
                    source=source,
                    lang="en",
                    us=us,
                    uk=uk,
                    provider=prov,
                )
            return None

        if not allow_phrase:
            return None

        words = extract_short_english_words(clean, max_words=4)
        if len(words) < 2:
            return None

        if cancel_event is not None and cancel_event.is_set():
            return None

        # 并发查每个词（优先命中本地缓存）
        def _one(w: str) -> str:
            us, uk, _ = self.lookup_english_word(w, cancel_event=cancel_event)
            return us or uk

        with ThreadPoolExecutor(max_workers=min(4, len(words))) as pool:
            ipas = list(pool.map(_one, words))

        if cancel_event is not None and cancel_event.is_set():
            return None

        if all(ipas):
            return PhoneticInfo(
                target_text=clean,
                source=source,
                lang="en",
                general=" ".join(ipas),
                provider="dict",
            )
        return None
