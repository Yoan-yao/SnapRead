"""多源翻译引擎：Bing/Google 免费免 Key 直连 + OpenAI 兼容大模型 API（支持连接池、流式输出、分块流式原位翻译与本地缓存）。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import httpx

from .paths import CACHE_DIR, ensure_dirs
from .phonetics import (
    PhoneticInfo,
    PhoneticResolver,
    extract_short_english_words,
    extract_speakable_english,
    is_english_single_word,
    is_phonetic_only_output,
    split_phonetic_and_body,
)

logger = logging.getLogger(__name__)

LANG_NAMES = {
    "zh-Hans": "Simplified Chinese",
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
}

GOOGLE_LANG_MAP = {
    "zh-Hans": "zh-CN",
    "en": "en",
    "ja": "ja",
    "ko": "ko",
}

_BATCH_LINE_RE = re.compile(
    r"^\s*(?:\[)?(\d+)(?:\])?\s*(?:\|\|\||\|\|)\s*(.+?)\s*$"
)


def detect_primary_lang(text: str) -> str:
    """粗略判断文本主语种：zh / ja / ko / en。"""
    han = 0
    kana = 0
    hangul = 0
    latin = 0
    for ch in text:
        code = ord(ch)
        if 0x3040 <= code <= 0x30FF:
            kana += 1
        elif 0xAC00 <= code <= 0xD7AF:
            hangul += 1
        elif 0x4E00 <= code <= 0x9FFF:
            han += 1
        elif ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            latin += 1

    if kana >= 2:
        return "ja"
    if hangul >= 2:
        return "ko"
    if han > 0 and han >= latin * 0.35:
        return "zh"
    return "en"


def resolve_target_lang(text: str, configured_target: str) -> str:
    if configured_target and configured_target != "auto":
        return configured_target
    primary = detect_primary_lang(text)
    if primary == "zh":
        return "en"
    return "zh-Hans"


class _ThinkTagFilter:
    """流式过滤 <think>...</think> 思考过程，支持跨分片标签边界。"""

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk
        out: list[str] = []
        while self._buf:
            if self._in_think:
                end_idx = self._buf.find("</think>")
                if end_idx != -1:
                    self._buf = self._buf[end_idx + len("</think>") :]
                    self._in_think = False
                else:
                    # 保留尾部可能的不完整 </think>
                    if len(self._buf) > 10:
                        self._buf = self._buf[-10:]
                    break
            else:
                start_idx = self._buf.find("<think>")
                if start_idx != -1:
                    if start_idx > 0:
                        out.append(self._buf[:start_idx])
                    self._buf = self._buf[start_idx + len("<think>") :]
                    self._in_think = True
                else:
                    # 如果末尾可能是 "<think>" 的前缀，先留住最多 6 个字符
                    keep = 0
                    for k in range(min(6, len(self._buf)), 0, -1):
                        if "<think>".startswith(self._buf[-k:]):
                            keep = k
                            break
                    if keep:
                        if len(self._buf) > keep:
                            out.append(self._buf[:-keep])
                        self._buf = self._buf[-keep:]
                    else:
                        out.append(self._buf)
                        self._buf = ""
                    break
        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._buf = ""
            return ""
        rest = self._buf
        self._buf = ""
        return rest


class _TranslationCache:
    """线程安全的本地 LRU 翻译缓存（内存 + JSON 轻量持久化）。"""

    def __init__(self, path: Path, max_entries: int = 1500) -> None:
        self._path = path
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._data: OrderedDict[str, str] = OrderedDict()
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
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        self._data[k] = v
                while len(self._data) > self._max_entries:
                    self._data.popitem(last=False)
        except Exception as exc:
            logger.debug("加载本地翻译缓存失败（将忽略）: %s", exc)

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
            logger.debug("保存本地翻译缓存失败: %s", exc)

    def get(self, key: str) -> str | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: str, value: str) -> None:
        clean = (value or "").strip()
        if not clean:
            return
        with self._lock:
            self._data[key] = clean
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)
            self._dirty += 1
            self._save_locked(force=False)

    def flush(self) -> None:
        with self._lock:
            if self._dirty > 0:
                self._save_locked(force=True)


class TranslatorEngine:
    """支持流式输出、分块流式原位翻译、连接池复用与本地缓存的多源翻译引擎。"""

    def __init__(self) -> None:
        self._http = httpx.Client(
            timeout=httpx.Timeout(40.0, connect=10.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
        self._cache = _TranslationCache(CACHE_DIR / "translations.json")
        self._phonetics = PhoneticResolver()

    @property
    def phonetics(self) -> PhoneticResolver:
        return self._phonetics

    def close(self) -> None:
        self._cache.flush()
        self._phonetics.close()
        try:
            self._http.close()
        except Exception:
            pass

    @staticmethod
    def _make_cache_key(
        text: str,
        target: str,
        cfg: dict[str, Any],
        inplace: bool,
        detailed: bool = False,
    ) -> str:
        provider = (cfg.get("provider") or "auto").lower()
        if provider == "openai":
            base_url = (cfg.get("openai_base_url") or "https://open.bigmodel.cn/api/paas/v4").strip().rstrip("/")
            model = (cfg.get("openai_model") or "glm-4.7-flash").strip()
            explain = bool(cfg.get("explain_terms", True))
        else:
            base_url = ""
            model = ""
            explain = False
        parts: list[Any] = [provider, base_url, model, target, explain, bool(inplace), text.strip()]
        if provider == "openai" and detailed and not inplace:
            show_phonetics = bool(cfg.get("show_phonetics", True))
            parts.append("detailed_v5" if show_phonetics else "detailed_v2")
        raw = json.dumps(parts, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _translate_bing_batch(self, texts: list[str], target: str) -> list[str]:
        results: list[str] = []
        headers = {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/132.0.0.0 Safari/537.36 Edg/132.0.0.0"
            ),
        }
        chunk_size = 25
        for i in range(0, len(texts), chunk_size):
            chunk = texts[i : i + chunk_size]
            resp = self._http.post(
                "https://edge.microsoft.com/translate/translatetext",
                params={
                    "from": "",
                    "to": target,
                    "isEnterpriseClient": "false",
                },
                headers=headers,
                json=chunk,
                timeout=15.0,
            )
            resp.raise_for_status()
            data = resp.json()
            for item in data:
                trans_list = item.get("translations") or []
                results.append(trans_list[0].get("text", "") if trans_list else "")
        return results

    def _translate_google_single(self, text: str, target: str) -> str:
        tl = GOOGLE_LANG_MAP.get(target, target)
        resp = self._http.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": tl,
                "dt": "t",
                "q": text,
            },
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data or not data[0]:
            return ""
        return "".join(seg[0] for seg in data[0] if seg and seg[0])

    def _translate_google_batch(self, texts: list[str], target: str) -> list[str]:
        results: list[str] = []
        for t in texts:
            if not t.strip():
                results.append("")
            else:
                results.append(self._translate_google_single(t, target))
        return results

    def _build_openai_system_prompt(
        self,
        target: str,
        batch: bool,
        explain_terms: bool,
        inplace: bool = False,
        detailed: bool = False,
        show_phonetics: bool = False,
    ) -> str:
        lang_name = LANG_NAMES.get(target, target)

        # 1. 原位截图翻译（无论批量还是单块，一律保持精炼单行，绝不撑破原图排版）
        if inplace or batch:
            if target == "zh-Hans" and explain_terms:
                if batch:
                    return (
                        "你是精准的屏幕界面与图文翻译助手。输入是多行带编号文本，每行格式为「编号|||原文」。\n"
                        "请将每一行翻译为自然、精炼的简体中文，用于直接原位覆盖回原截图。\n"
                        "严格要求：\n"
                        "1. 按输入顺序逐行输出，每行必须严格使用「编号|||译文」格式（例如：0|||设置），不要输出代码块、空行或任何多余说明。\n"
                        "2. 译文内部不要换行；结合全部行的上下文统一译法，常见公司名、人名、界面词尽量译为自然中文。\n"
                        "3. 若某项是孤立的晦涩缩写或文件格式（如 ONNX、WHL、DLL），可附带 8 字以内的简短括号注释；保持整体简短，避免撑破原图排版。"
                    )
                return (
                    "你是精准的屏幕界面与图文翻译助手。请将用户输入翻译为自然、精炼的简体中文，用于直接原位覆盖回原截图。\n"
                    "严格要求：\n"
                    "1. 只输出一行简洁译文，不要换行，不要词典展开、例句或多余说明，避免撑破原图排版。\n"
                    "2. 仅当输入是孤立的晦涩缩写或文件格式（如 ONNX、WHL、DLL）时，才可附带 8 字以内的简短括号注释。"
                )
            if batch:
                return (
                    f"You are a concise, accurate translator. The input consists of numbered lines in the format `index|||text`. "
                    f"Translate each line into {lang_name}. "
                    "Output ONLY one line per item in the exact format `index|||translation` in the same order. "
                    "Do not add markdown fences, blank lines, or explanations, and do not put newlines inside a translation."
                )
            return (
                f"You are a concise, accurate translator for in-place screenshot overlay. Translate the user text into {lang_name}. "
                "Output ONLY a single short line without explanations, quotes, newlines, or markdown wrappers."
            )

        phonetic_rule_zh = (
            "\n- 音标（原文为不超过 18 词的英文或日文时，必须在全部译文之后另起一行输出；绝不能只输出音标）：\n"
            "  英文单个词写「【音标】美 /.../ 英 /.../」，英文短语/短句写「【音标】/.../」，日文写「【音标】假名 / 罗马音」；超过 18 词的长段落或纯数字代码不写音标。"
            if show_phonetics
            else ""
        )

        phonetic_example_zh = (
            "\n\n示例：\n"
            "输入：cookie\n输出：\nn. 饼干\n【专业/多义】\n· 计算机：网站保存在浏览器中的小型数据文件\n【音标】美 /ˈkʊki/ 英 /ˈkʊki/\n\n"
            "输入：How are you?\n输出：\n你好吗？\n【音标】/haʊ ɑːr juː/"
            if show_phonetics
            else ""
        )

        # 2. 划词翻译小窗 / 主窗口：词典 + 专业术语详细模式（译文在前、音标在末行，简洁示范防跑偏）
        if detailed and explain_terms:
            if target == "zh-Hans":
                return (
                    "你是精准简洁的英汉词典与翻译助手，直接输出纯文本（严禁 Markdown、寒暄、例句，严禁重复英文原文）。\n\n"
                    "规则：\n"
                    "- 单个词/短语/品牌名：第 1 行必须直接写出核心中文译义（普通词附词性，如：n. 饼干；品牌/软件名写简明中文定位，如：即时通讯软件（Meta 旗下））。仅当确有真实专业领域多义时，再换行写「【专业/多义】」并用「· 领域：简明释义」列 1~2 条；不要胡编，不要漏写第 1 行译义。\n"
                    "- 完整句子/段落：直接给出自然流畅的中文译文。普通日常句子（如 How are you doing?）只给译文，不要注解常见基础词；仅当含专业术语或缩写时，空一行补充「【术语注解】」（最多 3 条）。"
                    f"{phonetic_rule_zh}"
                    f"{phonetic_example_zh}"
                )
            if target == "en":
                ph_en = (
                    "\n- 音标（核心英文译文不超过 18 词时，必须在译文之后另起一行输出；绝不能只输出音标）：\n"
                    "  单个英文词写「【音标】美 /.../ 英 /.../」，英文短语/短句写「【音标】/.../」。\n\n"
                    "示例：\n输入：伙伴\n输出：\npartner\n【音标】美 /ˈpɑːrtnər/ 英 /ˈpɑːtnər/"
                    if show_phonetics
                    else ""
                )
                return (
                    "你是精准简洁的汉英词典与翻译助手，直接输出纯文本（严禁 Markdown、例句、Line 1 标签，严禁重复中文原文）。\n\n"
                    "规则：\n"
                    "- 词语/短语：第 1 行直接写最自然的核心英文译法（如 partner）；仅在确有重要近义或专业用法时，换行补 1~2 条简短说明。\n"
                    "- 句子/段落：直接输出自然地道的英文译文。"
                    f"{ph_en}"
                )
            ph_other = (
                "\n- Phonetic (put on a new last line after the Japanese translation): `【音标】かな / romaji`."
                if (show_phonetics and target == "ja")
                else ""
            )
            return (
                f"You are an accurate, concise translator for a desktop popup window.\n"
                f"Strict rules: plain text only (no Markdown, no 'Line 1:' labels, no example sentences, do not repeat source text).\n"
                f"Directly output the {lang_name} translation first."
                f"{ph_other}"
            )

        # 3. 常规简洁翻译（关闭术语解释或测试连接时）
        if target == "zh-Hans":
            if show_phonetics and detailed:
                return (
                    "你是专业、自然的翻译助手。直接将用户输入翻译为流畅的简体中文（禁止重复英文原文，不要 Markdown 或前缀）。"
                    f"{phonetic_rule_zh}"
                )
            if explain_terms:
                return (
                    "你是专业、自然且贴心的翻译助手。请将用户输入翻译为自然流畅的简体中文。\n"
                    "要求：\n"
                    "1. 正常句子直接给出地道、易读的简体中文译文。\n"
                    "2. 如果输入包含人名、公司/品牌名、软件名、文件格式或技术缩写，优先使用通行中文译名并附简短括号说明。\n"
                    "3. 直接输出结果，不要添加“译文：”等前缀或多余寒暄。"
                )
        if show_phonetics and detailed and target == "en":
            return (
                "你是精准简洁的汉英翻译助手。直接输出自然地道的英文译文（不要 Markdown、标签或重复中文）。\n"
                "若译文不超过 18 个英文词，在译文之后另起一行附音标：单个词写「【音标】美 /.../ 英 /.../」，短语/短句写「【音标】/.../」。"
            )
        if show_phonetics and detailed and target == "ja":
            return (
                "You are a concise, accurate translator. Output the natural Japanese translation first, "
                "then on a new last line output `【音标】かな / romaji`."
            )
        return (
            f"You are a concise, accurate translator. Translate the user text into {lang_name}. "
            "Output ONLY the translation without explanations, quotes, or markdown wrappers."
        )

    @staticmethod
    def _strip_think_tags(text: str) -> str:
        return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()

    @staticmethod
    def _apply_disable_thinking(
        payload: dict[str, Any], endpoint: str, model: str, disable_thinking: bool
    ) -> list[str]:
        """根据平台与模型写入关闭思考模式字段，返回写入的字段名列表以便不兼容时降级重试。"""
        if not disable_thinking:
            return []
        ep_low = endpoint.lower()
        m_low = model.lower()
        if "bigmodel.cn" in ep_low or m_low.startswith("glm"):
            payload["thinking"] = {"type": "disabled"}
            return ["thinking"]
        if "dashscope.aliyuncs.com" in ep_low or "siliconflow.cn" in ep_low:
            payload["enable_thinking"] = False
            return ["enable_thinking"]
        return []

    @staticmethod
    def _extract_api_error_from_bytes(status_code: int, reason: str, body: bytes) -> tuple[str, str]:
        code = ""
        msg = ""
        try:
            text = body.decode("utf-8", errors="replace")
            data = json.loads(text)
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    code = str(err.get("code") or "")
                    msg = str(err.get("message") or "")
                elif isinstance(err, str):
                    msg = err
                if not msg:
                    msg = str(data.get("message") or data.get("msg") or "")
                if not code and data.get("code") is not None:
                    code = str(data.get("code"))
        except Exception:
            msg = body.decode("utf-8", errors="replace").strip()[:200]
        return code, msg or reason or "请求失败"

    def _stream_chat_completions(
        self,
        endpoint: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        extra_keys: list[str],
        on_chunk: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """向 OpenAI 兼容接口发起 SSE 流式请求，实时回调增量可见文本并返回完整译文。"""
        req_payload = dict(payload)
        req_payload["stream"] = True

        for attempt in range(3):
            if cancel_event is not None and cancel_event.is_set():
                return ""
            with self._http.stream("POST", endpoint, headers=headers, json=req_payload) as resp:
                if resp.status_code in (400, 422) and extra_keys:
                    resp.read()
                    req_payload = {k: v for k, v in req_payload.items() if k not in extra_keys}
                    extra_keys = []
                    logger.info(
                        "模型接口不接受思考开关参数（HTTP %s），自动降级重试",
                        resp.status_code,
                    )
                    continue

                if resp.status_code == 429 and attempt == 0:
                    body = resp.read()
                    code, _ = self._extract_api_error_from_bytes(
                        resp.status_code, resp.reason_phrase or "", body
                    )
                    if code != "1113":
                        time.sleep(1.2)
                        continue
                    code_part = f" [错误码 {code}]" if code else ""
                    _, msg = self._extract_api_error_from_bytes(
                        resp.status_code, resp.reason_phrase or "", body
                    )
                    raise RuntimeError(f"HTTP 429{code_part}：{msg}")

                if resp.status_code >= 400:
                    body = resp.read()
                    code, msg = self._extract_api_error_from_bytes(
                        resp.status_code, resp.reason_phrase or "", body
                    )
                    code_part = f" [错误码 {code}]" if code else ""
                    raise RuntimeError(f"HTTP {resp.status_code}{code_part}：{msg}")

                ctype = (resp.headers.get("content-type") or "").lower()
                # 兼容某些代理/接口忽略 stream=true 直接返回普通 JSON
                if "application/json" in ctype:
                    body = resp.read()
                    data = json.loads(body.decode("utf-8", errors="replace"))
                    content = (
                        data.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content")
                        or ""
                    )
                    cleaned = self._strip_think_tags(content)
                    if cleaned and on_chunk is not None:
                        on_chunk(cleaned)
                    return cleaned

                think_filter = _ThinkTagFilter()
                collected: list[str] = []
                for raw_line in resp.iter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except Exception:
                        continue
                    choices = evt.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if not piece:
                        continue
                    visible = think_filter.feed(piece)
                    if visible:
                        collected.append(visible)
                        if on_chunk is not None:
                            on_chunk(visible)

                tail = think_filter.flush()
                if tail:
                    collected.append(tail)
                    if on_chunk is not None:
                        on_chunk(tail)
                return "".join(collected).strip()

        raise RuntimeError("模型请求重试后仍失败")

    def _openai_endpoint_and_headers(
        self, cfg: dict[str, Any]
    ) -> tuple[str, dict[str, str], str, bool, bool]:
        base_url = (cfg.get("openai_base_url") or "https://open.bigmodel.cn/api/paas/v4").strip().rstrip("/")
        api_key = (cfg.get("openai_api_key") or "").strip()
        model = (cfg.get("openai_model") or "glm-4.7-flash").strip()
        explain_terms = bool(cfg.get("explain_terms", True))
        disable_thinking = bool(cfg.get("disable_thinking", True))
        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return endpoint, headers, model, explain_terms, disable_thinking

    def _translate_openai_single_stream(
        self,
        text: str,
        target: str,
        cfg: dict[str, Any],
        on_delta: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        inplace: bool = False,
        detailed: bool = False,
    ) -> str:
        endpoint, headers, model, explain_terms, disable_thinking = self._openai_endpoint_and_headers(cfg)
        show_phonetics = bool(detailed and not inplace and cfg.get("show_phonetics", True))
        sys_prompt = self._build_openai_system_prompt(
            target,
            batch=False,
            explain_terms=explain_terms,
            inplace=inplace,
            detailed=detailed,
            show_phonetics=show_phonetics,
        )
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": text},
            ],
        }
        extra_keys = self._apply_disable_thinking(payload, endpoint, model, disable_thinking)

        acc: list[str] = []

        def _on_chunk(piece: str) -> None:
            acc.append(piece)
            if on_delta is not None:
                on_delta("".join(acc))

        return self._stream_chat_completions(
            endpoint,
            headers,
            payload,
            extra_keys,
            on_chunk=_on_chunk if on_delta is not None else None,
            cancel_event=cancel_event,
        )

    def _translate_openai_batch_stream(
        self,
        texts: list[str],
        target: str,
        cfg: dict[str, Any],
        on_item: Callable[[int, str], None] | None = None,
        cancel_event: threading.Event | None = None,
        inplace: bool = True,
    ) -> list[str]:
        """单请求流式翻译多个截图块：每收到完整一行 `idx|||译文` 立即回调，漏块再低并发(<=2)补翻。"""
        n = len(texts)
        if n == 0:
            return []
        if n == 1:
            res = self._translate_openai_single_stream(
                texts[0],
                target,
                cfg,
                on_delta=None,
                cancel_event=cancel_event,
                inplace=inplace,
                detailed=False,
            )
            if on_item is not None and res:
                on_item(0, res)
            return [res]

        endpoint, headers, model, explain_terms, disable_thinking = self._openai_endpoint_and_headers(cfg)
        sys_prompt = self._build_openai_system_prompt(
            target,
            batch=True,
            explain_terms=explain_terms,
            inplace=inplace,
            detailed=False,
        )

        numbered_lines = [
            f"{i}|||{re.sub(r'[\r\n]+', ' ', t).strip()}" for i, t in enumerate(texts)
        ]
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "\n".join(numbered_lines)},
            ],
        }
        extra_keys = self._apply_disable_thinking(payload, endpoint, model, disable_thinking)

        results: list[str | None] = [None] * n
        line_buf = ""

        def _handle_line(raw_line: str) -> None:
            s = raw_line.strip()
            if not s or s.startswith("```"):
                return
            m = _BATCH_LINE_RE.match(s)
            if not m:
                return
            idx = int(m.group(1))
            val = m.group(2).strip()
            if 0 <= idx < n and val and results[idx] is None:
                results[idx] = val
                if on_item is not None:
                    on_item(idx, val)

        def _on_chunk(piece: str) -> None:
            nonlocal line_buf
            line_buf += piece
            while "\n" in line_buf:
                line, line_buf = line_buf.split("\n", 1)
                _handle_line(line)

        self._stream_chat_completions(
            endpoint,
            headers,
            payload,
            extra_keys,
            on_chunk=_on_chunk,
            cancel_event=cancel_event,
        )
        if line_buf.strip():
            _handle_line(line_buf)

        if cancel_event is not None and cancel_event.is_set():
            return [r or "" for r in results]

        # 兜底：若极少数块未被模型按格式输出，用低并发（上限 2）补翻漏项，避免触发限流
        missing = [i for i, r in enumerate(results) if r is None and texts[i].strip()]
        if missing:
            logger.info("批量流式翻译有 %d/%d 块未命中行格式，低并发补翻", len(missing), n)

            def _fix_one(idx: int) -> tuple[int, str]:
                if cancel_event is not None and cancel_event.is_set():
                    return idx, ""
                tr = self._translate_openai_single_stream(
                    texts[idx],
                    target,
                    cfg,
                    on_delta=None,
                    cancel_event=cancel_event,
                    inplace=inplace,
                    detailed=False,
                )
                return idx, tr

            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(_fix_one, idx) for idx in missing]
                for fut in as_completed(futs):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    idx, tr = fut.result()
                    results[idx] = tr
                    if on_item is not None and tr:
                        on_item(idx, tr)

        return [r or "" for r in results]

    def _translate_non_openai_batch(
        self, texts: list[str], target: str, provider: str
    ) -> tuple[list[str], str]:
        if provider == "bing":
            return self._translate_bing_batch(texts, target), "Bing免费"
        if provider == "google":
            return self._translate_google_batch(texts, target), "Google免费"

        last_err: Exception | None = None
        try:
            return self._translate_bing_batch(texts, target), "Bing免费"
        except Exception as exc:
            logger.warning("Bing 翻译失败，尝试降级到 Google: %s", exc)
            last_err = exc

        try:
            return self._translate_google_batch(texts, target), "Google免费"
        except Exception as exc:
            logger.warning("Google 翻译也失败: %s", exc)
            raise RuntimeError(f"翻译失败（Bing/Google 均不可用）：{last_err} / {exc}") from exc

    def translate_stream(
        self,
        text: str,
        cfg: dict[str, Any],
        target_override: str | None = None,
        on_delta: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        detailed: bool = False,
    ) -> tuple[str, str]:
        """单条文本流式翻译（带本地缓存），返回 (完整译文, 实际引擎名)。"""
        clean = (text or "").strip()
        if not clean:
            return "", "none"

        configured_target = target_override or cfg.get("target_lang", "auto")
        target = resolve_target_lang(clean, configured_target)
        provider = (cfg.get("provider") or "auto").lower()

        cache_key = self._make_cache_key(clean, target, cfg, inplace=False, detailed=detailed)
        cached = self._cache.get(cache_key)
        if cached is not None:
            if on_delta is not None:
                on_delta(cached)
            label = "大模型API·缓存" if provider == "openai" else "本地缓存"
            return cached, label

        if provider == "openai":
            res = self._translate_openai_single_stream(
                clean,
                target,
                cfg,
                on_delta=on_delta,
                cancel_event=cancel_event,
                inplace=False,
                detailed=detailed,
            )
            if (
                res
                and not (cancel_event is not None and cancel_event.is_set())
                and not (detailed and is_phonetic_only_output(res))
            ):
                self._cache.put(cache_key, res)
            return res, "大模型API"

        res_list, used = self._translate_non_openai_batch([clean], target, provider)
        res = res_list[0] if res_list else ""
        if res:
            self._cache.put(cache_key, res)
            if on_delta is not None:
                on_delta(res)
        return res, used

    def translate_detailed_stream(
        self,
        text: str,
        cfg: dict[str, Any],
        target_override: str | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_phonetic: Callable[[PhoneticInfo], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str, PhoneticInfo | None]:
        """小窗与划词专用流式翻译：自动分离大模型音标行 + 并行词典精准音标校验/补全。"""
        clean = (text or "").strip()
        if not clean:
            return "", "none", None

        configured_target = target_override or cfg.get("target_lang", "auto")
        src_lang = detect_primary_lang(clean)
        target_lang = resolve_target_lang(clean, configured_target)
        provider = (cfg.get("provider") or "auto").lower()
        show_phonetics = bool(cfg.get("show_phonetics", True))

        if not show_phonetics:
            body, used = self.translate_stream(
                clean,
                cfg,
                target_override=target_override,
                on_delta=on_delta,
                cancel_event=cancel_event,
                detailed=True,
            )
            return body, used, None

        # 确定音标归属：外译中读原文，中译外读译文
        phonetic_source = ""
        phonetic_lang = ""
        phonetic_target = ""
        if src_lang in ("en", "ja", "ko") and target_lang != src_lang:
            phonetic_source = "orig"
            phonetic_lang = src_lang
            phonetic_target = clean
        elif target_lang in ("en", "ja", "ko"):
            phonetic_source = "trans"
            phonetic_lang = target_lang
            phonetic_target = ""

        ph_lock = threading.Lock()
        best_phonetic: list[PhoneticInfo | None] = [None]
        has_dict_phonetic = [False]
        worker_done = [False]

        def _publish_phonetic(info: PhoneticInfo | None, *, from_dict: bool = False) -> None:
            if info is None or not info.has_content:
                return
            if cancel_event is not None and cancel_event.is_set():
                return
            should_emit = False
            with ph_lock:
                if worker_done[0]:
                    return
                if from_dict:
                    has_dict_phonetic[0] = True
                    if best_phonetic[0] != info:
                        best_phonetic[0] = info
                        should_emit = True
                else:
                    if not has_dict_phonetic[0] and best_phonetic[0] != info:
                        best_phonetic[0] = info
                        should_emit = True
            if should_emit and on_phonetic is not None:
                on_phonetic(info)

        # 原文是英文单词或 2~4 词短语：并行查询词典音标（单词直接作为权威音标，短语作精准兜底）
        dict_thread: threading.Thread | None = None
        if phonetic_source == "orig" and phonetic_lang == "en":
            single_word = is_english_single_word(clean)
            short_phrase = not single_word and len(extract_short_english_words(clean, max_words=4)) >= 2
            if single_word or short_phrase:
                def _lookup_orig() -> None:
                    info = self._phonetics.lookup_english_text(
                        clean,
                        source="orig",
                        allow_phrase=True,
                        cancel_event=cancel_event,
                    )
                    if info is not None:
                        _publish_phonetic(info, from_dict=True)

                dict_thread = threading.Thread(target=_lookup_orig, daemon=True)
                dict_thread.start()

        last_emitted_body = [""]

        def _handle_raw_delta(raw: str) -> None:
            if cancel_event is not None and cancel_event.is_set():
                return
            if provider == "openai" and phonetic_source:
                info, body = split_phonetic_and_body(
                    raw,
                    target_text=phonetic_target or clean,
                    source=phonetic_source,
                    lang=phonetic_lang,
                    is_final=False,
                )
                if info is not None:
                    # 中译外阶段先预览音标，等译文出来再更新朗读目标
                    if phonetic_source == "trans" and body:
                        speak = (
                            extract_speakable_english(body)
                            if phonetic_lang == "en"
                            else body.splitlines()[0].strip()
                        )
                        if speak:
                            info = info.with_target(speak, source="trans")
                    _publish_phonetic(info, from_dict=False)
                if body and body != last_emitted_body[0]:
                    last_emitted_body[0] = body
                    if on_delta is not None:
                        on_delta(body)
            else:
                if raw != last_emitted_body[0]:
                    last_emitted_body[0] = raw
                    if on_delta is not None:
                        on_delta(raw)

        try:
            raw_final, used = self.translate_stream(
                clean,
                cfg,
                target_override=target_override,
                on_delta=_handle_raw_delta,
                cancel_event=cancel_event,
                detailed=True,
            )

            final_body = raw_final
            llm_final_info: PhoneticInfo | None = None
            if provider == "openai" and phonetic_source:
                llm_final_info, parsed_body = split_phonetic_and_body(
                    raw_final,
                    target_text=phonetic_target or clean,
                    source=phonetic_source,
                    lang=phonetic_lang,
                    is_final=True,
                )
                if parsed_body:
                    final_body = parsed_body
                elif not (cancel_event is not None and cancel_event.is_set()):
                    # 兜底防空：若模型异常只输出了音标行而漏了译文，自动关闭音标指令补翻一次正文
                    logger.warning("大模型输出仅含音标行而缺失译文，自动补翻正文")
                    retry_cfg = dict(cfg)
                    retry_cfg["show_phonetics"] = False
                    retry_body, used = self.translate_stream(
                        clean,
                        retry_cfg,
                        target_override=target_override,
                        on_delta=on_delta,
                        cancel_event=cancel_event,
                        detailed=True,
                    )
                    final_body = retry_body or raw_final

            # 中译外：基于最终译文补齐/校验译文音标
            if (
                phonetic_source == "trans"
                and final_body
                and not (cancel_event is not None and cancel_event.is_set())
            ):
                speak_target = (
                    extract_speakable_english(final_body)
                    if phonetic_lang == "en"
                    else final_body.splitlines()[0].strip()
                )
                if llm_final_info is not None and speak_target:
                    llm_final_info = llm_final_info.with_target(speak_target, source="trans")
                    _publish_phonetic(llm_final_info, from_dict=False)

                if phonetic_lang == "en" and speak_target:
                    is_single = is_english_single_word(speak_target)
                    is_short_phrase = not is_single and len(extract_short_english_words(speak_target, max_words=4)) >= 2
                    if is_single or (is_short_phrase and best_phonetic[0] is None):
                        dict_trans = self._phonetics.lookup_english_text(
                            speak_target,
                            source="trans",
                            allow_phrase=True,
                            cancel_event=cancel_event,
                        )
                        if dict_trans is not None:
                            _publish_phonetic(dict_trans, from_dict=is_single)
            elif llm_final_info is not None:
                _publish_phonetic(llm_final_info, from_dict=False)

            if dict_thread is not None and dict_thread.is_alive():
                wait_sec = 1.2 if best_phonetic[0] is None else 0.15
                dict_thread.join(timeout=wait_sec)

            return final_body, used, best_phonetic[0]
        finally:
            with ph_lock:
                worker_done[0] = True

    def translate_batch_stream(
        self,
        texts: list[str],
        cfg: dict[str, Any],
        target_override: str | None = None,
        inplace: bool = True,
        on_item: Callable[[int, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[str], str]:
        """批量流式翻译（带逐块缓存）：命中缓存的块立即回调，未命中的块单请求流式逐块返回。"""
        if not texts:
            return [], "none"

        combined = " ".join(t for t in texts if t.strip())
        if not combined.strip():
            return ["" for _ in texts], "none"

        configured_target = target_override or cfg.get("target_lang", "auto")
        target = resolve_target_lang(combined, configured_target)
        provider = (cfg.get("provider") or "auto").lower()

        results: list[str] = [""] * len(texts)
        missing_indices: list[int] = []
        missing_texts: list[str] = []
        cache_keys: dict[int, str] = {}

        for i, t in enumerate(texts):
            clean = (t or "").strip()
            if not clean:
                continue
            ck = self._make_cache_key(clean, target, cfg, inplace=inplace)
            cache_keys[i] = ck
            cached = self._cache.get(ck)
            if cached is not None:
                results[i] = cached
                if on_item is not None:
                    on_item(i, cached)
            else:
                missing_indices.append(i)
                missing_texts.append(clean)

        if not missing_indices:
            label = "大模型API·缓存" if provider == "openai" else "本地缓存"
            return results, label

        if provider == "openai":
            def _on_sub_item(sub_idx: int, translated: str) -> None:
                orig_idx = missing_indices[sub_idx]
                results[orig_idx] = translated
                self._cache.put(cache_keys[orig_idx], translated)
                if on_item is not None:
                    on_item(orig_idx, translated)

            sub_results = self._translate_openai_batch_stream(
                missing_texts,
                target,
                cfg,
                on_item=_on_sub_item,
                cancel_event=cancel_event,
                inplace=inplace,
            )
            for sub_idx, tr in enumerate(sub_results):
                orig_idx = missing_indices[sub_idx]
                if not results[orig_idx] and tr:
                    results[orig_idx] = tr
                    self._cache.put(cache_keys[orig_idx], tr)
            self._cache.flush()
            return results, "大模型API"

        sub_results, used = self._translate_non_openai_batch(missing_texts, target, provider)
        for sub_idx, tr in enumerate(sub_results):
            orig_idx = missing_indices[sub_idx]
            results[orig_idx] = tr
            if tr:
                self._cache.put(cache_keys[orig_idx], tr)
                if on_item is not None:
                    on_item(orig_idx, tr)
        self._cache.flush()
        return results, used

    def translate_batch(
        self,
        texts: list[str],
        cfg: dict[str, Any],
        target_override: str | None = None,
        inplace: bool = False,
    ) -> tuple[list[str], str]:
        """兼容旧接口的批量翻译方法。"""
        return self.translate_batch_stream(
            texts, cfg, target_override=target_override, inplace=inplace
        )

    def translate(
        self, text: str, cfg: dict[str, Any], target_override: str | None = None
    ) -> tuple[str, str]:
        """兼容旧接口的单条翻译方法。"""
        return self.translate_stream(text, cfg, target_override=target_override)
