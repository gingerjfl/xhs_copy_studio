# -*- coding: utf-8 -*-
"""
小红书隐晦文案与防封图片工作台 (XHS Stealth Studio) 本地 Web 服务。
基于 Starlette + Uvicorn 构建，零额外 Python 依赖即可直接运行。
"""

import io
import json
import os
import time
import traceback
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from core.copy_rewriter import (
    diagnose_note,
    enforce_content_limit,
    enforce_title_limit,
    parse_raw_topics,
    rewrite_full_note,
    sanitize_text_deterministic,
)
from core.image_processor import (
    ensure_vision_binary,
    process_image_stealth,
    render_text_card_image,
    scan_image_ocr,
)
from core.platform_client import XhsPlatformClient
from core.release_auditor import audit_published_works, batch_optimize_and_reimport
from core.risk_lexicon import (
    DEFAULT_IMAGE_SENSITIVE_KEYWORDS,
    DEFAULT_PROTECTED_TOPIC_KEYWORDS,
    HIGH_RISK_TOPICS_BLACKLIST,
)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
META_DIR = DATA_DIR / "meta"
SETTINGS_FILE = CONFIG_DIR / "settings.json"

for d in (CONFIG_DIR, STATIC_DIR, UPLOAD_DIR, OUTPUT_DIR, META_DIR):
    d.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS: Dict[str, Any] = {
    "platform": {
        "web_url": os.getenv("XHS_PLATFORM_WEB_URL", "http://47.76.171.125/video-publishing/work-release"),
        "api_base": os.getenv("XHS_PLATFORM_API_BASE", "http://47.76.171.125:9001"),
        "username": os.getenv("XHS_PLATFORM_USERNAME", "777"),
        "password": os.getenv("XHS_PLATFORM_PASSWORD", ""),
    },
    "llm": {
        "api_base": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
    },
    "protected_topic_keywords": DEFAULT_PROTECTED_TOPIC_KEYWORDS,
    "blacklist_topics": HIGH_RISK_TOPICS_BLACKLIST,
    "image_sensitive_keywords": DEFAULT_IMAGE_SENSITIVE_KEYWORDS,
}


def load_settings() -> Dict[str, Any]:
    if not SETTINGS_FILE.exists():
        save_settings(DEFAULT_SETTINGS)
        return json.loads(json.dumps(DEFAULT_SETTINGS))
    try:
        loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        merged = json.loads(json.dumps(DEFAULT_SETTINGS))
        for k, v in loaded.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            elif k in ("blacklist_topics", "image_sensitive_keywords") and isinstance(v, list):
                # 自动合并升级新增的实测高危黑名单词，同时保留用户自定义词
                seen_set = set()
                combined = []
                for item in list(v) + list(DEFAULT_SETTINGS[k]):
                    s = str(item).strip()
                    if s and s not in seen_set:
                        seen_set.add(s)
                        combined.append(s)
                merged[k] = combined
            else:
                merged[k] = v
        return merged
    except Exception:
        return json.loads(json.dumps(DEFAULT_SETTINGS))


def save_settings(cfg: Dict[str, Any]) -> None:
    SETTINGS_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


platform_client = XhsPlatformClient()


def sync_platform_client() -> XhsPlatformClient:
    cfg = load_settings().get("platform", {})
    platform_client.update_credentials(
        api_base=cfg.get("api_base", "http://47.76.171.125:9001"),
        username=cfg.get("username", "777"),
        password=cfg.get("password", "123456"),
    )
    return platform_client


