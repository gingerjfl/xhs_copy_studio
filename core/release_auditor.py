# -*- coding: utf-8 -*-
"""
作品发布自动巡检与批量优化重导引擎：
1. 拉取 http://47.76.171.125『作品发布』(/video/api/release/list) 已发布记录并关联『素材列表』(/video/api/library/list)；
2. 并发访问每条记录的小红书笔记链接 (zpurl)，自动判定笔记是否已被小红书秒删/违规屏蔽 vs 正常存活；
3. 同步对文案、话题进行医美风控扫描，筛选出「已被删除」或「含高风险话题/文案/复用原图」的素材；
4. 支持单条载入工作台精修，或勾选多条全自动执行（文案隐晦改写 + 话题保核删危 + Vision OCR 敏感词遮挡 + 破除 MD5/pHash 指纹）并一键重新导入『素材列表』。
"""

import asyncio
import html as html_lib
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from .copy_rewriter import diagnose_note, rewrite_full_note
from .image_processor import process_image_stealth, render_text_card_image, scan_image_ocr
from .platform_client import XhsPlatformClient
from .risk_lexicon import (
    DEFAULT_IMAGE_SENSITIVE_KEYWORDS,
    DEFAULT_PROTECTED_TOPIC_KEYWORDS,
    HIGH_RISK_TOPICS_BLACKLIST,
)

MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

DELETED_HTML_KEYWORDS = [
    "当前笔记暂时无法浏览",
    "该笔记已被删除",
    "笔记已被删除",
    "笔记不见了",
    "该内容暂不可见",
    "因违规无法查看",
    "暂时无法查看",
    "/404",
]

EMPTY_SHELL_TITLES = {
    "",
    "- rednote",
    "rednote",
    "- 小红书",
    "小红书",
    "小红书 - 你的生活兴趣社区",
    "小红书 - 标记我的生活",
    "页面不见了",
}

# 缓存笔记链接探测结果 (15分钟 TTL)，避免短时间重复高频请求触发小红书滑块限流
_ZPURL_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 900.0


def extract_note_id(zpurl: str) -> str:
    m = re.search(r"/(?:discovery/item|explore)/([0-9a-fA-F]{24})", zpurl or "")
    return m.group(1) if m else ""


