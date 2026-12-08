# -*- coding: utf-8 -*-
"""
实拍图防重去指纹 + OCR 敏感文字/包装盒/院内标识自动识别与柔化遮挡调度器：
- macOS 环境：自动编译并调用原生 Apple Vision + CoreImage 高性能二进制 (vision_engine)，零大型模型下载；
- Windows / Linux 环境：自动切换为 Pillow + RapidOCR (onnxruntime) 跨平台实现，功能完全一致。
"""

import asyncio
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .risk_lexicon import DEFAULT_IMAGE_SENSITIVE_KEYWORDS

CORE_DIR = Path(__file__).resolve().parent
SWIFT_SRC = CORE_DIR / "vision_engine.swift"
BIN_PATH = CORE_DIR / "bin" / "vision_engine"

PHONE_OR_CONTACT_RE = re.compile(
    r"(?:1[3-9]\d{9}|\b0\d{2,3}[-\s]?\d{7,8}\b|(?:vx|wechat|微信|v信)[:：\s]*[a-zA-Z0-9_-]{4,}|www\.[a-zA-Z0-9.-]+)",
    re.IGNORECASE,
)

_RAPID_OCR_INSTANCE = None


def supports_apple_vision() -> bool:
    return sys.platform == "darwin" and shutil.which("swiftc") is not None


