"""多源翻译引擎：Bing/Google 免费免 Key 直连 + OpenAI 兼容大模型 API。"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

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


class TranslatorEngine:
    """支持批量与单条翻译，默认使用微软 Edge 免鉴权直连翻译，失败自动降级到 Google。"""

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
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            chunk_size = 25
            for i in range(0, len(texts), chunk_size):
                chunk = texts[i : i + chunk_size]
                resp = client.post(
                    "https://edge.microsoft.com/translate/translatetext",
                    params={
                        "from": "",
                        "to": target,
                        "isEnterpriseClient": "false",
                    },
                    headers=headers,
                    json=chunk,
                )
                resp.raise_for_status()
                data = resp.json()
                for item in data:
                    trans_list = item.get("translations") or []
                    results.append(trans_list[0].get("text", "") if trans_list else "")
        return results

    def _translate_google_single(
        self, client: httpx.Client, text: str, target: str
    ) -> str:
        tl = GOOGLE_LANG_MAP.get(target, target)
        resp = client.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": tl,
                "dt": "t",
                "q": text,
            },
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not data or not data[0]:
            return ""
        return "".join(seg[0] for seg in data[0] if seg and seg[0])

    def _translate_google_batch(self, texts: list[str], target: str) -> list[str]:
        results: list[str] = []
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            for t in texts:
                if not t.strip():
                    results.append("")
                else:
                    results.append(self._translate_google_single(client, t, target))
        return results

    def _build_openai_system_prompt(
        self, target: str, batch: bool, explain_terms: bool
    ) -> str:
        lang_name = LANG_NAMES.get(target, target)
        if target == "zh-Hans" and explain_terms:
            if batch:
                return (
                    "你是精准的屏幕界面与图文翻译助手。请将输入 JSON 数组中的每一项翻译为自然、精炼的简体中文，用于直接原位覆盖回原截图。\n"
                    "要求：\n"
                    "1. 严格返回一个与输入数组长度和顺序完全一致的合法 JSON 字符串数组，不要输出代码块标记或任何多余说明。\n"
                    "2. 结合数组中全部文字的上下文统一译法；对常见公司名、人名、界面词和专业词尽量译为自然中文，避免直接照抄英文。\n"
                    "3. 若某项是孤立的晦涩缩写或文件格式（如 ONNX、WHL、DLL），可附带 8 字以内的简短括号注释；保持整体简短，避免撑破原图排版。"
                )
            return (
                "你是专业、自然且贴心的翻译助手。请将用户输入翻译为自然流畅的简体中文。\n"
                "要求：\n"
                "1. 正常句子直接给出地道、易读的简体中文译文。\n"
                "2. 如果输入本身是（或包含）人名、公司/品牌名、软件名、文件格式/后缀（如 JSON、ONNX、PDF、WHL）、技术缩写或晦涩专业术语，优先使用通行中文译名，并用括号附上一句简明易懂的中文说明（例如：ONNX（开放神经网络交换格式，一种通用 AI 模型文件格式）、英伟达（NVIDIA，美国 GPU 与 AI 芯片公司））。\n"
                "3. 不要把一模一样的英文原样返回而不做任何中文解释。\n"
                "4. 直接输出结果，不要添加“译文：”等前缀或多余寒暄。"
            )

        if batch:
            return (
                f"You are a concise, accurate translator. Translate each string in the given JSON array into {lang_name}. "
                "Return ONLY a valid JSON array of strings of the exact same length and order. No extra text or markdown."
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
    def _extract_api_error(resp: httpx.Response) -> tuple[str, str]:
        """从非 2xx 响应体中提取真实业务错误码与可读错误信息。"""
        code = ""
        msg = ""
        try:
            data = resp.json()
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
            msg = (resp.text or "").strip()[:200]
        return code, msg

    def _post_chat_completions(
        self,
        client: httpx.Client,
        endpoint: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        extra_keys: list[str],
    ) -> str:
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code in (400, 422) and extra_keys:
            # 某些平台或强思考模型不支持关闭思考参数，自动去掉后重试一次
            retry_payload = {k: v for k, v in payload.items() if k not in extra_keys}
            logger.info("模型接口不接受 %s 参数（HTTP %s），自动降级重试", extra_keys, resp.status_code)
            resp = client.post(endpoint, headers=headers, json=retry_payload)

        if resp.status_code == 429:
            code, _ = self._extract_api_error(resp)
            # 1113 属于余额/资源包/Key错配，重试无意义；其他 429 临时限流温和等待 1.2s 重试一次
            if code != "1113":
                time.sleep(1.2)
                resp = client.post(endpoint, headers=headers, json=payload)

        if resp.status_code >= 400:
            code, msg = self._extract_api_error(resp)
            code_part = f" [错误码 {code}]" if code else ""
            detail = msg or resp.reason_phrase or "请求失败"
            raise RuntimeError(f"HTTP {resp.status_code}{code_part}：{detail}")

        content = resp.json()["choices"][0]["message"]["content"] or ""
        return self._strip_think_tags(content)

    def _translate_openai_batch(
        self,
        texts: list[str],
        target: str,
        cfg: dict[str, Any],
        inplace: bool = False,
    ) -> list[str]:
        base_url = (cfg.get("openai_base_url") or "https://open.bigmodel.cn/api/paas/v4").strip().rstrip("/")
        api_key = (cfg.get("openai_api_key") or "").strip()
        model = (cfg.get("openai_model") or "glm-4.7-flash").strip()
        explain_terms = bool(cfg.get("explain_terms", True))
        disable_thinking = bool(cfg.get("disable_thinking", True))

        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        with httpx.Client(timeout=35.0, follow_redirects=True) as client:
            if len(texts) == 1 and not inplace:
                sys_prompt = self._build_openai_system_prompt(
                    target, batch=False, explain_terms=explain_terms
                )
                payload: dict[str, Any] = {
                    "model": model,
                    "temperature": 0.2,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": texts[0]},
                    ],
                }
                extra_keys = self._apply_disable_thinking(payload, endpoint, model, disable_thinking)
                content = self._post_chat_completions(client, endpoint, headers, payload, extra_keys)
                return [content]

            sys_prompt = self._build_openai_system_prompt(
                target, batch=True, explain_terms=explain_terms
            )
            payload = {
                "model": model,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": json.dumps(texts, ensure_ascii=False)},
                ],
            }
            extra_keys = self._apply_disable_thinking(payload, endpoint, model, disable_thinking)
            raw = self._post_chat_completions(client, endpoint, headers, payload, extra_keys)
            # 去掉可能包裹的代码块
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and len(parsed) == len(texts):
                    return [str(x) for x in parsed]
            except Exception:
                pass
            # JSON 解析失败则回退逐条翻译
            out: list[str] = []
            for t in texts:
                out.extend(self._translate_openai_batch([t], target, cfg, inplace=False))
            return out

    def translate_batch(
        self,
        texts: list[str],
        cfg: dict[str, Any],
        target_override: str | None = None,
        inplace: bool = False,
    ) -> tuple[list[str], str]:
        """批量翻译文本，返回 (译文列表, 实际使用的引擎名)。"""
        if not texts:
            return [], "none"

        combined = " ".join(t for t in texts if t.strip())
        if not combined.strip():
            return ["" for _ in texts], "none"

        configured_target = target_override or cfg.get("target_lang", "auto")
        target = resolve_target_lang(combined, configured_target)
        provider = (cfg.get("provider") or "auto").lower()

        if provider == "openai":
            return self._translate_openai_batch(texts, target, cfg, inplace=inplace), "大模型API"
        if provider == "bing":
            return self._translate_bing_batch(texts, target), "Bing免费"
        if provider == "google":
            return self._translate_google_batch(texts, target), "Google免费"

        # auto: Bing 优先，失败自动切 Google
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

    def translate(
        self, text: str, cfg: dict[str, Any], target_override: str | None = None
    ) -> tuple[str, str]:
        clean = (text or "").strip()
        if not clean:
            return "", "none"
        res, used = self.translate_batch([clean], cfg, target_override=target_override)
        return (res[0] if res else ""), used