async def check_single_xhs_link(
    http_client: httpx.AsyncClient,
    zpurl: str,
    semaphore: asyncio.Semaphore,
) -> Dict[str, Any]:
    """
    请求小红书分享链接 zpurl，兼容国内 xiaohongshu.com 与海外 rednote.com 两种跳转形态，
    精准区分「正常存活 (alive)」「已被删除/屏蔽 (deleted)」与「频次受限/验证码 (rate_limited)」。
    """
    if not zpurl:
        return {
            "note_state": "no_link",
            "state_label": "未生成链接",
            "detail": "发布未成功或无跳转链接",
            "final_url": "",
        }

    now = time.time()
    cached = _ZPURL_CACHE.get(zpurl)
    if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
        return cached[1]

    note_id = extract_note_id(zpurl)
    async with semaphore:
        await asyncio.sleep(0.12)
        try:
            resp = await http_client.get(zpurl)
            final_url = str(resp.url)
            lower_final = final_url.lower()
            parsed_u = urlparse(final_url)
            path = parsed_u.path.rstrip("/")

            # 0. 区分小红书访问过快触发的滑块/频控拦截(含 300011)，避免误判为笔记被删
            if (
                resp.status_code in (429, 461, 403)
                or "captcha" in lower_final
                or "website-login/verify" in lower_final
                or "website-login/error" in lower_final
                or "error_code=300011" in lower_final
                or "sec_verify" in lower_final
            ):
                return {
                    "note_state": "rate_limited",
                    "state_label": "访问频控(可点击手动核验)",
                    "detail": f"短时间探测较密集触发小红书临时频控 (HTTP {resp.status_code})",
                    "final_url": final_url,
                }

            if resp.status_code == 404 or "/404" in path:
                res = {
                    "note_state": "deleted",
                    "state_label": "已被小红书删除",
                    "detail": f"跳转至 404 页面 (HTTP {resp.status_code})",
                    "final_url": final_url,
                }
                _ZPURL_CACHE[zpurl] = (time.time(), res)
                return res

            body = resp.text or ""
            m_title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
            raw_page_title = html_lib.unescape(m_title.group(1)).strip() if m_title else ""
            norm_title = re.sub(r"\s+", " ", raw_page_title).strip()
            lower_title = norm_title.lower()

            if "验证码" in norm_title or "安全验证" in norm_title or "captcha" in lower_title:
                return {
                    "note_state": "rate_limited",
                    "state_label": "访问频控(可点击手动核验)",
                    "detail": "触发小红书网页端访问频率安全验证",
                    "final_url": final_url,
                }

            # 1. 重定向回纯首页/发现页（丢失 note_id 且非登录验证跳转）
            if note_id and note_id.lower() not in lower_final:
                if "login" in lower_final:
                    return {
                        "note_state": "rate_limited",
                        "state_label": "需登录核验",
                        "detail": "跳转至小红书登录页，可点击链接在浏览器直接查看",
                        "final_url": final_url,
                    }
                res = {
                    "note_state": "deleted",
                    "state_label": "已被小红书删除",
                    "detail": f"笔记链接失效并被重定向至首页 ({parsed_u.netloc}{path or '/'})",
                    "final_url": final_url,
                }
                _ZPURL_CACHE[zpurl] = (time.time(), res)
                return res

            # 2. rednote.com / xiaohongshu.com 空标题壳（例如 "<title>- rednote</title>" 或 "global lifestyle hub"）
            if (
                norm_title in EMPTY_SHELL_TITLES
                or lower_title.startswith("- rednote")
                or lower_title.startswith("- 小红书")
                or "global lifestyle hub" in lower_title
            ):
                res = {
                    "note_state": "deleted",
                    "state_label": "已被小红书删除",
                    "detail": f"笔记详情为空壳/不可见 (页面标题: {norm_title or '空'})",
                    "final_url": final_url,
                }
                _ZPURL_CACHE[zpurl] = (time.time(), res)
                return res

            # 3. 明确包含不可浏览/已删除提示文案
            for bad_kw in DELETED_HTML_KEYWORDS:
                if bad_kw in body:
                    res = {
                        "note_state": "deleted",
                        "state_label": "已被小红书删除",
                        "detail": f"页面提示「{bad_kw}」",
                        "final_url": final_url,
                    }
                    _ZPURL_CACHE[zpurl] = (time.time(), res)
                    return res

            res = {
                "note_state": "alive",
                "state_label": "正常存活",
                "detail": f"页面正常展示 ({norm_title[:36]})",
                "final_url": final_url,
            }
            _ZPURL_CACHE[zpurl] = (time.time(), res)
            return res
        except Exception as exc:
            return {
                "note_state": "unknown",
                "state_label": "检测超时/网络受限",
                "detail": str(exc)[:120],
                "final_url": zpurl,
            }