def save_image_meta(image_id: str, meta: Dict[str, Any]) -> None:
    (META_DIR / f"{image_id}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_image_meta(image_id: str) -> Dict[str, Any]:
    p = META_DIR / f"{image_id}.json"
    if not p.exists():
        raise FileNotFoundError(f"找不到图片记录: {image_id}")
    return json.loads(p.read_text(encoding="utf-8"))


async def ingest_single_image(
    raw_bytes: bytes,
    orig_filename: str,
    settings: Dict[str, Any],
    anti_dup_strength: str = "medium",
    filter_preset: str = "warm_clean",
    mask_style: str = "frosted_blur",
    sticker_text: str = "✨",
) -> Dict[str, Any]:
    image_id = uuid.uuid4().hex[:12]
    ext = Path(orig_filename).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".heic"):
        ext = ".jpg"

    orig_path = UPLOAD_DIR / f"{image_id}_orig{ext}"
    out_path = OUTPUT_DIR / f"{image_id}_stealth.jpg"
    orig_path.write_bytes(raw_bytes)

    ocr_keywords = settings.get("image_sensitive_keywords", DEFAULT_IMAGE_SENSITIVE_KEYWORDS)
    scan_res = await scan_image_ocr(str(orig_path), sensitive_keywords=ocr_keywords)

    proc_res = await process_image_stealth(
        input_path=str(orig_path),
        output_path=str(out_path),
        boxes=scan_res["boxes"],
        anti_dup_strength=anti_dup_strength,
        filter_preset=filter_preset,
        mask_style=mask_style,
        sticker_text=sticker_text,
    )

    ts = int(time.time() * 1000)
    record = {
        "image_id": image_id,
        "filename": orig_filename,
        "orig_path": str(orig_path),
        "out_path": str(out_path),
        "orig_url": f"/media/uploads/{orig_path.name}?v={ts}",
        "processed_url": f"/media/outputs/{out_path.name}?v={ts}",
        "scan": scan_res,
        "process": proc_res,
        "params": {
            "anti_dup_strength": anti_dup_strength,
            "filter_preset": filter_preset,
            "mask_style": mask_style,
            "sticker_text": sticker_text,
        },
    }
    save_image_meta(image_id, record)
    return record


# MARK: - HTTP Handlers


async def index_page(request: Request) -> Response:
    return FileResponse(STATIC_DIR / "index.html")


async def client_guide_page(request: Request) -> Response:
    return FileResponse(BASE_DIR / "docs" / "小红书矩阵发布_客户测试与高存活对接手册.html")


async def api_get_settings(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "settings": load_settings()})