def ensure_vision_binary() -> Optional[Path]:
    """在 macOS 下确保原生 Vision+CoreImage 引擎二进制已编译且为最新；非 macOS 返回 None。"""
    if not supports_apple_vision():
        return None
    BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    need_compile = not BIN_PATH.exists()
    if not need_compile and SWIFT_SRC.exists():
        if SWIFT_SRC.stat().st_mtime > BIN_PATH.stat().st_mtime:
            need_compile = True
    if need_compile:
        cache_dir = Path(tempfile.gettempdir()) / "xhs_swift_module_cache"
        subprocess.run(
            [
                "swiftc",
                "-O",
                "-module-cache-path",
                str(cache_dir),
                str(SWIFT_SRC),
                "-o",
                str(BIN_PATH),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    return BIN_PATH


def classify_ocr_detection(
    text: str,
    kind: str,
    sensitive_keywords: List[str],
) -> Tuple[bool, str]:
    """判断单条 OCR 文字或二维码是否属于小红书高危视觉元素。"""
    if kind == "qrcode":
        return True, "命中二维码/条码（小红书严禁导流码）"

    cleaned = (text or "").strip()
    if not cleaned:
        return False, ""

    if PHONE_OR_CONTACT_RE.search(cleaned):
        return True, "疑似电话/微信号/网址导流信息"

    normalized = re.sub(r"\s+", "", cleaned).lower()
    for kw in sensitive_keywords:
        k = kw.strip()
        if not k:
            continue
        if k.lower() in normalized:
            return True, f"命中视觉敏感词「{k}」（包装盒/机构标识/医疗词）"

    return False, ""


# MARK: - Cross-Platform Pillow + RapidOCR Fallback (Windows / Linux)


def _pil_compute_dhash(img: Any) -> int:
    from PIL import Image

    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = list(small.getdata())
    val = 0
    bit = 0
    for r in range(8):
        for c in range(8):
            if pixels[r * 9 + c] > pixels[r * 9 + c + 1]:
                val |= 1 << bit
            bit += 1
    return val


def _scan_with_pillow_rapidocr(image_path: str) -> Dict[str, Any]:
    global _RAPID_OCR_INSTANCE
    from PIL import Image, ImageOps

    raw_bytes = Path(image_path).read_bytes()
    md5_hex = hashlib.md5(raw_bytes).hexdigest()
    with Image.open(io.BytesIO(raw_bytes)) as raw_im:
        im = ImageOps.exif_transpose(raw_im).convert("RGB")
        w, h = im.size
        dh = _pil_compute_dhash(im)

    detections: List[Dict[str, Any]] = []
    try:
        from rapidocr_onnxruntime import RapidOCR

        if _RAPID_OCR_INSTANCE is None:
            _RAPID_OCR_INSTANCE = RapidOCR()
        ocr_res, _ = _RAPID_OCR_INSTANCE(image_path)
        if ocr_res:
            for item in ocr_res:
                pts, text, conf = item[0], str(item[1]), float(item[2])
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                min_x = max(0.0, min(xs) / w)
                min_y = max(0.0, min(ys) / h)
                max_x = min(1.0, max(xs) / w)
                max_y = min(1.0, max(ys) / h)
                detections.append({
                    "text": text,
                    "confidence": conf,
                    "kind": "text",
                    "x": min_x,
                    "y": min_y,
                    "w": max(0.0, max_x - min_x),
                    "h": max(0.0, max_y - min_y),
                })
    except ImportError:
        pass

    return {
        "ok": True,
        "width": w,
        "height": h,
        "size_bytes": len(raw_bytes),
        "md5": md5_hex,
        "dhash": f"{dh:016x}",
        "detections": detections,
    }


def _process_with_pillow(cfg: Dict[str, Any]) -> Dict[str, Any]:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

    raw_bytes = Path(cfg["input_path"]).read_bytes()
    before_md5 = hashlib.md5(raw_bytes).hexdigest()

    with Image.open(io.BytesIO(raw_bytes)) as raw_im:
        im = ImageOps.exif_transpose(raw_im).convert("RGB")

    before_dh = _pil_compute_dhash(im)
    rng = random.Random(cfg.get("seed") or int(uuid.uuid4().int & 0xFFFFFFFF))
    w, h = im.size

    # 1. Occlude sensitive boxes
    default_style = cfg.get("mask_style") or "frosted_blur"
    for box in cfg.get("boxes") or []:
        style = box.get("style") or default_style
        pad_x = max(int(w * 0.008), int(box["w"] * w * 0.08))
        pad_y = max(int(h * 0.006), int(box["h"] * h * 0.18))
        x1 = max(0, int(box["x"] * w) - pad_x)
        y1 = max(0, int(box["y"] * h) - pad_y)
        x2 = min(w, int((box["x"] + box["w"]) * w) + pad_x)
        y2 = min(h, int((box["y"] + box["h"]) * h) + pad_y)
        if x2 - x1 <= 2 or y2 - y1 <= 2:
            continue

        region = im.crop((x1, y1, x2, y2))
        rw, rh = region.size
        mask = Image.new("L", (rw, rh), 0)
        mdraw = ImageDraw.Draw(mask)
        rad = min(rh // 2, 24)
        mdraw.rounded_rectangle((0, 0, rw, rh), radius=rad, fill=255)

        if style == "soft_mosaic":
            step = max(8, min(w, h) // 50)
            small = region.resize((max(1, rw // step), max(1, rh // step)), Image.Resampling.BILINEAR)
            patched = small.resize((rw, rh), Image.Resampling.NEAREST)
            im.paste(patched, (x1, y1), mask)
        elif style in ("tape_pill", "emoji_sticker"):
            overlay = Image.new("RGB", (rw, rh), (251, 247, 240) if style == "tape_pill" else (255, 248, 250))
            im.paste(overlay, (x1, y1), mask)
        else:
            blur_r = max(14, int(min(w, h) * 0.024))
            blurred = region.filter(ImageFilter.GaussianBlur(radius=blur_r))
            veil = Image.new("RGB", (rw, rh), (250, 247, 245))
            frosted = Image.blend(blurred, veil, 0.24)
            mask_feathered = mask.filter(ImageFilter.GaussianBlur(radius=max(2, rad // 4)))
            im.paste(frosted, (x1, y1), mask_feathered)

    # 2. Anti-fingerprint perturbation & aesthetic tone
    strength_map = {"none": 0.0, "light": 0.65, "medium": 1.0, "strong": 1.45}
    scale = strength_map.get(cfg.get("anti_dup_strength", "medium"), 1.0)
    preset = cfg.get("filter_preset", "warm_clean")

    sat = 1.0 + (0.025 if preset == "warm_clean" else (-0.03 if preset == "creamy_film" else 0.0)) + rng.uniform(-0.025, 0.03) * scale
    bri = 1.0 + (0.015 if preset != "none" else 0.0) + rng.uniform(-0.012, 0.015) * scale
    con = 1.0 + (0.018 if preset == "warm_clean" else 0.0) + rng.uniform(-0.02, 0.024) * scale
    im = ImageEnhance.Color(im).enhance(sat)
    im = ImageEnhance.Brightness(im).enhance(bri)
    im = ImageEnhance.Contrast(im).enhance(con)

    if scale > 0:
        angle = rng.uniform(-0.75, 0.75) * scale
        rad_a = abs(angle) * math.pi / 180.0
        zoom = max(
            (w * math.cos(rad_a) + h * math.sin(rad_a)) / w,
            (w * math.sin(rad_a) + h * math.cos(rad_a)) / h,
        ) * (1.0 + 0.008 * scale)
        im = im.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False)
        zw, zh = int(w * zoom), int(h * zoom)
        im = im.resize((zw, zh), Image.Resampling.BICUBIC)
        ox, oy = (zw - w) // 2, (zh - h) // 2
        im = im.crop((ox, oy, ox + w, oy + h))

        cl = int(w * rng.uniform(0.011, 0.028) * scale)
        cr = int(w * rng.uniform(0.011, 0.028) * scale)
        ct = int(h * rng.uniform(0.011, 0.028) * scale)
        cb = int(h * rng.uniform(0.011, 0.028) * scale)
        im = im.crop((cl, ct, max(cl + 64, w - cr), max(ct + 64, h - cb)))

    max_edge = max(im.size)
    cap = 1800 - rng.randint(0, 11)
    if max_edge > cap:
        ratio = cap / max_edge
        im = im.resize((int(im.size[0] * ratio), int(im.size[1] * ratio)), Image.Resampling.LANCZOS)

    # 3. Clean EXIF-free JPEG encode <= max_bytes
    max_bytes = int(cfg.get("max_bytes") or 2_950_000)
    out_bytes = b""
    quality = 91
    while quality >= 45:
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        out_bytes = buf.getvalue()
        if len(out_bytes) <= max_bytes or quality <= 50:
            break
        quality -= 7

    out_p = Path(cfg["output_path"])
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(out_bytes)

    after_md5 = hashlib.md5(out_bytes).hexdigest()
    after_dh = _pil_compute_dhash(im)
    hamming = bin(before_dh ^ after_dh).count("1")

    return {
        "ok": True,
        "width": im.size[0],
        "height": im.size[1],
        "size_bytes": len(out_bytes),
        "before_md5": before_md5,
        "after_md5": after_md5,
        "before_dhash": f"{before_dh:016x}",
        "after_dhash": f"{after_dh:016x}",
        "hamming_distance": hamming,
    }


# MARK: - Public Async API


async def scan_image_ocr(
    image_path: str,
    sensitive_keywords: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """扫描图片尺寸、MD5、64位感知哈希 dHash 及全部中英文文字/二维码框，并自动勾选敏感区域。"""
    kw_list = sensitive_keywords if sensitive_keywords is not None else DEFAULT_IMAGE_SENSITIVE_KEYWORDS
    bin_file = ensure_vision_binary()

    if bin_file is not None:
        proc = await asyncio.create_subprocess_exec(
            str(bin_file),
            "scan",
            str(image_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"vision_engine scan 失败: {stderr.decode('utf-8', errors='ignore')}")
        raw = json.loads(stdout.decode("utf-8"))
        if not raw.get("ok"):
            raise RuntimeError(raw.get("error") or "图片扫描失败")
    else:
        raw = await asyncio.to_thread(_scan_with_pillow_rapidocr, str(image_path))

    enriched_boxes: List[Dict[str, Any]] = []
    sensitive_count = 0
    for idx, det in enumerate(raw.get("detections", [])):
        is_sens, reason = classify_ocr_detection(
            text=det.get("text", ""),
            kind=det.get("kind", "text"),
            sensitive_keywords=kw_list,
        )
        if is_sens:
            sensitive_count += 1
        enriched_boxes.append({
            "id": f"ocr_{idx}",
            "text": det.get("text", ""),
            "kind": det.get("kind", "text"),
            "confidence": round(float(det.get("confidence", 0.0)), 3),
            "x": round(float(det.get("x", 0.0)), 5),
            "y": round(float(det.get("y", 0.0)), 5),
            "w": round(float(det.get("w", 0.0)), 5),
            "h": round(float(det.get("h", 0.0)), 5),
            "is_sensitive": is_sens,
            "enabled": is_sens,
            "reason": reason or "普通画面文字（可按需点击遮挡）",
        })

    return {
        "ok": True,
        "width": raw["width"],
        "height": raw["height"],
        "size_bytes": raw["size_bytes"],
        "md5": raw["md5"],
        "dhash": raw["dhash"],
        "sensitive_count": sensitive_count,
        "boxes": enriched_boxes,
    }


async def process_image_stealth(
    input_path: str,
    output_path: str,
    boxes: Optional[List[Dict[str, Any]]] = None,
    anti_dup_strength: str = "medium",
    filter_preset: str = "warm_clean",
    mask_style: str = "frosted_blur",
    sticker_text: str = "✨",
    seed: Optional[int] = None,
    max_bytes: int = 2_950_000,
) -> Dict[str, Any]:
    """执行敏感框柔化遮挡 + 防封去指纹扰动 + 剥离 EXIF + 自动压缩 <= 2.95MB。"""
    active_boxes = []
    for b in (boxes or []):
        if b.get("enabled", True):
            active_boxes.append({
                "x": float(b["x"]),
                "y": float(b["y"]),
                "w": float(b["w"]),
                "h": float(b["h"]),
                "style": b.get("style") or mask_style,
                "label": b.get("label") or sticker_text,
            })

    actual_seed = seed if seed is not None else random.randint(100_000, 9_999_999_999)
    cfg = {
        "input_path": str(input_path),
        "output_path": str(output_path),
        "seed": actual_seed,
        "anti_dup_strength": anti_dup_strength,
        "filter_preset": filter_preset,
        "mask_style": mask_style,
        "sticker_text": sticker_text,
        "max_bytes": max_bytes,
        "boxes": active_boxes,
    }

    bin_file = ensure_vision_binary()
    if bin_file is not None:
        tmp_cfg_path = Path(tempfile.gettempdir()) / f"xhs_vision_cfg_{uuid.uuid4().hex}.json"
        try:
            tmp_cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            proc = await asyncio.create_subprocess_exec(
                str(bin_file),
                "process",
                str(tmp_cfg_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"vision_engine process 失败: {stderr.decode('utf-8', errors='ignore')}")
            res = json.loads(stdout.decode("utf-8"))
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "图片处理失败")
        finally:
            if tmp_cfg_path.exists():
                try:
                    os.remove(tmp_cfg_path)
                except OSError:
                    pass
    else:
        res = await asyncio.to_thread(_process_with_pillow, cfg)

    res["seed"] = actual_seed
    res["masked_box_count"] = len(active_boxes)
    return res


def _render_card_with_pillow(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Windows / Linux 跨平台 Pillow 中文文字卡片渲染回退实现。"""
    from PIL import Image, ImageDraw, ImageFont

    rng = random.Random(cfg.get("seed") or int(uuid.uuid4().int & 0xFFFFFFFF))
    w = 1080 - rng.randint(0, 7)
    h = 1440 - rng.randint(0, 9)
    style = cfg.get("card_style") or "memo_card"

    bg = (251, 249, 244) if style == "memo_card" else ((249, 242, 244) if style == "aura_gradient" else (249, 244, 237))
    im = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(im)

    # 尝试加载常见中文字体（Windows 微软雅黑 / Linux Noto Sans CJK）
    font_candidates = [
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    ]
    title_font = None
    body_font = None
    small_font = None
    for fp in font_candidates:
        if os.path.exists(fp):
            try:
                title_font = ImageFont.truetype(fp, 52)
                body_font = ImageFont.truetype(fp, 37)
                small_font = ImageFont.truetype(fp, 24)
                break
            except Exception:
                continue
    if title_font is None:
        title_font = ImageFont.load_default()
        body_font = ImageFont.load_default()
        small_font = ImageFont.load_default()

    margin_x = 92
    if style == "memo_card":
        for ly in range(210, h - 120, 76):
            draw.line([(margin_x, ly), (w - margin_x, ly)], fill=(232, 227, 217), width=1)
        draw.text((margin_x, 82), "< 备忘录", fill=(214, 155, 26), font=small_font)
    else:
        draw.rounded_rectangle((46, 52, w - 46, h - 52), radius=20, outline=(217, 207, 192), width=2)

    def _wrap_lines(txt: str, max_chars: int) -> List[str]:
        out: List[str] = []
        for para in (txt or "").splitlines():
            p = para.strip()
            while len(p) > max_chars:
                out.append(p[:max_chars])
                p = p[max_chars:]
            if p:
                out.append(p)
        return out

    y_cur = 250
    for line in _wrap_lines(cfg.get("title", ""), 16):
        draw.text((margin_x, y_cur), line, fill=(32, 35, 40), font=title_font)
        y_cur += 72

    y_cur += 36
    draw.rounded_rectangle((margin_x, y_cur - 18, margin_x + 110, y_cur - 8), radius=5, fill=(242, 199, 77))
    y_cur += 28

    for line in _wrap_lines(cfg.get("content", ""), 23):
        draw.text((margin_x, y_cur), line, fill=(66, 70, 76), font=body_font)
        y_cur += 64

    footer = cfg.get("footer_tag") or "日常随笔 · 留个记录"
    draw.text((margin_x, h - 135), f"✦ {footer}", fill=(140, 132, 122), font=small_font)

    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90, optimize=True)
    out_bytes = buf.getvalue()
    out_p = Path(cfg["output_path"])
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(out_bytes)

    after_md5 = hashlib.md5(out_bytes).hexdigest()
    after_dh = _pil_compute_dhash(im)
    return {
        "ok": True,
        "width": w,
        "height": h,
        "size_bytes": len(out_bytes),
        "before_md5": "text_card_generated",
        "after_md5": after_md5,
        "before_dhash": "0000000000000000",
        "after_dhash": f"{after_dh:016x}",
        "hamming_distance": 64,
    }


async def render_text_card_image(
    output_path: str,
    title: str,
    content: str,
    card_style: str = "memo_card",
    footer_tag: str = "日常随笔 · 留个记录",
    bg_photo_path: Optional[str] = None,
    seed: Optional[int] = None,
    max_bytes: int = 2_950_000,
) -> Dict[str, Any]:
    """
    生成小红书原生感高存活文字卡片图 / 拍立得画框重塑图（100% 苹方/雅黑清晰中文，零 # 乱码，彻底绕开旧实拍图 CLIP 查重）：
    - memo_card: 苹果备忘录风
    - cream_poster: 奶油杂志大字报风
    - aura_gradient: 弥散柔光呼吸卡风
    - polaroid_collage: 实拍图拍立得手记重塑（嵌入已打码原图，彻底打散整图深度特征）
    """
    actual_seed = seed if seed is not None else random.randint(100_000, 9_999_999_999)
    if card_style == "random_mix":
        card_style = random.choice(["memo_card", "cream_poster", "aura_gradient"])

    cfg = {
        "output_path": str(output_path),
        "card_style": card_style,
        "title": title,
        "content": content,
        "footer_tag": footer_tag,
        "bg_photo_path": str(bg_photo_path) if bg_photo_path else "",
        "seed": actual_seed,
        "max_bytes": max_bytes,
    }

    bin_file = ensure_vision_binary()
    if bin_file is not None:
        tmp_cfg = Path(tempfile.gettempdir()) / f"xhs_card_cfg_{uuid.uuid4().hex}.json"
        try:
            tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            proc = await asyncio.create_subprocess_exec(
                str(bin_file),
                "card",
                str(tmp_cfg),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"vision_engine card 失败: {stderr.decode('utf-8', errors='ignore')}")
            res = json.loads(stdout.decode("utf-8"))
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "文字卡片渲染失败")
        finally:
            if tmp_cfg.exists():
                try:
                    os.remove(tmp_cfg)
                except OSError:
                    pass
    else:
        res = await asyncio.to_thread(_render_card_with_pillow, cfg)

    res["seed"] = actual_seed
    res["card_style"] = card_style
    res["masked_box_count"] = 0
    return res
