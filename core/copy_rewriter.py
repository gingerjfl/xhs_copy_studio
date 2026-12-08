# -*- coding: utf-8 -*-
"""
小红书医美文案与话题隐晦化改写引擎（V2 · 实测存活率数据驱动版）：
基于 682 条发布记录 A/B 存活归因：
1. 严格斩断「医美机构/品项词 × 五官部位/轮廓/变美焦虑/商圈词」共现闭环；
2. 默认采用最高存活的「2~3 话题黄金配比」（1~2 个核心品牌/医生/品项词 + 0~1 个纯泛生活标签）；
3. 标题与正文同步执行「去部位·去轮廓塑形词」转译，聚焦照镜子/原相机情绪与被倾听审美的安心感，零部位词触发。
"""

import json
import random
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .risk_lexicon import (
    ANATOMY_CONTOUR_MAP,
    CRITICAL_MEDICAL_MAP,
    DEFAULT_PROTECTED_TOPIC_KEYWORDS,
    DIVERSION_TERM_MAP,
    EXTREME_CLAIM_MAP,
    HIGH_RISK_TOPIC_SUBSTRINGS,
    HIGH_RISK_TOPICS_BLACKLIST,
    RISKY_QA_TOPIC_SUFFIXES,
    SAFE_LIFESTYLE_TOPICS,
)

TITLE_MAX_LEN = 20
CONTENT_MAX_LEN = 500


def parse_raw_topics(raw_topics: Any) -> List[str]:
    """支持 '#话题1 #话题2'、JSON 数组字符串、逗号/空格分隔字符串或列表解析为无 '#' 纯净列表。"""
    if not raw_topics:
        return []
    items: List[str] = []
    if isinstance(raw_topics, list):
        items = [str(x) for x in raw_topics]
    elif isinstance(raw_topics, str):
        s = raw_topics.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    items = [str(x) for x in parsed]
            except Exception:
                pass
        if not items:
            hash_matches = re.findall(r"#([^\s#,，;；#]+)", s)
            if hash_matches:
                items = hash_matches
            else:
                items = re.split(r"[\s,，;；、]+", s)

    cleaned: List[str] = []
    seen = set()
    for item in items:
        tag = item.strip().lstrip("#").rstrip("#").strip()
        tag = re.sub(r"\[话题\]$", "", tag).strip()
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    return cleaned


def split_combined_input(title: str, content: str, topics_raw: Any) -> Tuple[str, str, List[str]]:
    """如果用户把整篇笔记（标题+正文+#话题）一次性粘贴进了正文框，自动拆分出标题、正文与话题。"""
    t = (title or "").strip()
    c = (content or "").strip()
    topics = parse_raw_topics(topics_raw)

    if c:
        inline_tags = re.findall(r"#([^\s#,，;；#]+?)(?:\[话题\])?#?(?=\s|$|#)", c)
        if inline_tags:
            for tag in inline_tags:
                clean_tag = tag.strip()
                if clean_tag and clean_tag not in topics:
                    topics.append(clean_tag)
            c = re.sub(r"(?:\s*#[^\s#,，;；#]+(?:\[话题\])?#?)+\s*$", "", c).strip()

    if not t and c:
        lines = [ln.strip() for ln in c.splitlines() if ln.strip()]
        if len(lines) >= 2 and len(lines[0]) <= 28:
            t = lines[0]
            c = "\n".join(lines[1:]).strip()
        else:
            first_clause = re.split(r"[，。！？!?,~\n]", lines[0])[0].strip()
            t = first_clause[:TITLE_MAX_LEN]

    return t, c, topics


def detect_theme(title: str, content: str, topics: List[str]) -> str:
    """根据原素材语义识别细分语境，用于匹配最自然的去部位隐晦表达视角。"""
    blob = f"{title} {content} {' '.join(topics)}"
    if any(k in blob for k in ["媄珀润", "分寸", "喧哗", "内力", "山不显", "水不显", "润物", "不僵"]):
        return "poetic"
    if any(k in blob for k in ["鼻基底", "鼻子", "侧颜", "鼻翼", "山根", "鼻梁", "鼻尖"]):
        return "nose"
    if any(k in blob for k in ["面中", "凹陷", "扁平", "折叠度", "高光", "提亮", "法令"]):
        return "midface"
    if any(k in blob for k in ["轮廓", "骨相", "嘴凸", "脸型", "线条", "下颌", "松弛"]):
        return "contour"
    return "general"