async def api_save_settings(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        current = load_settings()
        for key in ("platform", "llm", "protected_topic_keywords", "blacklist_topics", "image_sensitive_keywords"):
            if key in body:
                if isinstance(body[key], dict) and isinstance(current.get(key), dict):
                    current[key].update(body[key])
                else:
                    current[key] = body[key]
        save_settings(current)
        sync_platform_client()
        return JSONResponse({"ok": True, "settings": current})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


async def api_rewrite(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        settings = load_settings()
        res = await rewrite_full_note(
            raw_title=body.get("title", ""),
            raw_content=body.get("content", ""),
            raw_topics=body.get("topics", ""),
            settings=settings,
            length_mode=body.get("length_mode", "ultra_short"),
            max_topics=int(body.get("max_topics", 3)),
            auto_fill_cover=bool(body.get("auto_fill_cover", True)),
            pinned_topics=body.get("pinned_topics") or [],
            excluded_topics=body.get("excluded_topics") or [],
        )
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_diagnose(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        settings = load_settings()
        topics = parse_raw_topics(body.get("topics", ""))
        diag = diagnose_note(
            title=body.get("title", ""),
            content=body.get("content", ""),
            topics=topics,
            protected_keywords=settings.get("protected_topic_keywords"),
            blacklist_topics=settings.get("blacklist_topics"),
        )
        return JSONResponse({"ok": True, "diagnosis": diag, "topics": topics})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


async def api_upload_images(request: Request) -> JSONResponse:
    try:
        form = await request.form()
        files = form.getlist("files")
        anti_dup_strength = str(form.get("anti_dup_strength") or "medium")
        filter_preset = str(form.get("filter_preset") or "warm_clean")
        mask_style = str(form.get("mask_style") or "frosted_blur")
        sticker_text = str(form.get("sticker_text") or "✨")

        if not files:
            return JSONResponse({"ok": False, "error": "未收到任何图片文件"}, status_code=400)

        settings = load_settings()
        results: List[Dict[str, Any]] = []
        for f in files[:8]:
            raw_bytes = await f.read()
            if not raw_bytes:
                continue
            fname = getattr(f, "filename", "upload.jpg") or "upload.jpg"
            rec = await ingest_single_image(
                raw_bytes=raw_bytes,
                orig_filename=fname,
                settings=settings,
                anti_dup_strength=anti_dup_strength,
                filter_preset=filter_preset,
                mask_style=mask_style,
                sticker_text=sticker_text,
            )
            results.append(rec)

        return JSONResponse({"ok": True, "images": results})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_import_image_urls(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        urls = body.get("urls") or []
        anti_dup_strength = str(body.get("anti_dup_strength") or "medium")
        filter_preset = str(body.get("filter_preset") or "warm_clean")
        mask_style = str(body.get("mask_style") or "frosted_blur")
        sticker_text = str(body.get("sticker_text") or "✨")

        settings = load_settings()
        results: List[Dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            for idx, u in enumerate(urls[:8]):
                resp = await client.get(str(u))
                resp.raise_for_status()
                fname = Path(str(u).split("?")[0]).name or f"imported_{idx + 1}.jpg"
                rec = await ingest_single_image(
                    raw_bytes=resp.content,
                    orig_filename=fname,
                    settings=settings,
                    anti_dup_strength=anti_dup_strength,
                    filter_preset=filter_preset,
                    mask_style=mask_style,
                    sticker_text=sticker_text,
                )
                results.append(rec)
        return JSONResponse({"ok": True, "images": results})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_reprocess_image(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        image_id = str(body.get("image_id") or "")
        record = load_image_meta(image_id)

        boxes = body.get("boxes")
        if boxes is None:
            boxes = record["scan"]["boxes"]
        else:
            record["scan"]["boxes"] = boxes

        anti_dup_strength = str(body.get("anti_dup_strength") or record["params"]["anti_dup_strength"])
        filter_preset = str(body.get("filter_preset") or record["params"]["filter_preset"])
        mask_style = str(body.get("mask_style") or record["params"]["mask_style"])
        sticker_text = str(body.get("sticker_text") or record["params"]["sticker_text"])
        seed = body.get("seed")

        proc_res = await process_image_stealth(
            input_path=record["orig_path"],
            output_path=record["out_path"],
            boxes=boxes,
            anti_dup_strength=anti_dup_strength,
            filter_preset=filter_preset,
            mask_style=mask_style,
            sticker_text=sticker_text,
            seed=int(seed) if seed is not None else None,
        )

        ts = int(time.time() * 1000)
        record["process"] = proc_res
        record["processed_url"] = f"/media/outputs/{Path(record['out_path']).name}?v={ts}"
        record["params"] = {
            "anti_dup_strength": anti_dup_strength,
            "filter_preset": filter_preset,
            "mask_style": mask_style,
            "sticker_text": sticker_text,
        }
        save_image_meta(image_id, record)
        return JSONResponse({"ok": True, "image": record})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_generate_text_card(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        raw_t = str(body.get("title") or "").strip()
        raw_c = str(body.get("content") or "").strip()
        card_style = str(body.get("card_style") or "memo_card")
        footer_tag = str(body.get("footer_tag") or "日常随笔 · 留个记录").strip()
        source_image_id = str(body.get("source_image_id") or "").strip()

        if not raw_t and not raw_c:
            return JSONResponse({"ok": False, "error": "请先生成或填写隐晦文案，再生成文字卡片图"}, status_code=400)

        # 确保印到图片上的文字 100% 经过去敏与去部位清洗，绝不在画面中留下任何 OCR 高危字眼
        clean_t = enforce_title_limit(sanitize_text_deterministic(raw_t, 0, strip_anatomy=True)[0])
        clean_c = enforce_content_limit(sanitize_text_deterministic(raw_c, 1, strip_anatomy=True)[0])

        bg_photo_path = None
        if card_style == "polaroid_collage":
            if not source_image_id:
                return JSONResponse(
                    {"ok": False, "error": "「拍立得手记重塑」需要先上传或导入至少 1 张实拍图作为内嵌底图"},
                    status_code=400,
                )
            src_meta = load_image_meta(source_image_id)
            bg_photo_path = src_meta["out_path"]

        image_id = uuid.uuid4().hex[:12]
        out_path = OUTPUT_DIR / f"{image_id}_card.jpg"
        orig_path = UPLOAD_DIR / f"{image_id}_card_src.jpg"

        proc_res = await render_text_card_image(
            output_path=str(out_path),
            title=clean_t or "今日份小记录",
            content=clean_c or clean_t,
            card_style=card_style,
            footer_tag=footer_tag,
            bg_photo_path=bg_photo_path,
        )
        # 复制一份作为原图底稿供界面框选预览兼容
        orig_path.write_bytes(out_path.read_bytes())

        ts = int(time.time() * 1000)
        record = {
            "image_id": image_id,
            "filename": f"{proc_res.get('card_style', card_style)}.jpg",
            "orig_path": str(orig_path),
            "out_path": str(out_path),
            "orig_url": f"/media/uploads/{orig_path.name}?v={ts}",
            "processed_url": f"/media/outputs/{out_path.name}?v={ts}",
            "scan": {
                "ok": True,
                "width": proc_res["width"],
                "height": proc_res["height"],
                "size_bytes": proc_res["size_bytes"],
                "md5": proc_res["after_md5"],
                "dhash": proc_res["after_dhash"],
                "sensitive_count": 0,
                "boxes": [],
            },
            "process": proc_res,
            "params": {
                "anti_dup_strength": "light",
                "filter_preset": "none",
                "mask_style": "frosted_blur",
                "sticker_text": "✨",
                "is_generated_card": True,
                "card_style": proc_res.get("card_style", card_style),
            },
        }
        save_image_meta(image_id, record)
        return JSONResponse({"ok": True, "image": record})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_export_zip(request: Request) -> Response:
    try:
        body = await request.json()
        title = str(body.get("title") or "").strip()
        content = str(body.get("content") or "").strip()
        topics = parse_raw_topics(body.get("topics") or [])
        image_ids: List[str] = body.get("image_ids") or []

        topic_line = " ".join(f"#{t}" for t in topics)
        note_txt = (
            f"【标题】({len(title)}/20)\n{title}\n\n"
            f"【正文】({len(content)}/500)\n{content}\n\n"
            f"【话题】({len(topics)}个)\n{topic_line}\n\n"
            f"【完整可复制文本】\n{title}\n{content}\n{topic_line}\n"
        )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("小红书隐晦文案与话题.txt", note_txt.encode("utf-8"))
            for idx, img_id in enumerate(image_ids, start=1):
                try:
                    rec = load_image_meta(img_id)
                    out_p = Path(rec["out_path"])
                    if out_p.exists():
                        zf.write(out_p, arcname=f"{idx:02d}_stealth_{img_id}.jpg")
                except Exception:
                    continue

        buf.seek(0)
        filename = f"xhs_stealth_{int(time.time())}.zip"
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_platform_groups(request: Request) -> JSONResponse:
    try:
        client = sync_platform_client()
        groups = await client.list_groups()
        return JSONResponse({
            "ok": True,
            "groups": groups,
            "username": client.username,
            "api_base": client.api_base,
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


async def api_platform_create_group(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        name = str(body.get("name") or "").strip()
        client = sync_platform_client()
        res = await client.create_group(name)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


async def api_platform_materials(request: Request) -> JSONResponse:
    try:
        group_val = int(request.query_params.get("material_group", "-1"))
        keyword = request.query_params.get("keyword", "")
        limit = int(request.query_params.get("limit", "50"))
        client = sync_platform_client()
        items = await client.list_image_text_materials(
            material_group=group_val,
            keyword=keyword,
            limit=limit,
        )
        return JSONResponse({"ok": True, "materials": items})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


async def api_platform_publish(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        title = str(body.get("title") or "").strip()
        content = str(body.get("content") or "").strip()
        topics = parse_raw_topics(body.get("topics") or [])
        image_ids: List[str] = body.get("image_ids") or []
        material_group = body.get("material_group")
        hs_state = str(body.get("hs_state") or "0")
        remark = str(body.get("remark") or "")
        mentions = str(body.get("mentions") or "")

        local_paths: List[str] = []
        for img_id in image_ids:
            rec = load_image_meta(img_id)
            out_p = Path(rec["out_path"])
            if not out_p.exists():
                raise FileNotFoundError(f"处理后的图片文件不存在: {img_id}")
            local_paths.append(str(out_p))

        client = sync_platform_client()
        res = await client.publish_image_text_material(
            title=title,
            content=content,
            topics=topics,
            local_image_paths=local_paths,
            material_group=int(material_group) if material_group not in (None, "", -1, "-1") else None,
            hs_state=hs_state,
            remark=remark,
            mentions=mentions,
        )
        return JSONResponse(res)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_platform_audit_releases(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        scan_count = int(body.get("scan_count", 60))
        check_ocr = bool(body.get("check_ocr", True))
        client = sync_platform_client()
        settings = load_settings()
        res = await audit_published_works(
            platform_client=client,
            settings=settings,
            scan_count=scan_count,
            check_ocr_on_flagged=check_ocr,
        )
        return JSONResponse(res)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


async def api_platform_batch_reimport(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        items = body.get("items") or []
        if not items:
            return JSONResponse({"ok": False, "error": "请至少勾选 1 条需要优化重导的素材"}, status_code=400)

        target_group = body.get("material_group")
        remark_prefix = str(body.get("remark_prefix") or "被删优化重导").strip()
        length_mode = str(body.get("length_mode") or "ultra_short")
        max_topics = int(body.get("max_topics") or 3)
        mask_style = str(body.get("mask_style") or "frosted_blur")
        image_mode = str(body.get("image_mode") or "text_card")

        client = sync_platform_client()
        settings = load_settings()
        res = await batch_optimize_and_reimport(
            items=items,
            target_material_group=int(target_group) if target_group not in (None, "", -1, "-1") else None,
            remark_prefix=remark_prefix,
            platform_client=client,
            settings=settings,
            length_mode=length_mode,
            max_topics=max_topics,
            mask_style=mask_style,
            anti_dup_strength="strong",
            filter_preset="warm_clean",
            image_mode=image_mode,
        )
        return JSONResponse(res)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


routes = [
    Route("/", index_page, methods=["GET"]),
    Route("/guide", client_guide_page, methods=["GET"]),
    Route("/api/settings", api_get_settings, methods=["GET"]),
    Route("/api/settings", api_save_settings, methods=["POST"]),
    Route("/api/rewrite", api_rewrite, methods=["POST"]),
    Route("/api/diagnose", api_diagnose, methods=["POST"]),
    Route("/api/images/upload", api_upload_images, methods=["POST"]),
    Route("/api/images/import-urls", api_import_image_urls, methods=["POST"]),
    Route("/api/images/reprocess", api_reprocess_image, methods=["POST"]),
    Route("/api/images/generate-card", api_generate_text_card, methods=["POST"]),
    Route("/api/export/zip", api_export_zip, methods=["POST"]),
    Route("/api/platform/groups", api_platform_groups, methods=["GET"]),
    Route("/api/platform/groups", api_platform_create_group, methods=["POST"]),
    Route("/api/platform/materials", api_platform_materials, methods=["GET"]),
    Route("/api/platform/publish", api_platform_publish, methods=["POST"]),
    Route("/api/platform/audit-releases", api_platform_audit_releases, methods=["POST"]),
    Route("/api/platform/batch-reimport", api_platform_batch_reimport, methods=["POST"]),
    Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    Mount("/media", app=StaticFiles(directory=str(DATA_DIR)), name="media"),
]

app = Starlette(debug=False, routes=routes)


if __name__ == "__main__":
    ensure_vision_binary()
    port = int(os.getenv("XHS_STUDIO_PORT", "8765"))
    host = os.getenv("XHS_STUDIO_HOST", "127.0.0.1")
    print(f"\n✨ 小红书隐晦文案与防封图片工作台已启动: http://{host}:{port}\n")
    uvicorn.run(app, host=host, port=port, log_level="info")
