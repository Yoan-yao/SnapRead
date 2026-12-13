"""本地离线 OCR 引擎（RapidOCR ONNX）及智能段落合并。"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Iterable

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)


@dataclass
class OcrBlock:
    x: int
    y: int
    w: int
    h: int
    text: str
    score: float = 1.0
    line_boxes: list[tuple[int, int, int, int]] = field(default_factory=list)
    translated: str = ""

    def __post_init__(self) -> None:
        if not self.line_boxes:
            self.line_boxes = [(self.x, self.y, self.w, self.h)]

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h


def _is_cjk_char(ch: str) -> bool:
    if not ch:
        return False
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def _join_texts(a: str, b: str) -> str:
    a = a.rstrip()
    b = b.lstrip()
    if not a:
        return b
    if not b:
        return a
    # 英文断词连字符处理
    if a.endswith("-") and len(a) >= 2 and a[-2].isalpha() and b[0].isalpha():
        return a[:-1] + b
    if _is_cjk_char(a[-1]) and _is_cjk_char(b[0]):
        return a + b
    if _is_cjk_char(a[-1]) or _is_cjk_char(b[0]):
        return a + b
    return f"{a} {b}"


def _sample_box_bg(arr_rgb: np.ndarray | None, blk: OcrBlock) -> tuple[float, float, float] | None:
    """采样单个 OCR 框外围一圈的背景中位色，用于防止把不同底色按钮合并。"""
    if arr_rgb is None:
        return None
    img_h, img_w = arr_rgb.shape[:2]
    pad = 3
    x1 = max(0, blk.x - pad)
    y1 = max(0, blk.y - pad)
    x2 = min(img_w, blk.x2 + pad)
    y2 = min(img_h, blk.y2 + pad)
    samples: list[np.ndarray] = []
    if y1 < blk.y:
        samples.append(arr_rgb[y1 : blk.y, x1:x2].reshape(-1, 3))
    if blk.y2 < y2:
        samples.append(arr_rgb[blk.y2 : y2, x1:x2].reshape(-1, 3))
    if x1 < blk.x:
        samples.append(arr_rgb[y1:y2, x1 : blk.x].reshape(-1, 3))
    if blk.x2 < x2:
        samples.append(arr_rgb[y1:y2, blk.x2 : x2].reshape(-1, 3))
    if not samples:
        return None
    pts = np.concatenate(samples, axis=0)
    if len(pts) == 0:
        return None
    med = np.median(pts, axis=0)
    return float(med[0]), float(med[1]), float(med[2])


def _bg_similar(
    c1: tuple[float, float, float] | None,
    c2: tuple[float, float, float] | None,
    threshold: float = 35.0,
) -> bool:
    if c1 is None or c2 is None:
        return True
    return (abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2])) / 3.0 <= threshold


def _merge_same_line(
    blocks: list[OcrBlock],
    arr_rgb: np.ndarray | None = None,
) -> list[OcrBlock]:
    if len(blocks) <= 1:
        return blocks

    sorted_blocks = sorted(blocks, key=lambda b: (b.y, b.x))
    bgs = [_sample_box_bg(arr_rgb, b) for b in sorted_blocks]
    used = [False] * len(sorted_blocks)
    merged: list[OcrBlock] = []

    for i, base in enumerate(sorted_blocks):
        if used[i]:
            continue
        used[i] = True
        group = [base]
        base_bg = bgs[i]

        changed = True
        while changed:
            changed = False
            g_y1 = min(b.y for b in group)
            g_y2 = max(b.y2 for b in group)
            g_h = max(1, g_y2 - g_y1)
            g_x1 = min(b.x for b in group)
            g_x2 = max(b.x2 for b in group)

            for j, cand in enumerate(sorted_blocks):
                if used[j]:
                    continue
                overlap_y = min(g_y2, cand.y2) - max(g_y1, cand.y)
                min_h = max(1, min(g_h, cand.h))
                if overlap_y / min_h < 0.55:
                    continue
                if not (0.55 <= cand.h / max(1, g_h) <= 1.85):
                    continue
                # 底色明显不同（如白色 Cancel 按钮与绿色 Commit 按钮）绝不合并
                if not _bg_similar(base_bg, bgs[j]):
                    continue
                # 水平距离足够近才合并到同一行（防止把相邻按钮/两列文字拼在一起）
                h_gap = max(cand.x - g_x2, g_x1 - cand.x2)
                if h_gap <= max(g_h, cand.h) * 0.95:
                    used[j] = True
                    group.append(cand)
                    changed = True

        group.sort(key=lambda b: b.x)
        text = ""
        line_boxes: list[tuple[int, int, int, int]] = []
        for item in group:
            text = _join_texts(text, item.text)
            line_boxes.extend(item.line_boxes)

        x1 = min(b.x for b in group)
        y1 = min(b.y for b in group)
        x2 = max(b.x2 for b in group)
        y2 = max(b.y2 for b in group)
        avg_score = sum(b.score for b in group) / len(group)
        merged.append(
            OcrBlock(
                x=x1,
                y=y1,
                w=max(1, x2 - x1),
                h=max(1, y2 - y1),
                text=text,
                score=avg_score,
                line_boxes=line_boxes,
            )
        )

    return merged


def _is_standalone_list_item(text: str) -> bool:
    """判断单行文本是否更像独立的文件名、标识符或短菜单标签，而非跨行正文。"""
    s = text.strip()
    if not s:
        return True
    # 以项目常见前缀/列表符号开头
    if re.match(r"^\s*([•·\-*._]|\d+[.)、])\s*", s):
        return True
    # 单个英文/代码标识符（无空格，如 app / assets / cache / logs / recordings / config.json）
    if " " not in s and re.fullmatch(r"[A-Za-z0-9_.\-/\\:]+", s):
        return True
    return False


def merge_paragraphs(
    blocks: list[OcrBlock],
    arr_rgb: np.ndarray | None = None,
) -> list[OcrBlock]:
    """先合并同行碎片，再按行距与左对齐/重叠关系合并自然段，提升翻译连贯性。"""
    if len(blocks) <= 1:
        return blocks

    lines = _merge_same_line(blocks, arr_rgb=arr_rgb)
    lines.sort(key=lambda b: (b.y, b.x))

    paragraphs: list[OcrBlock] = []
    para_bgs: list[tuple[float, float, float] | None] = []
    for line in lines:
        attached = False
        line_is_label = _is_standalone_list_item(line.text)
        line_bg = _sample_box_bg(arr_rgb, line)

        for idx in range(len(paragraphs) - 1, -1, -1):
            para = paragraphs[idx]
            last_box = para.line_boxes[-1]
            last_x, last_y, last_w, last_h = last_box
            last_y2 = last_y + last_h

            v_gap = line.y - last_y2
            ref_h = max(10, min(last_h, line.h))

            # 行距合理
            if not (-ref_h * 0.35 <= v_gap <= ref_h * 0.85):
                continue
            # 字号接近
            if not (0.68 <= line.h / max(1, last_h) <= 1.48):
                continue
            # 底色不同不跨行合并
            if not _bg_similar(para_bgs[idx], line_bg):
                continue

            # 水平重叠或左对齐检查（避免多栏/左右按钮误合）
            overlap_x = min(para.x2, line.x2) - max(para.x, line.x)
            min_w = max(1, min(para.w, line.w))
            left_aligned = abs(para.x - line.x) <= ref_h * 2.2
            horiz_ok = (overlap_x / min_w >= 0.35) or (left_aligned and overlap_x > 0)
            if not horiz_ok:
                continue

            # 避免把文件名列表、侧边栏菜单等独立短标签误合并成同一自然段
            if line_is_label:
                continue
            if len(para.line_boxes) == 1 and _is_standalone_list_item(para.text):
                continue
            # 两行都很短（如短菜单项），且上一行没有宽到像自然段折行，不强行合并
            if (
                len(para.line_boxes) == 1
                and last_w < ref_h * 8.5
                and line.w < ref_h * 8.5
                and not para.text.rstrip().endswith((",", "，", "、", "-", "—"))
            ):
                continue
            # 自然段折行时上一行通常已撑满行宽，若上一行明显短于下一行（如两个单选框选项），说明上一行已独立结束
            if last_w < line.w * 0.78 and not para.text.rstrip().endswith((",", "，", "、", "-", "—")):
                continue

            para.text = _join_texts(para.text, line.text)
            para.line_boxes.extend(line.line_boxes)
            nx1 = min(para.x, line.x)
            ny1 = min(para.y, line.y)
            nx2 = max(para.x2, line.x2)
            ny2 = max(para.y2, line.y2)
            para.x = nx1
            para.y = ny1
            para.w = max(1, nx2 - nx1)
            para.h = max(1, ny2 - ny1)
            para.score = (para.score + line.score) / 2.0
            attached = True
            break

        if not attached:
            paragraphs.append(line)
            para_bgs.append(line_bg)

    paragraphs.sort(key=lambda b: (b.y, b.x))
    return paragraphs


class OcrEngine:
    """线程安全、按需懒加载的本地 RapidOCR 引擎。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ocr = None
        self._prewarming = False

    def prewarm(self) -> None:
        """在后台守护线程中提前加载 RapidOCR 模型，消除首次截图冷启动等待。"""
        if self._ocr is not None or self._prewarming:
            return
        self._prewarming = True

        def _worker() -> None:
            try:
                self._ensure_loaded()
            except Exception as exc:
                logger.warning("后台预热 RapidOCR 失败: %s", exc)
            finally:
                self._prewarming = False

        threading.Thread(target=_worker, name="RapidOCR-Prewarm", daemon=True).start()

    def _ensure_loaded(self):
        if self._ocr is None:
            with self._lock:
                if self._ocr is None:
                    logger.info("首次加载本地 RapidOCR 模型...")
                    from rapidocr_onnxruntime import RapidOCR

                    self._ocr = RapidOCR()
                    logger.info("RapidOCR 加载完成")
        return self._ocr

    def recognize(self, image: Image.Image, merge: bool = True) -> list[OcrBlock]:
        ocr = self._ensure_loaded()
        rgb = image.convert("RGB")
        arr = np.array(rgb)
        # RapidOCR/OpenCV 期望 BGR
        bgr = arr[:, :, ::-1].copy()

        with self._lock:
            result, _elapse = ocr(bgr)

        if not result:
            return []

        blocks: list[OcrBlock] = []
        for item in result:
            if not item or len(item) < 2:
                continue
            poly, text = item[0], item[1]
            score = float(item[2]) if len(item) >= 3 and item[2] is not None else 1.0
            clean_text = (text or "").strip()
            if not clean_text:
                continue
            xs = [int(round(pt[0])) for pt in poly]
            ys = [int(round(pt[1])) for pt in poly]
            x1 = max(0, min(xs))
            y1 = max(0, min(ys))
            x2 = min(rgb.width, max(xs))
            y2 = min(rgb.height, max(ys))
            if x2 <= x1 or y2 <= y1:
                continue
            blocks.append(
                OcrBlock(
                    x=x1,
                    y=y1,
                    w=x2 - x1,
                    h=y2 - y1,
                    text=clean_text,
                    score=score,
                )
            )

        if merge and len(blocks) > 1:
            blocks = merge_paragraphs(blocks, arr_rgb=arr)
        else:
            blocks.sort(key=lambda b: (b.y, b.x))
        return blocks

    @staticmethod
    def join_all_text(blocks: Iterable[OcrBlock]) -> str:
        return "\n".join(b.text for b in blocks if b.text.strip())