def normalize_protected_topic(
    topic: str,
    protected_keywords: List[str],
    pinned_topics: Optional[List[str]] = None,
) -> Optional[str]:
    """
    判断话题是否属于核心必保话题，若是则返回标准化后的干净核心话题名；否则返回 None。
    - 精确匹配白名单词（如 重庆铜雀台、MF骨相高光支架、媄珀润）；
    - 允许『重庆铜雀台 + 医生名』（如 重庆铜雀台朱芯、重庆铜雀台梁海彬）；
    - 将『分享MF骨相高光支架』等冗余前缀变体自动归一为标准主词『MF骨相高光支架』；
    - 拒绝『*怎么弄 / *到底怎么样 / *整形 / *医院』等高危问答或医疗后缀变体。
    """
    if pinned_topics and topic in pinned_topics:
        return topic
    t_clean = topic.strip().lstrip("#")
    if not t_clean:
        return None
    if any(suf in t_clean for suf in RISKY_QA_TOPIC_SUFFIXES):
        return None
    if any(med in t_clean for med in ["整形", "医院", "门诊", "玻尿酸", "微调", "填充"]):
        return None

    clean_kws = [kw.strip().lstrip("#") for kw in protected_keywords if kw.strip().lstrip("#")]
    # 1. 精确匹配
    for k in clean_kws:
        if t_clean.lower() == k.lower():
            return t_clean

    # 2. 机构名 + 医生名组合（如 #重庆铜雀台朱芯 / #重庆铜雀台梁海彬）
    if (t_clean.startswith("重庆铜雀台") or t_clean.startswith("铜雀台")) and len(t_clean) <= 10:
        for k in clean_kws:
            if k not in ("重庆铜雀台", "铜雀台") and k.lower() in t_clean.lower():
                return t_clean

    # 3. 冗余前后缀包裹的核心品项词（如 #分享MF骨相高光支架 -> 归一为 MF骨相高光支架）
    for k in sorted(clean_kws, key=len, reverse=True):
        if len(k) >= 3 and k.lower() in t_clean.lower() and len(t_clean) <= len(k) + 4:
            return k

    return None


def is_protected_topic(
    topic: str,
    protected_keywords: List[str],
    pinned_topics: Optional[List[str]] = None,
) -> bool:
    return normalize_protected_topic(topic, protected_keywords, pinned_topics) is not None


def is_high_risk_topic(topic: str, blacklist: List[str]) -> Tuple[bool, str]:
    t_clean = topic.strip().lstrip("#")
    # 1. 子串模式精准归因（返回实测存活率依据）
    for sub, reason in HIGH_RISK_TOPIC_SUBSTRINGS:
        if sub in t_clean:
            return True, reason

    # 2. 完整黑名单匹配
    for bad in blacklist:
        b = bad.strip().lstrip("#")
        if not b:
            continue
        if t_clean.lower() == b.lower():
            return True, f"命中低存活/高风控话题黑名单「#{b}」"

    return False, ""