async def audit_published_works(
    platform_client: XhsPlatformClient,
    settings: Dict[str, Any],
    scan_count: int = 60,
    check_ocr_on_flagged: bool = True,
) -> Dict[str, Any]:
    """
    巡检最近 scan_count 条『作品发布』记录 + 关联『素材列表』：
    - 并发检测所有带 zpurl 的已发布笔记是否被小红书秒删；
    - 关联『素材列表』补齐完整话题、原图 URL 与所属分组名称；
    - 按唯一素材聚合同源发布记录（统计发送次数、被删次数），并输出文案/话题/图片 OCR 风险报告。
    """
    page_size = max(15, min(200, int(scan_count)))
    rel_data, lib_items = await asyncio.gather(
        platform_client.list_work_releases(page=1, page_size=page_size, status="-1"),
        platform_client.list_image_text_materials(material_group=-1, keyword="", limit=600),
    )

    release_rows = rel_data["rows"]

    # 建立素材列表索引（按首图 URL 及 (title, content) 双索引）便于回溯分组和补齐话题/原图
    lib_by_img: Dict[str, Dict[str, Any]] = {}
    lib_by_text: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for m in lib_items:
        for u in m.get("urls") or []:
            if u not in lib_by_img:
                lib_by_img[u] = m
        key_tc = (m.get("title", "").strip(), m.get("content", "").strip())
        if key_tc[0] and key_tc not in lib_by_text:
            lib_by_text[key_tc] = m

    # 并发探测所有包含 zpurl 的小红书链接（温和并发度 + 15分钟缓存，避免触发小红书频控）
    sem = asyncio.Semaphore(4)
    unique_zpurls = list({r["zpurl"] for r in release_rows if r.get("zpurl")})
    zpurl_results: Dict[str, Dict[str, Any]] = {}

    if unique_zpurls:
        async with httpx.AsyncClient(
            timeout=14.0,
            follow_redirects=True,
            headers=MOBILE_HEADERS,
        ) as hc:
            tasks = [check_single_xhs_link(hc, u, sem) for u in unique_zpurls]
            checked_list = await asyncio.gather(*tasks)
            for u, res in zip(unique_zpurls, checked_list):
                zpurl_results[u] = res

    protected_kws = settings.get("protected_topic_keywords", DEFAULT_PROTECTED_TOPIC_KEYWORDS)
    blacklist_topics = settings.get("blacklist_topics", HIGH_RISK_TOPICS_BLACKLIST)

    # 按素材维度聚合（避免同一条素材发了 5 个号在界面重复出现 5 行，同时保留所有被删链接明细）
    grouped: Dict[str, Dict[str, Any]] = {}

    for r in release_rows:
        matched_lib: Optional[Dict[str, Any]] = None
        for u in r.get("urls") or []:
            if u in lib_by_img:
                matched_lib = lib_by_img[u]
                break
        if matched_lib is None:
            matched_lib = lib_by_text.get((r["title"], r["content"]))

        urls = r["urls"] or (matched_lib["urls"] if matched_lib else [])
        topics = r["topics"] or (matched_lib["topics"] if matched_lib else [])
        group_name = (
            (matched_lib.get("remark") or matched_lib.get("material_group_name") or "")
            if matched_lib
            else ""
        )
        material_group_id = matched_lib["material_group"] if matched_lib else None
        library_id = matched_lib["id"] if matched_lib else None

        dedup_key = f"lib_{library_id}" if library_id else f"txt_{r['title']}|{r['content']}|{urls[0] if urls else ''}"

        zp = r.get("zpurl") or ""
        if zp and zp in zpurl_results:
            link_check = zpurl_results[zp]
        elif r["status"] == "3":
            link_check = {
                "note_state": "publish_failed",
                "state_label": "发送失败/禁言",
                "detail": r["remark"] or "平台发送失败",
                "final_url": "",
            }
        else:
            link_check = {
                "note_state": "no_link",
                "state_label": r["remark"] or "待执行/无链接",
                "detail": r["remark"] or "",
                "final_url": "",
            }

        if dedup_key not in grouped:
            diag = diagnose_note(
                title=r["title"],
                content=r["content"],
                topics=topics,
                protected_keywords=protected_kws,
                blacklist_topics=blacklist_topics,
            )
            grouped[dedup_key] = {
                "audit_key": dedup_key,
                "library_id": library_id,
                "material_group": material_group_id,
                "material_group_name": group_name or "作品发布记录",
                "title": r["title"],
                "content": r["content"],
                "topics": topics,
                "urls": urls,
                "mentions": r["mentions"],
                "latest_time": r["create_time"],
                "risk_score": diag["risk_score"],
                "risk_level": diag["risk_level"],
                "risk_label": diag["risk_label"],
                "risk_issues": diag["issues"],
                "total_publishes": 0,
                "deleted_count": 0,
                "alive_count": 0,
                "failed_count": 0,
                "records": [],
                "ocr_sensitive_hits": [],
            }

        entry = grouped[dedup_key]
        # 补齐同源发布记录中可能附带的话题与原图
        for t in topics:
            if t not in entry["topics"]:
                entry["topics"].append(t)
        for u in urls:
            if u not in entry["urls"]:
                entry["urls"].append(u)
        entry["total_publishes"] += 1
        st = link_check["note_state"]
        if st == "deleted":
            entry["deleted_count"] += 1
        elif st == "alive":
            entry["alive_count"] += 1
        elif st == "publish_failed":
            entry["failed_count"] += 1

        entry["records"].append({
            "release_id": r["id"],
            "redid": r["redid"],
            "create_time": r["create_time"],
            "zpurl": zp,
            "note_state": st,
            "state_label": link_check["state_label"],
            "detail": link_check["detail"],
        })

    items = list(grouped.values())

    # 对所有「已被删除」或「中高风险」素材的首图做 Vision OCR 敏感词扫描，定位图片违规原因
    if check_ocr_on_flagged:
        ocr_kws = settings.get("image_sensitive_keywords", DEFAULT_IMAGE_SENSITIVE_KEYWORDS)
        flagged_with_img = [
            it for it in items
            if (it["deleted_count"] > 0 or it["risk_score"] >= 20) and it["urls"]
        ][:30]

        if flagged_with_img:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as img_hc:
                for it in flagged_with_img:
                    first_url = it["urls"][0]
                    tmp_p = Path(tempfile.gettempdir()) / f"xhs_audit_{uuid.uuid4().hex[:10]}.jpg"
                    try:
                        resp = await img_hc.get(first_url)
                        if resp.status_code == 200 and resp.content:
                            tmp_p.write_bytes(resp.content)
                            scan_res = await scan_image_ocr(str(tmp_p), sensitive_keywords=ocr_kws)
                            sens_texts = [
                                b["text"] for b in scan_res.get("boxes", []) if b.get("is_sensitive")
                            ]
                            if sens_texts:
                                it["ocr_sensitive_hits"] = sens_texts
                                it["risk_score"] = min(100, it["risk_score"] + 25)
                                if it["risk_score"] >= 45:
                                    it["risk_level"] = "high"
                                    it["risk_label"] = "高危（画面含敏感词/文案高危）"
                    except Exception:
                        pass
                    finally:
                        if tmp_p.exists():
                            try:
                                tmp_p.unlink()
                            except OSError:
                                pass

    # 综合标记为什么需要优化（被小红书秒删 / 高风险话题文案 / 图片OCR敏感 / 多账号同图复用）
    for it in items:
        reasons: List[str] = []
        if it["deleted_count"] > 0:
            reasons.append(f"已被小红书删除 ({it['deleted_count']}/{it['total_publishes']}篇)")
        if it["risk_score"] >= 20:
            reasons.append(f"文案/话题风控 {it['risk_score']}分")
        if it["ocr_sensitive_hits"]:
            reasons.append(f"图片含敏感字({', '.join(it['ocr_sensitive_hits'][:2])})")
        if it["total_publishes"] >= 2 and it["deleted_count"] > 0:
            reasons.append(f"原图多账号重复发送({it['total_publishes']}次)疑似命中图像指纹查重")

        it["needs_optimize"] = bool(it["deleted_count"] > 0 or it["risk_score"] >= 20 or it["ocr_sensitive_hits"])
        it["flag_summary"] = " · ".join(reasons) if reasons else "暂未见明显异常"

    # 排序优先级：被删数量降序 -> 风控分降序 -> 发送次数降序
    items.sort(
        key=lambda x: (
            1 if x["deleted_count"] > 0 else 0,
            x["deleted_count"],
            x["risk_score"],
            x["total_publishes"],
        ),
        reverse=True,
    )

    summary = {
        "scanned_releases": len(release_rows),
        "checked_links": len(unique_zpurls),
        "deleted_links": sum(1 for v in zpurl_results.values() if v["note_state"] == "deleted"),
        "alive_links": sum(1 for v in zpurl_results.values() if v["note_state"] == "alive"),
        "unique_materials": len(items),
        "flagged_materials": sum(1 for it in items if it["needs_optimize"]),
    }

    return {"ok": True, "summary": summary, "items": items}