def diagnose_note(
    title: str,
    content: str,
    topics: List[str],
    protected_keywords: Optional[List[str]] = None,
    blacklist_topics: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """对标题、正文、话题进行全方位小红书医美共现风控扫描与评分。"""
    p_keywords = protected_keywords if protected_keywords is not None else DEFAULT_PROTECTED_TOPIC_KEYWORDS
    b_topics = list(
        set(HIGH_RISK_TOPICS_BLACKLIST) | set(blacklist_topics or [])
    )

    issues: List[Dict[str, str]] = []
    score = 0

    if len(title) > TITLE_MAX_LEN:
        score += 15
        issues.append({
            "severity": "medium",
            "location": "标题",
            "word": f"长度 {len(title)}/{TITLE_MAX_LEN}",
            "reason": f"超出发布平台 20 字上限（当前 {len(title)} 字）",
            "suggestion": "精简至 10~18 字自然短句",
        })
    if len(content) > CONTENT_MAX_LEN:
        score += 15
        issues.append({
            "severity": "medium",
            "location": "正文",
            "word": f"长度 {len(content)}/{CONTENT_MAX_LEN}",
            "reason": f"超出发布平台 500 字上限（当前 {len(content)} 字）",
            "suggestion": "压缩到 500 字以内",
        })

    has_brand_anchor = any(is_protected_topic(t, p_keywords) for t in topics)

    for location_name, text in [("标题", title), ("正文", content)]:
        if not text:
            continue
        matched_spans: List[Tuple[int, int]] = []

        def _overlaps(s: int, e: int) -> bool:
            return any(not (e <= ms or s >= me) for ms, me in matched_spans)

        for word in sorted(CRITICAL_MEDICAL_MAP.keys(), key=len, reverse=True):
            for m in re.finditer(re.escape(word), text):
                if not _overlaps(m.start(), m.end()):
                    matched_spans.append((m.start(), m.end()))
                    score += 24
                    issues.append({
                        "severity": "high",
                        "location": location_name,
                        "word": word,
                        "reason": "直白医疗/针剂/机构术语，极易触发医美软广秒删",
                        "suggestion": f"隐晦替换为：「{' / '.join(CRITICAL_MEDICAL_MAP[word][:2])}」",
                    })

        for word in sorted(ANATOMY_CONTOUR_MAP.keys(), key=len, reverse=True):
            for m in re.finditer(re.escape(word), text):
                if not _overlaps(m.start(), m.end()):
                    matched_spans.append((m.start(), m.end()))
                    # 当挂有机构/品项话题时，正文出现“鼻子/轮廓/面中/骨相”共现风险加倍
                    penalty = 18 if has_brand_anchor else 10
                    score += penalty
                    issues.append({
                        "severity": "high" if has_brand_anchor else "medium",
                        "location": location_name,
                        "word": word,
                        "reason": "五官部位/轮廓塑形词与机构话题共现，易被判定为医美项目导流",
                        "suggestion": f"去部位化转译为：「{' / '.join(ANATOMY_CONTOUR_MAP[word][:2])}」",
                    })

        for word in sorted(EXTREME_CLAIM_MAP.keys(), key=len, reverse=True):
            for m in re.finditer(re.escape(word), text):
                if not _overlaps(m.start(), m.end()):
                    matched_spans.append((m.start(), m.end()))
                    score += 16
                    issues.append({
                        "severity": "medium",
                        "location": location_name,
                        "word": word,
                        "reason": "功效前后强对比断言，易触发医美效果宣传审核",
                        "suggestion": f"软化为：「{' / '.join(EXTREME_CLAIM_MAP[word][:2])}」",
                    })

        for word in sorted(DIVERSION_TERM_MAP.keys(), key=len, reverse=True):
            for m in re.finditer(re.escape(word), text, flags=re.IGNORECASE):
                if not _overlaps(m.start(), m.end()):
                    matched_spans.append((m.start(), m.end()))
                    score += 25
                    issues.append({
                        "severity": "high",
                        "location": location_name,
                        "word": m.group(0),
                        "reason": "私信/价格/营销导流敏感词，极易秒删或禁言",
                        "suggestion": f"改为自然记录，如「{DIVERSION_TERM_MAP[word][0]}」",
                    })

        for m in re.finditer(r"\d+(?:\.\d+)?\s*(?:ml|ML|毫升|支|针|cc|CC)", text):
            score += 22
            issues.append({
                "severity": "high",
                "location": location_name,
                "word": m.group(0),
                "reason": "明确注射剂量/支数属于典型医美诊疗描述",
                "suggestion": "改为「恰到好处的分寸」「不贪多」",
            })

    # 3. 话题风控扫描与数量/共现浓度计算
    for tag in topics:
        is_prot = is_protected_topic(tag, p_keywords)
        if is_prot:
            continue
        is_bad, bad_reason = is_high_risk_topic(tag, b_topics)
        if is_bad:
            score += 22
            issues.append({
                "severity": "high",
                "location": "话题",
                "word": f"#{tag}",
                "reason": bad_reason,
                "suggestion": "自动剔除（实测删除部位/轮廓/变美话题后存活率大幅提升）",
            })

    if len(topics) >= 4:
        score += 12 if len(topics) == 4 else 18
        issues.append({
            "severity": "medium",
            "location": "话题数量",
            "word": f"共 {len(topics)} 个话题",
            "reason": "实测数据显示挂载 4 个以上话题存活率骤降至 16%~30%，2~3 个话题存活率最高",
            "suggestion": "精简至 2~3 个（仅留核心品牌品项词 + 至多 1 个纯日常词）",
        })

    score = min(100, int(score))
    if score >= 40:
        level = "high"
        label = "高危（极易秒删/仅自己可见）"
    elif score >= 18:
        level = "medium"
        label = "中度风险（存在共现/限流隐患）"
    else:
        level = "low"
        label = "安全（去部位·低风控高存活结构）"

    return {
        "risk_score": score,
        "risk_level": level,
        "risk_label": label,
        "issues": issues,
        "title_length": len(title),
        "content_length": len(content),
        "topic_count": len(topics),
    }


def optimize_topics(
    topics: List[str],
    theme: str = "general",
    protected_keywords: Optional[List[str]] = None,
    blacklist_topics: Optional[List[str]] = None,
    pinned_topics: Optional[List[str]] = None,
    excluded_topics: Optional[List[str]] = None,
    max_topics: int = 3,
    auto_fill_cover: bool = True,
) -> Dict[str, Any]:
    """
    实测高存活话题精简策略（默认目标 2~3 个话题）：
    1. 100% 锁定重要必保核心词（如 #重庆铜雀台、#重庆铜雀台朱芯、#MF骨相高光支架、#媄珀润）；
       若同时出现同义重叠核心词（如既有 #MF骨相高光支架 又有 #MF骨相支架），自动合并保留更完整的主词；
    2. 彻底剔除所有包含「鼻 / 轮廓 / 面部 / 面中 / 凹陷 / 骨相衍生 / 变美 / 想变好看 / 长得好看 / 渝中区 / 推荐 / 玻尿酸」等共现高危话题；
    3. 仅保留至多 1 个纯泛生活话题（如 #万能的小红书 / #碎碎念 / #个人体验分享 / #自拍），绝不注入任何带部位或骨相字眼的伪标签。
    """
    p_keywords = protected_keywords if protected_keywords is not None else DEFAULT_PROTECTED_TOPIC_KEYWORDS
    b_topics = list(set(HIGH_RISK_TOPICS_BLACKLIST) | set(blacklist_topics or []))
    pinned = set(pinned_topics or [])
    excluded = set(excluded_topics or [])

    raw_important: List[str] = []
    kept_normal: List[str] = []
    removed: List[Dict[str, str]] = []

    for tag in topics:
        if tag in excluded:
            removed.append({"topic": tag, "reason": "手动取消保留"})
            continue
        norm_prot = normalize_protected_topic(tag, p_keywords, list(pinned))
        if norm_prot is not None:
            if norm_prot not in raw_important:
                raw_important.append(norm_prot)
            elif norm_prot != tag:
                removed.append({"topic": tag, "reason": f"已归一化合并至核心主词 #{norm_prot}"})
            continue
        is_bad, bad_reason = is_high_risk_topic(tag, b_topics)
        if is_bad:
            removed.append({"topic": tag, "reason": bad_reason})
            continue
        kept_normal.append(tag)

    # 若同时带了 #MF骨相高光支架 与 #MF骨相支架，去重保留 #MF骨相高光支架
    kept_important: List[str] = []
    for t in raw_important:
        if t == "MF骨相支架" and "MF骨相高光支架" in raw_important:
            removed.append({"topic": t, "reason": "已保留完整主词 #MF骨相高光支架，合并冗余近似标签"})
            continue
        kept_important.append(t)

    # 控制总话题上限（黄金甜区 2~3 个）
    effective_max = max(len(kept_important), max_topics)
    allowed_normal_slots = max(0, effective_max - len(kept_important))

    # 纯日常/平台原生白名单优先
    high_survival_diary = [
        "万能的小红书",
        "碎碎念",
        "个人体验分享",
        "自拍",
        "日常分享",
        "每日分享",
        "我的日常",
        "真实体验",
        "松弛感",
        "记录",
    ]

    def _normal_priority(t: str) -> int:
        if t in high_survival_diary:
            return 0
        if any(m in t for m in ["日常", "碎碎念", "自拍", "小红书", "分享", "体验", "记录", "松弛"]):
            return 1
        return 2

    sorted_normal = sorted(kept_normal, key=_normal_priority)
    surviving_normal_set = set(sorted_normal[:allowed_normal_slots])
    final_normal: List[str] = []
    for t in kept_normal:
        if t in surviving_normal_set:
            final_normal.append(t)
        else:
            removed.append({"topic": t, "reason": "控制总话题数在 2~3 个高存活甜区，删减次要标签"})

    added_cover: List[str] = []
    final_topics = list(kept_important) + final_normal

    # 仅当保留了核心品牌词、没有任何日常保护词且总话题数 < effective_max（最多补 1 个）时，补 1 个实测高存活纯日常词
    if auto_fill_cover and len(final_topics) < effective_max and len(kept_important) > 0 and len(final_normal) == 0:
        candidates = SAFE_LIFESTYLE_TOPICS.get(theme, SAFE_LIFESTYLE_TOPICS["general"])
        available = [c for c in candidates if c not in final_topics and c not in excluded]
        if available:
            chosen = random.choice(available[:3])
            added_cover.append(chosen)
            final_topics.append(chosen)

    return {
        "final_topics": final_topics,
        "formatted_hash_string": " ".join(f"#{t}" for t in final_topics),
        "platform_topic_json": json.dumps(final_topics, ensure_ascii=False),
        "kept_important": kept_important,
        "kept_normal": final_normal,
        "removed": removed,
        "added_cover": added_cover,
    }


def sanitize_text_deterministic(
    text: str,
    seed_offset: int = 0,
    strip_anatomy: bool = True,
) -> Tuple[str, List[Dict[str, str]]]:
    """确定性敏感词与部位/轮廓塑形词清洗：确保任何引擎输出的标题和正文均不残留医疗词与五官部位词。"""
    if not text:
        return "", []
    result = text
    replacements: List[Dict[str, str]] = []

    def _dose_repl(m: re.Match) -> str:
        orig = m.group(0)
        rep = "恰好的分寸"
        replacements.append({"from": orig, "to": rep})
        return rep

    result = re.sub(r"\d+(?:\.\d+)?\s*(?:ml|ML|毫升|支|针|cc|CC)", _dose_repl, result)

    all_maps = [
        (DIVERSION_TERM_MAP, True),
        (EXTREME_CLAIM_MAP, False),
        (CRITICAL_MEDICAL_MAP, False),
    ]
    if strip_anatomy:
        all_maps.append((ANATOMY_CONTOUR_MAP, False))

    for idx_map, (mapping, ignore_case) in enumerate(all_maps):
        for bad_word in sorted(mapping.keys(), key=len, reverse=True):
            flags = re.IGNORECASE if ignore_case else 0
            if re.search(re.escape(bad_word), result, flags=flags):
                alts = mapping[bad_word]
                chosen = alts[(len(bad_word) + seed_offset + idx_map) % len(alts)]
                result = re.sub(re.escape(bad_word), chosen, result, flags=flags)
                replacements.append({"from": bad_word, "to": chosen})

    return result, replacements


def enforce_title_limit(title: str) -> str:
    """严格裁剪标题到 20 字以内。"""
    t = re.sub(r"\s+", " ", (title or "").strip())
    t = t.strip("。！!，,、~～")
    if len(t) <= TITLE_MAX_LEN:
        return t
    clauses = re.split(r"([，,。！？!?\s~～]+)", t)
    acc = ""
    for part in clauses:
        if len(acc + part) <= TITLE_MAX_LEN:
            acc += part
        else:
            break
    acc = acc.strip("，,。！？!? ~～\t\r\n")
    if len(acc) >= 6:
        return acc
    return t[:TITLE_MAX_LEN].rstrip("，,。！？!? \t\r\n")


def enforce_content_limit(content: str) -> str:
    """严格裁剪正文到 500 字以内。"""
    c = (content or "").strip()
    if len(c) <= CONTENT_MAX_LEN:
        return c
    cut = c[:CONTENT_MAX_LEN]
    last_punc = max(cut.rfind("。"), cut.rfind("～"), cut.rfind("~"), cut.rfind("！"), cut.rfind("\n"))
    if last_punc >= int(CONTENT_MAX_LEN * 0.7):
        return cut[: last_punc + 1].strip()
    return cut.strip()


def _build_local_variants(
    orig_title: str,
    orig_content: str,
    theme: str,
    length_mode: str = "ultra_short",
) -> List[Dict[str, str]]:
    """
    本地深度语义隐晦重构引擎（V2 · 去部位·纯情绪与镜头松弛感版）：
    严格对标平台实测存活率最高的爆款句式（如《润物细无声，是最耐听的夸法》《被认真倾听审美细节的一天》
    《聊透之后心里彻底踏实了》《想法被一下子听懂真的很难得》《以前拍照总找角度 现在随便拍》），
    通篇零“鼻子”、零“轮廓”、零“面中/凹陷”、零“骨相”，仅通过照镜子、原相机光线、沟通安心感与分寸感传递种草信息。
    """
    clean_t, _ = sanitize_text_deterministic(orig_title, seed_offset=0, strip_anatomy=True)
    clean_c, _ = sanitize_text_deterministic(orig_content, seed_offset=1, strip_anatomy=True)
    user_clue = clean_c.strip("。~～ ")

    # 全池 100% 零部位词、零轮廓词、零医疗词
    casual_titles = [
        "以前拍照总找角度 现在随便拍",
        "原相机随手拍 终于不用猛找角度了",
        "纠结了好久的小事 终于踏实落地",
        "自拍终于不用P了 原图直出",
        "最近开前置镜头 心情都跟着明朗",
        "出门涂个口红 就觉得状态很在线",
        "给自己的小礼物 真的选到心坎里",
        "随手记录一下 最近的松弛好状态",
        "终于告别拍照修图半小时的日子",
        "朋友都问最近是不是休息得特别好",
        "翻到以前的旧照 这份改变太值了",
        "大大方方开原相机 留个小记录",
    ]

    resonance_titles = [
        "被认真倾听审美细节的一天 真好",
        "想法被一下子听懂 真的很难得",
        "聊透之后 心里彻彻底底踏实了",
        "不显山露水的小进阶 太合心意了",
        "挂在心头的小困扰 悄悄翻篇了",
        "就怕用力过猛 这样自然像自己真好",
        "没有刻意痕迹 只是突然耐看了好多",
        "审美同频的沟通 比什么都让人安心",
        "从观望到拿定主意 很舒心的一次记录",
        "自然光随便一打 整个人都清朗了",
        "不声不响变顺眼 连闺蜜都没看出来",
        "保留原本辨识度 只是状态更舒展了",
    ]

    poetic_titles = [
        "润物细无声 是最耐听的夸法",
        "恰到好处的留白 分寸感拿捏绝了",
        "懂得适时收手的克制 才是真审美",
        "不争不抢的气韵 最耐得住细看",
        "少一分寡淡多一分嫌满 刚刚好",
        "不喧哗的美学默契 只有心安",
        "顺着原本的样子变耐看 从不抢戏",
        "山不显高水不显深 精气神自己立住",
        "留三分余地给自然表情 从容又舒展",
        "最好的状态 大概就是毫无雕琢痕迹",
        "克制又温和的细节 最戳心巴",
        "安安静静变舒展 给自己的小欢喜",
    ]

    casual_hooks = [
        "以前拍照不好看总要找半天光线，现在随手开前置直出都很顺眼",
        "出门简单涂个口红就觉得精气神很在线，完全没有那种紧绷假假的感觉",
        "身边的朋友还以为我最近作息变好瘦了点，说不上具体哪变了但就是耐看",
        "给自己的阶段小礼物，不用对着修图软件推半天细节的快乐谁懂啊",
        "趁着光线好留个日常碎片，安安静静像自己原本好状态的样子太可了",
        "没有夸张的大动静，就是每次路过镜子瞥一眼都觉得比以前舒展顺心",
    ]

    resonance_hooks = [
        "每处没说出口的小顾虑都被细致接住了，全程没有半点压力，比想象中轻松太多",
        "不是千篇一律的模板感，而是顺着原本的样子慢慢变耐看，最近自拍都顺手了",
        "以前总觉得镜头里差点精气神，现在自然光随便一打就很有干净的层次感",
        "最怕那种一眼看出来的刻意感，现在这种清清爽爽、完全像天生的状态太让人踏实了",
        "审美合拍真的太重要了，把心头纠结好久的小细节轻轻理顺，整个人都松弛下来",
        "做足功课再去沟通真的很值，想法被稳稳接住的感觉，第二天照镜子只有心安",
    ]

    poetic_hooks = [
        "不僵、不假、不刻意，在恰到好处的地方懂得收手，才是最难拿捏的分寸感",
        "这场体验没有咋咋呼呼的喧哗，只有心安。第二天照镜子，才明白什么叫润物细无声",
        "好的审美从来不抢戏，不争不抢地把原本的精气神悄悄托起来就足够耐看了",
        "满则溢，盈则亏，懂得做减法的克制感，比盲目堆砌高级太多了",
        "山不显高，水不显深，不显山露水地让整个人的气韵清朗起来，越细看越舒心",
        "留住自己原本的辨识度，在毫厘之间多一点柔和与松弛，连日常微笑都是自在的",
    ]

    def _compose_body(hooks: List[str], idx: int) -> str:
        hook = random.choice(hooks)
        if length_mode == "ultra_short":
            if user_clue and 6 <= len(user_clue) <= 26 and user_clue != orig_content.strip():
                return enforce_content_limit(f"{user_clue}～")
            # 截取单句高存活素人短句 (16~36字)
            return enforce_content_limit(f"{hook}～")
        if user_clue and len(user_clue) <= 28 and user_clue not in hook:
            if idx == 0:
                return enforce_content_limit(f"{user_clue}，{hook}～")
            return enforce_content_limit(f"{hook}。{user_clue}。")
        return enforce_content_limit(f"{hook}。")

    variants = [
        {
            "style_key": "casual_ugc",
            "style_name": "素人随手拍·原相机松弛风（高存活铺量）",
            "title": enforce_title_limit(random.choice(casual_titles)),
            "content": _compose_body(casual_hooks, 0),
            "strategy_note": "纯原相机/涂口红/照镜子日常切入，零五官部位词、零轮廓词，实测存活率最高",
        },
        {
            "style_key": "resonance_diary",
            "style_name": "审美共鸣·倾听心安风（适合医生/主理人号）",
            "title": enforce_title_limit(random.choice(resonance_titles)),
            "content": _compose_body(resonance_hooks, 1),
            "strategy_note": "聚焦“想法被听懂、不套模板、顺着原本底子变耐看”，切断医美项目判定链",
        },
        {
            "style_key": "restrained_poetic",
            "style_name": "克制留白·润物无声风（适合媄珀润/高端品项）",
            "title": enforce_title_limit(random.choice(poetic_titles)),
            "content": _compose_body(poetic_hooks, 2),
            "strategy_note": "以“分寸感、懂得收手、润物细无声”替代塑形功效描述，彻底规避器械与部位风控",
        },
    ]

    for idx, v in enumerate(variants):
        v["title"] = enforce_title_limit(sanitize_text_deterministic(v["title"], idx, strip_anatomy=True)[0])
        v["content"] = enforce_content_limit(sanitize_text_deterministic(v["content"], idx + 3, strip_anatomy=True)[0])

    return variants


async def _call_llm_variants(
    orig_title: str,
    orig_content: str,
    kept_topics: List[str],
    length_mode: str,
    llm_config: Dict[str, Any],
) -> Optional[List[Dict[str, str]]]:
    """调用 OpenAI 兼容大模型接口进行去部位·去轮廓深度隐晦化改写。"""
    api_key = (llm_config.get("api_key") or "").strip()
    api_base = (llm_config.get("api_base") or "https://api.openai.com/v1").strip().rstrip("/")
    model = (llm_config.get("model") or "deepseek-chat").strip()
    if not api_key:
        return None

    length_desc = {
        "ultra_short": "极简素人短句（正文严格控制在 15~36 字，一两句话点到为止，像随手发的朋友圈）",
        "short": "自然日常短图文（正文控制在 35~80 字，口语化真实感受）",
        "detailed": "走心随笔体验（正文控制在 85~180 字，情绪细腻克制）",
    }.get(length_mode, "极简素人短句（正文控制在 15~36 字）")

    forbidden_medical = "、".join(list(CRITICAL_MEDICAL_MAP.keys())[:24])
    forbidden_anatomy = "、".join(list(ANATOMY_CONTOUR_MAP.keys())[:22])

    system_prompt = f"""你是资深小红书内容风控与高存活素人种草专家。
我们实测了 682 条发布数据发现核心风控规律：当话题带有机构或品项词（如 {' '.join('#' + t for t in kept_topics)}）时，一旦标题或正文中出现【任何五官部位词或轮廓塑形词】，就会与机构话题形成“医美导流共现闭环”导致被秒删！而存活下来的笔记全部采用【纯情绪体验 + 照镜子/原相机松弛状态 + 审美被听懂的心安感】。

必须严格遵守以下硬性规则：
1. 【字数铁律】标题 <= 20 字（建议 11~17 字）；正文 <= 500 字，目标篇幅：{length_desc}。
2. 【严禁医疗词】严禁出现：{forbidden_medical} 等任何医疗/针剂/机构/剂量/价格/私信词汇。
3. 【严禁部位与轮廓词（最关键！）】标题和正文中严禁出现任何具体面部解剖部位或塑形词，严禁出现：{forbidden_anatomy}（即不准提鼻子、不准提轮廓、不准提面中、不准提骨相、不准提五官、不准提凹陷/折叠度！）。
4. 【高存活改写方向】用“以前拍照总找角度现在随手开前置”“想法被一下子听懂的心安”“不僵不假懂得适时收手的分寸感”“润物细无声的耐看”“出门涂个口红状态就很在线”来隐晦表达满意感。严禁“姐妹们/家人们/绝绝子”等营销套话。
5. 输出严格 JSON 对象：
{{
  "variants": [
    {{
      "style_key": "casual_ugc",
      "style_name": "素人随手拍·原相机松弛风（高存活铺量）",
      "title": "<20字以内无部位词标题>",
      "content": "<无部位词正文>",
      "strategy_note": "<一句话说明隐晦思路>"
    }},
    {{
      "style_key": "resonance_diary",
      "style_name": "审美共鸣·倾听心安风（适合医生/主理人号）",
      "title": "<20字以内无部位词标题>",
      "content": "<无部位词正文>",
      "strategy_note": "<一句话说明隐晦思路>"
    }},
    {{
      "style_key": "restrained_poetic",
      "style_name": "克制留白·润物无声风（适合媄珀润/高端品项）",
      "title": "<20字以内无部位词标题>",
      "content": "<无部位词正文>",
      "strategy_note": "<一句话说明隐晦思路>"
    }}
  ]
}}"""

    user_prompt = (
        f"【原标题】：{orig_title or '（无）'}\n"
        f"【原正文】：{orig_content or '（无）'}\n"
        f"请输出完全不含部位词、轮廓词与医疗词的 3 套隐晦方案 JSON："
    )

    url = f"{api_base}/chat/completions" if not api_base.endswith("/chat/completions") else api_base
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.82,
    }

    async with httpx.AsyncClient(timeout=28.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        raw_text = data["choices"][0]["message"]["content"].strip()

    json_match = re.search(r"\{[\s\S]*\}", raw_text)
    if not json_match:
        return None
    parsed = json.loads(json_match.group(0))
    raw_variants = parsed.get("variants")
    if not isinstance(raw_variants, list) or not raw_variants:
        return None

    cleaned_variants: List[Dict[str, str]] = []
    for idx, item in enumerate(raw_variants[:3]):
        t_clean, _ = sanitize_text_deterministic(str(item.get("title", "")), idx, strip_anatomy=True)
        c_clean, _ = sanitize_text_deterministic(str(item.get("content", "")), idx + 5, strip_anatomy=True)
        cleaned_variants.append({
            "style_key": str(item.get("style_key") or f"llm_{idx}"),
            "style_name": str(item.get("style_name") or f"AI 隐晦方案 {idx + 1}"),
            "title": enforce_title_limit(t_clean),
            "content": enforce_content_limit(c_clean),
            "strategy_note": str(item.get("strategy_note") or "大模型去部位隐晦转译 + 本地共现词二次清洗"),
        })
    return cleaned_variants


async def rewrite_full_note(
    raw_title: str,
    raw_content: str,
    raw_topics: Any,
    settings: Dict[str, Any],
    length_mode: str = "ultra_short",
    max_topics: int = 3,
    auto_fill_cover: bool = True,
    pinned_topics: Optional[List[str]] = None,
    excluded_topics: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """主入口：输入原始标题、文案、话题 -> 输出原稿共现风控诊断、2~3个黄金配比话题与3套零部位隐晦文案。"""
    title, content, topics = split_combined_input(raw_title, raw_content, raw_topics)
    protected_keywords = settings.get("protected_topic_keywords", DEFAULT_PROTECTED_TOPIC_KEYWORDS)
    blacklist_topics = settings.get("blacklist_topics", HIGH_RISK_TOPICS_BLACKLIST)

    before_diagnosis = diagnose_note(
        title=title,
        content=content,
        topics=topics,
        protected_keywords=protected_keywords,
        blacklist_topics=blacklist_topics,
    )

    theme = detect_theme(title, content, topics)
    topic_result = optimize_topics(
        topics=topics,
        theme=theme,
        protected_keywords=protected_keywords,
        blacklist_topics=blacklist_topics,
        pinned_topics=pinned_topics,
        excluded_topics=excluded_topics,
        max_topics=max_topics,
        auto_fill_cover=auto_fill_cover,
    )

    llm_cfg = settings.get("llm", {})
    engine_used = "local_hybrid"
    llm_error: Optional[str] = None
    variants: Optional[List[Dict[str, str]]] = None

    if llm_cfg.get("api_key"):
        try:
            variants = await _call_llm_variants(
                orig_title=title,
                orig_content=content,
                kept_topics=topic_result["final_topics"],
                length_mode=length_mode,
                llm_config=llm_cfg,
            )
            if variants:
                engine_used = f"llm ({llm_cfg.get('model', 'custom')}) + 去部位共现清洗"
        except Exception as exc:
            llm_error = str(exc)

    if not variants:
        variants = _build_local_variants(
            orig_title=title,
            orig_content=content,
            theme=theme,
            length_mode=length_mode,
        )

    enriched_variants: List[Dict[str, Any]] = []
    for v in variants:
        after_diag = diagnose_note(
            title=v["title"],
            content=v["content"],
            topics=topic_result["final_topics"],
            protected_keywords=protected_keywords,
            blacklist_topics=blacklist_topics,
        )
        enriched_variants.append({
            **v,
            "title_length": len(v["title"]),
            "content_length": len(v["content"]),
            "after_risk_score": after_diag["risk_score"],
            "after_risk_level": after_diag["risk_level"],
            "after_risk_label": after_diag["risk_label"],
        })

    return {
        "parsed_input": {
            "title": title,
            "content": content,
            "topics": topics,
            "theme": theme,
        },
        "engine_used": engine_used,
        "llm_error": llm_error,
        "before_diagnosis": before_diagnosis,
        "topic_optimization": topic_result,
        "variants": enriched_variants,
    }