async def batch_optimize_and_reimport(
    items: List[Dict[str, Any]],
    target_material_group: Optional[int],
    remark_prefix: str,
    platform_client: XhsPlatformClient,
    settings: Dict[str, Any],
    length_mode: str = "ultra_short",
    max_topics: int = 3,
    mask_style: str = "frosted_blur",
    anti_dup_strength: str = "strong",
    filter_preset: str = "warm_clean",
    image_mode: str = "text_card",  # "text_card" | "polaroid_collage" | "stealth_photo"
) -> Dict[str, Any]:
    """
    对勾选的多条被删/高危素材执行全自动批量隐晦改写 + 话题精简 + 原图 OCR 打码与强力去指纹 -> 重新导入『素材列表』。
    """
    ocr_kws = settings.get("image_sensitive_keywords", DEFAULT_IMAGE_SENSITIVE_KEYWORDS)
    results: List[Dict[str, Any]] = []
    used_titles: set = set()

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as img_hc:
        for idx, item in enumerate(items):
            orig_title = str(item.get("title") or "").strip()
            orig_content = str(item.get("content") or "").strip()
            orig_topics = item.get("topics") or []
            orig_urls = item.get("urls") or []

            if not orig_urls and image_mode != "text_card":
                results.append({
                    "ok": False,
                    "orig_title": orig_title,
                    "error": "该记录未找到关联原图 URL（可切换为『转为小红书中文文字卡』模式直接生成新图重导）",
                })
                continue

            tmp_files: List[Path] = []
            try:
                # 1. 隐晦化改写文案与话题精简（自动避开同批次已用过的标题，避免同组重名）
                chosen_v = None
                rw = None
                for attempt_try in range(4):
                    rw = await rewrite_full_note(
                        raw_title=orig_title,
                        raw_content=orig_content,
                        raw_topics=orig_topics,
                        settings=settings,
                        length_mode="short" if idx % 2 == 1 else length_mode,
                        max_topics=max_topics,
                        auto_fill_cover=True,
                    )
                    variants = rw["variants"]
                    ordered = [variants[(idx + k) % len(variants)] for k in range(len(variants))]
                    non_dup = [v for v in ordered if v["title"] not in used_titles and v["title"] != orig_title]
                    if non_dup:
                        chosen_v = sorted(non_dup, key=lambda v: v["after_risk_score"])[0]
                        break
                    chosen_v = sorted(ordered, key=lambda v: v["after_risk_score"])[0]

                assert rw is not None and chosen_v is not None
                new_title = chosen_v["title"]
                used_titles.add(new_title)
                new_content = chosen_v["content"]
                new_topics = rw["topic_optimization"]["final_topics"]

                # 2. 按配图策略生成防封图片（纯中文文字卡 / 拍立得画框重塑 / 原图 OCR 柔焦打码+破指纹）
                processed_local_paths: List[str] = []
                total_masked_boxes = 0
                card_styles_cycle = ["memo_card", "cream_poster", "aura_gradient"]

                if image_mode == "text_card":
                    card_p = Path(tempfile.gettempdir()) / f"xhs_batch_card_{uuid.uuid4().hex[:10]}.jpg"
                    tmp_files.append(card_p)
                    await render_text_card_image(
                        output_path=str(card_p),
                        title=new_title,
                        content=new_content,
                        card_style=card_styles_cycle[idx % len(card_styles_cycle)],
                    )
                    processed_local_paths.append(str(card_p))
                else:
                    for img_i, u in enumerate(orig_urls[:8]):
                        resp = await img_hc.get(str(u))
                        resp.raise_for_status()
                        in_p = Path(tempfile.gettempdir()) / f"xhs_batch_in_{uuid.uuid4().hex[:10]}_{img_i}.jpg"
                        out_p = Path(tempfile.gettempdir()) / f"xhs_batch_out_{uuid.uuid4().hex[:10]}_{img_i}.jpg"
                        tmp_files.extend([in_p, out_p])
                        in_p.write_bytes(resp.content)

                        scan_res = await scan_image_ocr(str(in_p), sensitive_keywords=ocr_kws)
                        proc_res = await process_image_stealth(
                            input_path=str(in_p),
                            output_path=str(out_p),
                            boxes=scan_res["boxes"],
                            anti_dup_strength=anti_dup_strength,
                            filter_preset=filter_preset,
                            mask_style=mask_style,
                        )
                        total_masked_boxes += proc_res.get("masked_box_count", 0)

                        if image_mode == "polaroid_collage":
                            pol_p = Path(tempfile.gettempdir()) / f"xhs_batch_pol_{uuid.uuid4().hex[:10]}_{img_i}.jpg"
                            tmp_files.append(pol_p)
                            await render_text_card_image(
                                output_path=str(pol_p),
                                title=new_title,
                                content=new_content,
                                card_style="polaroid_collage",
                                bg_photo_path=str(out_p),
                            )
                            processed_local_paths.append(str(pol_p))
                        else:
                            processed_local_paths.append(str(out_p))

                # 3. 直传阿里云香港 OSS 并写入 47.76.171.125『素材列表』
                # 注意：平台通过『备注 (remark)』精确匹配筛选批次（如 12.7铜雀台 / 12.8被删优化重导），因此保持同一批次备注名统一
                target_grp = (
                    target_material_group
                    if target_material_group not in (None, "", -1, "-1", 0, "0")
                    else item.get("material_group")
                )
                note_remark = (remark_prefix or "被删优化重导").strip()

                pub_res = await platform_client.publish_image_text_material(
                    title=new_title,
                    content=new_content,
                    topics=new_topics,
                    local_image_paths=processed_local_paths,
                    material_group=int(target_grp) if target_grp not in (None, "", -1, "-1", 0, "0") else None,
                    hs_state="0",
                    remark=note_remark[:45],
                    mentions=str(item.get("mentions") or ""),
                )

                results.append({
                    "ok": True,
                    "orig_title": orig_title,
                    "new_title": new_title,
                    "new_content": new_content,
                    "orig_topics": orig_topics,
                    "new_topics": new_topics,
                    "image_count": len(processed_local_paths),
                    "masked_boxes": total_masked_boxes,
                    "oss_urls": pub_res["oss_urls"],
                })
            except Exception as exc:
                results.append({
                    "ok": False,
                    "orig_title": orig_title,
                    "error": str(exc),
                })
            finally:
                for p in tmp_files:
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass

    succeeded = sum(1 for r in results if r.get("ok"))
    return {
        "ok": True,
        "total": len(items),
        "succeeded": succeeded,
        "failed": len(items) - succeeded,
        "results": results,
    }
