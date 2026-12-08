# -*- coding: utf-8 -*-
"""
小红书医美文案与话题隐晦化改写引擎：
1. 多维风控评分与命中文案/话题诊断
2. 话题智能精简（必保重要话题锁定 + 高危医疗话题剔除 + 商业浓度稀释）
3. 双引擎文案改写（OpenAI 兼容大模型 API + 本地深度语义隐晦重构兜底），严格保证标题 <= 20 字、正文 <= 500 字。
"""

import json
import random
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .risk_lexicon import (
    CRITICAL_MEDICAL_MAP,
    DEFAULT_PROTECTED_TOPIC_KEYWORDS,
    DIVERSION_TERM_MAP,
    EXTREME_CLAIM_MAP,
    HIGH_RISK_TOPICS_BLACKLIST,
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
            # 优先匹配 #xxx 形式；若不含 # 则按空白/逗号/分号切分
            hash_matches = re.findall(r"#([^\s#,，;；#]+)", s)
            if hash_matches:
                items = hash_matches
            else:
                items = re.split(r"[\s,，;；、]+", s)

    cleaned: List[str] = []
    seen = set()
    for item in items:
        tag = item.strip().lstrip("#").rstrip("#").strip()
        # 剔除小红书复制出来的 "[话题]#" 后缀
        tag = re.sub(r"\[话题\]$", "", tag).strip()
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    return cleaned


def split_combined_input(title: str, content: str, topics_raw: Any) -> Tuple[str, str, List[str]]:
    """
    如果用户把整篇笔记（标题+正文+#话题）一次性粘贴进了正文框，自动拆分出标题、正文与话题。
    """
    t = (title or "").strip()
    c = (content or "").strip()
    topics = parse_raw_topics(topics_raw)

    # 从正文中提取尾部或内嵌的 #话题（支持 #话题 或 #话题[话题]#）
    if c:
        inline_tags = re.findall(r"#([^\s#,，;；#]+?)(?:\[话题\])?#?(?=\s|$|#)", c)
        if inline_tags:
            for tag in inline_tags:
                clean_tag = tag.strip()
                if clean_tag and clean_tag not in topics:
                    topics.append(clean_tag)
            # 清理正文末尾连续的话题串
            c = re.sub(r"(?:\s*#[^\s#,，;；#]+(?:\[话题\])?#?)+\s*$", "", c).strip()

    if not t and c:
        lines = [ln.strip() for ln in c.splitlines() if ln.strip()]
        if len(lines) >= 2 and len(lines[0]) <= 28:
            t = lines[0]
            c = "\n".join(lines[1:]).strip()
        else:
            # 取第一句作为初始标题草稿
            first_clause = re.split(r"[，。！？!?,~\n]", lines[0])[0].strip()
            t = first_clause[:TITLE_MAX_LEN]

    return t, c, topics


def detect_theme(title: str, content: str, topics: List[str]) -> str:
    """根据原素材语义识别细分主题，用于匹配最贴合的隐晦表达视角。"""
    blob = f"{title} {content} {' '.join(topics)}"
    if any(k in blob for k in ["媄珀润", "分寸", "喧哗", "内力", "山不显", "水不显", "润物", "不僵"]):
        return "poetic"
    if any(k in blob for k in ["鼻基底", "鼻子", "侧颜", "鼻翼", "山根", "鼻梁"]):
        return "nose"
    if any(k in blob for k in ["面中", "凹陷", "扁平", "折叠度", "高光", "提亮", "法令"]):
        return "midface"
    if any(k in blob for k in ["轮廓", "骨相", "嘴凸", "脸型", "线条", "下颌", "松弛"]):
        return "contour"
    return "general"


def is_protected_topic(
    topic: str,
    protected_keywords: List[str],
    pinned_topics: Optional[List[str]] = None,
) -> bool:
    if pinned_topics and topic in pinned_topics:
        return True
    t_lower = topic.lower()
    for kw in protected_keywords:
        k = kw.strip().lstrip("#")
        if k and k.lower() in t_lower:
            return True
    return False


def is_high_risk_topic(topic: str, blacklist: List[str]) -> Tuple[bool, str]:
    t_clean = topic.strip().lstrip("#")
    for bad in blacklist:
        b = bad.strip().lstrip("#")
        if not b:
            continue
        if t_clean.lower() == b.lower():
            return True, f"命中直白医美高危标签「#{b}」，极易触发未报备商单机审"
    # 子串高危检测
    high_risk_substrings = ["玻尿酸", "整形", "微整", "医美", "打针", "注射", "填充", "隆鼻", "瘦脸针", "水光针", "肉毒"]
    for sub in high_risk_substrings:
        if sub in t_clean:
            return True, f"包含医疗敏感词「{sub}」，建议剔除降低医疗导流判定"
    return False, ""


def diagnose_note(
    title: str,
    content: str,
    topics: List[str],
    protected_keywords: Optional[List[str]] = None,
    blacklist_topics: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """对标题、正文、话题进行全方位小红书医美风控扫描与评分。"""
    p_keywords = protected_keywords if protected_keywords is not None else DEFAULT_PROTECTED_TOPIC_KEYWORDS
    b_topics = blacklist_topics if blacklist_topics is not None else HIGH_RISK_TOPICS_BLACKLIST

    issues: List[Dict[str, str]] = []
    score = 0

    # 1. 字数合规检查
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

    # 2. 扫描高危医疗词（按词长降序避免重复子串误报）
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
                    score += 22
                    issues.append({
                        "severity": "high",
                        "location": location_name,
                        "word": word,
                        "reason": "直白医疗/针剂/机构术语，易触发医美软广秒删",
                        "suggestion": f"隐晦替换为：「{' / '.join(CRITICAL_MEDICAL_MAP[word][:2])}」",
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
                        "reason": "功效绝对化断言/夸张对比，易触发虚假医美宣传审核",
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
                        "suggestion": f"改为自然交流或移除，如「{DIVERSION_TERM_MAP[word][0]}」",
                    })

        # 剂量/价格数字表达检测
        for m in re.finditer(r"\d+(?:\.\d+)?\s*(?:ml|ML|毫升|支|针|cc|CC)", text):
            score += 20
            issues.append({
                "severity": "high",
                "location": location_name,
                "word": m.group(0),
                "reason": "明确注射剂量/支数属于典型医美诊疗描述",
                "suggestion": "改为「恰到好处的分寸感」「适量衔接」",
            })

    # 3. 话题风控扫描与商业浓度计算
    commercial_count = 0
    high_risk_topic_count = 0
    for tag in topics:
        is_prot = is_protected_topic(tag, p_keywords)
        is_bad, bad_reason = is_high_risk_topic(tag, b_topics)
        if is_prot:
            commercial_count += 1
        if is_bad and not is_prot:
            high_risk_topic_count += 1
            commercial_count += 1
            score += 18
            issues.append({
                "severity": "high",
                "location": "话题",
                "word": f"#{tag}",
                "reason": bad_reason,
                "suggestion": "自动剔除并补充自然生活类标签稀释浓度",
            })
        elif any(k in tag for k in ["微调", "鼻基底", "轮廓固定", "提升", "抗衰", "变美"]):
            commercial_count += 0.5

    if topics:
        comm_ratio = commercial_count / len(topics)
        if len(topics) >= 5 and comm_ratio > 0.6:
            score += 14
            issues.append({
                "severity": "medium",
                "location": "话题结构",
                "word": f"商业标签占比 {int(comm_ratio * 100)}% ({len(topics)}个话题)",
                "reason": "短图文挂载过多高浓度商业/医美话题，容易被识别为矩阵铺量商单",
                "suggestion": "保留核心品牌/品项话题，删减直白医疗词，总话题控制在 3~5 个",
            })

    score = min(100, int(score))
    if score >= 45:
        level = "high"
        label = "高危（极易秒删/仅自己可见）"
    elif score >= 20:
        level = "medium"
        label = "中度风险（易限流/无自然推流）"
    else:
        level = "low"
        label = "安全（符合小红书原生种草语感）"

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
    max_topics: int = 5,
    auto_fill_cover: bool = True,
) -> Dict[str, Any]:
    """
    话题少量删除 + 重要话题保留：
    1. 锁定命中重要白名单（如 #重庆铜雀台、医生名、#MF骨相高光支架、#媄珀润）或用户手动钉住的话题；
    2. 自动剔除 #玻尿酸、#面部微调 等直白高危医疗话题；
    3. 适量精简超出预算的次要泛医美话题，按需补充 1 个原相机/生活感保护话题稀释商业浓度。
    """
    p_keywords = protected_keywords if protected_keywords is not None else DEFAULT_PROTECTED_TOPIC_KEYWORDS
    b_topics = blacklist_topics if blacklist_topics is not None else HIGH_RISK_TOPICS_BLACKLIST
    pinned = set(pinned_topics or [])
    excluded = set(excluded_topics or [])

    kept_important: List[str] = []
    kept_normal: List[str] = []
    removed: List[Dict[str, str]] = []

    for tag in topics:
        if tag in excluded:
            removed.append({"topic": tag, "reason": "手动取消保留"})
            continue
        if is_protected_topic(tag, p_keywords, list(pinned)):
            kept_important.append(tag)
            continue
        is_bad, bad_reason = is_high_risk_topic(tag, b_topics)
        if is_bad:
            removed.append({"topic": tag, "reason": bad_reason})
            continue
        kept_normal.append(tag)

    # 控制总话题数，保证“少量删除、核心全留、留出至少 1 个生活感标签位”
    effective_max = max(len(kept_important), max_topics)
    # 判断现有普通话题里是否已经有纯生活化保护词
    organic_markers = ["自拍", "碎碎念", "日常", "原相机", "松弛感", "拍照", "随笔", "记录", "体验", "小红书"]
    has_organic = any(any(m in t for m in organic_markers) for t in kept_normal)

    reserve_for_cover = 1 if (auto_fill_cover and not has_organic and len(kept_important) < effective_max) else 0
    allowed_normal_slots = max(0, effective_max - len(kept_important) - reserve_for_cover)

    # 优先保留偏生活感/低敏感的普通话题，把更偏医美功效的排后面以便少量精简
    def _normal_priority(t: str) -> int:
        if any(m in t for m in organic_markers):
            return 0
        if any(m in t for m in ["高光", "折叠", "骨相", "线条", "侧颜"]):
            return 1
        return 2

    sorted_normal = sorted(kept_normal, key=_normal_priority)
    surviving_normal_set = set(sorted_normal[:allowed_normal_slots])
    final_normal: List[str] = []
    for t in kept_normal:
        if t in surviving_normal_set:
            final_normal.append(t)
        else:
            removed.append({"topic": t, "reason": "少量精简次要标签，降低单篇商业话题堆叠度"})

    added_cover: List[str] = []
    final_topics = list(kept_important) + final_normal

    if auto_fill_cover and len(final_topics) < effective_max:
        # 如果商业标签占比偏高 (>50%) 且缺少原生生活标签，补 1 个低风控生活氛围词
        has_any_organic = any(any(m in t for m in organic_markers) for t in final_topics)
        if not has_any_organic and len(kept_important) > 0:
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


def sanitize_text_deterministic(text: str, seed_offset: int = 0) -> Tuple[str, List[Dict[str, str]]]:
    """确定性敏感词清洗与软化：确保任何引擎输出的文本都不残留秒删违禁词。"""
    if not text:
        return "", []
    result = text
    replacements: List[Dict[str, str]] = []

    # 剂量表达式软化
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
    """严格裁剪标题到 20 字以内，优先按自然分句截断而非生硬劈断词语。"""
    t = re.sub(r"\s+", " ", (title or "").strip())
    t = t.strip("。！!，,、~～")
    if len(t) <= TITLE_MAX_LEN:
        return t
    # 尝试去掉尾部分句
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
    length_mode: str = "short",
) -> List[Dict[str, str]]:
    """
    本地深度语义隐晦重构引擎（无需外部 API Key 即可生成 3 套不同人设视角的高存活小红书文案）：
    保留原稿中的个人情境线索（如生日礼物、朋友评价、拍照不用修图等），同时剥离医美直白话术。
    """
    clean_t, _ = sanitize_text_deterministic(orig_title, seed_offset=0)
    clean_c, _ = sanitize_text_deterministic(orig_content, seed_offset=1)

    # 提炼用户原稿中的核心体验句（若原稿已有不错的生活细节，清洗后融入）
    user_clue = clean_c.strip("。~～ ")

    theme_pools = {
        "midface": {
            "casual_titles": [
                "原相机随手拍 终于不用猛找角度了",
                "翻到以前的旧照 这点小变化太值了",
                "面中留白顺了之后 拍照真的省心",
                "最近前置直出 自己看着都舒心",
                "以前自拍总躲顶光 现在随便拍",
                "不声不响变顺眼 闺蜜都没看出破绽",
                "终于告别拍照修半小时的日子了",
                "随手记录一下 最近的原相机状态",
                "纠结了好久的小心思 总算落地了",
                "不显山露水的小进阶 太合心意了",
            ],
            "aura_titles": [
                "面中光影立住 五官一下子舒展开了",
                "高光落对地方 比厚重修容自然太多",
                "终于懂了什么叫平整又自然的折叠度",
                "不显山露水的立体感 像原生的一样",
                "面部平整度一上来 淡妆都很有质感",
                "顶光下也不怕显疲惫 线条干净多了",
                "把面中留白理顺 整个五官都清朗了",
                "不假不绷的光影层次感 越看越顺眼",
                "比起浓妆修容 骨相干净真的太加分",
                "光线随便一打 脸型流畅度就出来了",
            ],
            "poetic_titles": [
                "不喧哗的骨相细节 最耐得住细看",
                "恰到好处的留白与支撑 刚刚好",
                "挂在心头的小困扰 悄悄翻篇了",
                "润物细无声的变化 最戳心巴",
                "顺着原本底子变耐看 从不抢戏",
                "克制又柔和的线条 才是最好的分寸",
                "不是一眼看出的大动静 却耐看了好多",
                "少即是多 把松弛感留在眉眼之间",
                "安安静静变舒展 给自己的小欢喜",
                "被认真倾听审美细节的一天 真好",
            ],
            "casual_hooks": [
                "以前开前置总觉得正面少点精气神，现在自然光随便一拍就很顺眼",
                "身边的朋友还以为我最近休息得好瘦了点，其实就是面中平整度顺过来了",
                "最怕那种一眼假的紧绷感，这种安安静静像自己长出来的状态真的太可了",
                "出门简单涂个口红气色就很在线，再也不用对着修图软件推半天线条了",
                "趁着周末留个日常小记录，大大方方开原相机的快乐终于体会到了",
                "没有夸张的变化，就是每次路过镜子瞥一眼都觉得比以前舒展耐看",
            ],
            "aura_hooks": [
                "一直觉得耐看的脸不是堆出来的，面中衔接柔顺之后，随便打点淡妆就很有层次感",
                "就怕假面感，现在不管是侧脸还是正面顶光，线条都很干净柔和",
                "比起大动干戈，把鼻翼两侧和面中的光影过渡理顺，整个人的松弛感立马就出来了",
                "审美合拍真的太重要了，顺着原本的五官比例把折叠度轻轻托起来，自然到像天生的",
                "以前总靠高光粉拼命提亮面中，现在素颜状态下光影落点都很干净立体",
                "保留自己原本的辨识度，只是把疲惫的凹陷阴影柔化掉，整张脸就清透了",
            ],
            "poetic_hooks": [
                "不僵、不假、不刻意，在恰好的分寸里收手，才是最难得的美学默契",
                "不是那种一眼被看出来的大动静，只是每次照镜子都觉得眉眼舒展、气质立住了",
                "好的骨相审美从不抢戏，顺着原本的底子把精气神悄悄托起来就够了",
                "克制比堆砌更考验功力，留一点自然的呼吸感，反而越细看越耐看",
                "心头纠结已久的小细节总算翻篇，清清爽爽、毫不费力的状态最让人踏实",
                "分寸感拿捏到位的时候，连日常微笑的弧度都是轻松自在的",
            ],
        },
        "nose": {
            "casual_titles": [
                "侧颜随手一拍 现在终于敢开原相机",
                "以前拍照全靠修图 现在原图直出",
                "困扰好久的侧脸线条 总算顺眼了",
                "终于不用每次自拍都刻意找侧脸角度",
                "中轴线立体了点 拍照真的省心太多",
                "翻相册才发觉 侧脸柔和了这么多",
                "随手抓拍也不怵镜头了 开心记录",
                "给自己的小勇气 换来天天好心情",
            ],
            "aura_titles": [
                "鼻周与面中衔接顺了 立体度好自然",
                "光影落在中轴线上 五官都清秀了",
                "不突兀的立体感 真的越看越耐看",
                "中轴线立体度一出来 淡妆就很出片",
                "侧颜折叠度理顺后 气质干净了好多",
                "毫无雕琢痕迹的原生立体感 太绝了",
                "鼻翼两侧阴影淡了 整张脸都亮堂了",
                "自然光下的侧脸弧度 自己都忍不住多看",
            ],
            "poetic_titles": [
                "克制又干净的线条感 太懂分寸了",
                "顺着骨相生长的立体感 从不突兀",
                "被认真倾听审美细节的一天 值了",
                "毫厘之间的柔和衔接 最考验审美",
                "不争不抢的侧颜气韵 越看越舒心",
                "留住个人特色的微光 恰到好处",
            ],
            "casual_hooks": [
                "以前拍照总觉得中轴线塌塌的没精神，现在随手抓拍侧颜都很扛打",
                "没有那种生硬的网红感，就是很自然地把原本五官的灵气衬出来了",
                "留个日常小记录，不用疯狂推修图拉高光的快乐谁懂啊",
                "朋友见了只夸最近妆容显得很精致清透，完全看不出刻意的痕迹",
            ],
            "aura_hooks": [
                "其实中轴线和鼻周衔接不在于多夸张，过渡自然了，正面侧面光线都很干净",
                "最满意的就是这种毫无雕琢痕迹的原生感，像天生骨相就长得很舒展",
                "审美在线的沟通真的太重要了，保留个人特色的同时把折叠度悄悄提了上来",
                "光线从侧面打过来的时候，柔和又利落的衔接感真的比浓妆修容高级太多",
            ],
            "poetic_hooks": [
                "山不显高而自秀，线条柔和有度，整张脸的留白都变得高级起来",
                "真正耐看的细节从来不张扬，不争不抢地把五官衬托得刚刚好",
                "少一分寡淡，多一分嫌满，拿捏住这份克制的立体感真的很惊喜",
            ],
        },
        "poetic": {
            "casual_titles": [
                "状态悄悄在线 连自拍都松弛了好多",
                "给自己的小礼物 越看越合心意",
                "不假不绷的自然感 真的选对了",
                "最近原相机直出 心情都跟着明朗",
                "朋友都问最近是不是休息得特别好",
                "随手拍的日常 状态松弛又舒展",
                "没有尴尬期 安安静静变耐看了",
                "被夸气色清朗的一天 留个小记录",
            ],
            "aura_titles": [
                "润而不满的轮廓感 光影下太耐看了",
                "骨相平整度一顺 整个人精气神都在",
                "既有支撑力又灵动 这份自然太难得",
                "柔和又有筋骨感 淡妆素颜都扛打",
                "轮廓线条立住了 整个人的气场都柔了",
                "不显刻意的饱满与清透 刚刚好",
                "自然光下的轮廓流畅度 真的很加分",
                "懂得留白的骨相思路 越看越高级",
            ],
            "poetic_titles": [
                "骨相上的功夫 从来不喧哗",
                "恰到好处的内力 分寸感拿捏绝了",
                "润物细无声 是最耐听的夸奖",
                "山不显高水不显深 轮廓自成气象",
                "懂得适时收手的分寸 才是真高级",
                "不争不抢的骨相气韵 最耐岁月细看",
                "在毫厘之间藏住锋芒 温柔又有力量",
                "好的审美如写意留白 舒展而从容",
            ],
            "casual_hooks": [
                "最怕显假显肿，现在这种自然舒展、完全看不出刻意痕迹的状态太戳我了",
                "朋友见了都说最近气色和状态特别松弛，但又说不出具体哪里变了",
                "留个阶段小记录，大大方方开前置镜头的感觉真好",
                "不用刻意找灯光找角度，日常随手一拍都是舒舒服服的自己",
            ],
            "aura_hooks": [
                "撑得住轮廓、又不失柔和表情，光线打下来的时候面部线条特别干净连贯",
                "审美这件事，懂得在刚刚好的地方收手，比盲目做加法高级太多了",
                "把松散的线条轻轻托住，整个面部的折叠度和精气神一下子就清朗起来",
                "既有柔润的光泽度又有清晰的轮廓支撑，素颜出门也觉得底气十足",
            ],
            "poetic_hooks": [
                "撑、不假、不僵，润到恰到好处便收手，这才是最难拿捏的东方分寸感",
                "好的审美像写意山水，不显山露水，却让整张脸的骨相气韵稳稳立住",
                "不追求千篇一律的模板，顺着原本的骨相脉络轻轻提气，耐看又从容",
                "满则溢，盈则亏，留三分余地给自然表情，才是真正耐看的东方骨相美学",
            ],
        },
    }
    pool = theme_pools.get(theme, theme_pools["midface"])

    def _compose_body(hooks: List[str], idx: int) -> str:
        hook = random.choice(hooks)
        if not user_clue:
            body = f"{hook}～"
        elif len(user_clue) <= 26 and user_clue not in hook:
            # 融合用户原本的短句细节，保证每篇既有原意又更隐晦饱满
            if idx == 0:
                body = f"{user_clue}，{hook}～"
            elif idx == 1:
                body = f"{hook}。{user_clue}，原相机直出也很安心。"
            else:
                body = f"{user_clue}。{hook}。"
        else:
            body = user_clue if idx == 0 and len(user_clue) >= 18 else f"{hook}。{user_clue}"

        if length_mode == "ultra_short":
            # 极简模式（适配你们平台 12~30 字的高存活超短素人风）
            short_clause = user_clue if (8 <= len(user_clue) <= 28) else hook.split("，")[0] + "，" + hook.split("，")[-1]
            return enforce_content_limit(short_clause + "～")
        return enforce_content_limit(body)

    # 若清洗后的原标题本身很短且无风险，第1套优先微调原标题保留原味
    t1_candidate = clean_t if (5 <= len(clean_t) <= TITLE_MAX_LEN and clean_t != orig_title) else random.choice(pool["casual_titles"])

    variants = [
        {
            "style_key": "casual_ugc",
            "style_name": "素人随手拍·碎碎念风（推荐矩阵铺量）",
            "title": enforce_title_limit(t1_candidate),
            "content": _compose_body(pool["casual_hooks"], 0),
            "strategy_note": "伪装成日常原相机自拍/生活随笔，用“角度/顺眼/松弛”替代功效对比",
        },
        {
            "style_key": "light_bone",
            "style_name": "光影妆容·骨相美学风（高赞种草感）",
            "title": enforce_title_limit(random.choice(pool["aura_titles"])),
            "content": _compose_body(pool["aura_hooks"], 1),
            "strategy_note": "借用化妆高光修容、面部折叠度与光线层次感隐喻轮廓变化，规避医疗词",
        },
        {
            "style_key": "restrained_poetic",
            "style_name": "克制质感·东方分寸风（适合高端品项/媄珀润）",
            "title": enforce_title_limit(random.choice(pool["poetic_titles"])),
            "content": _compose_body(pool["poetic_hooks"], 2),
            "strategy_note": "以东方留白与分寸感切入，零推销感、零医美词，极难触发广审模型",
        },
    ]

    # 二次兜底清洗确保零残留违禁词
    for idx, v in enumerate(variants):
        v["title"] = enforce_title_limit(sanitize_text_deterministic(v["title"], idx)[0])
        v["content"] = enforce_content_limit(sanitize_text_deterministic(v["content"], idx + 3)[0])

    return variants


async def _call_llm_variants(
    orig_title: str,
    orig_content: str,
    kept_topics: List[str],
    length_mode: str,
    llm_config: Dict[str, Any],
) -> Optional[List[Dict[str, str]]]:
    """调用 OpenAI 兼容大模型接口进行深度隐晦化改写，返回 3 套风格方案。"""
    api_key = (llm_config.get("api_key") or "").strip()
    api_base = (llm_config.get("api_base") or "https://api.openai.com/v1").strip().rstrip("/")
    model = (llm_config.get("model") or "deepseek-chat").strip()
    if not api_key:
        return None

    length_desc = {
        "ultra_short": "极简素人短句（正文严格控制在 15~38 字，一两句话点到为止，像随手发的朋友圈）",
        "short": "自然日常短图文（正文控制在 35~85 字，口语化真实分享，不啰嗦）",
        "detailed": "走心细节体验（正文控制在 90~200 字，细腻自然，分段呼吸感好）",
    }.get(length_mode, "自然日常短图文（正文控制在 35~85 字）")

    forbidden_samples = "、".join(list(CRITICAL_MEDICAL_MAP.keys())[:25] + list(EXTREME_CLAIM_MAP.keys())[:12])

    system_prompt = f"""你是资深小红书医美内容合规与高存活种草文案专家。
当前任务：将用户输入的医美笔记（常见为轮廓固定、面中凹陷、鼻基底、骨相支架、玻尿酸美学等）改写为**极其隐晦、去广告感、像真人素人日常分享、不会被小红书系统秒删或判定为未报备医美软广**的文案。

必须严格遵守以下硬性规则：
1. 【字数铁律】标题必须 <= 20 个字符（含标点空格，建议 10~18 字）；正文必须 <= 500 个字符，目标篇幅：{length_desc}。
2. 【绝对禁词】标题与正文中严禁出现任何直白医疗/针剂/手术/医院/医生/剂量/极限功效断言/私信导流词汇（例如严禁出现：{forbidden_samples} 等）。正文里也不要直接点名医院全称或产品器械全称（品牌词只留在话题标签里即可）。
3. 【隐晦转译技巧】
   - 把“打针/填充/支架/玻尿酸”转化为：光影层次感、面中留白衔接、骨相平整度、高光落点、恰到好处的支撑与分寸感；
   - 把“前后差别巨大/彻底解决凹陷”转化为：以前拍照总找角度现在随手开前置、不是一眼看出的大动静但耐看了好多、心头小困扰翻篇；
   - 严禁使用 AI 营销套话（禁止“姐妹们！”“家人们谁懂啊”“宝子们”“绝绝子”开头）。
4. 请一次性输出 3 套截然不同人设语感的隐晦方案，严格返回 JSON 对象（不要 markdown 代码块包裹之外的多余解释）：
{{
  "variants": [
    {{
      "style_key": "casual_ugc",
      "style_name": "素人随手拍·碎碎念风（推荐矩阵铺量）",
      "title": "<20字以内标题>",
      "content": "<正文>",
      "strategy_note": "<一句话说明隐晦转化思路>"
    }},
    {{
      "style_key": "light_bone",
      "style_name": "光影妆容·骨相美学风（高赞种草感）",
      "title": "<20字以内标题>",
      "content": "<正文>",
      "strategy_note": "<一句话说明隐晦转化思路>"
    }},
    {{
      "style_key": "restrained_poetic",
      "style_name": "克制质感·东方分寸风（适合高端品项）",
      "title": "<20字以内标题>",
      "content": "<正文>",
      "strategy_note": "<一句话说明隐晦转化思路>"
    }}
  ]
}}"""

    user_prompt = (
        f"【原标题】：{orig_title or '（无）'}\n"
        f"【原正文】：{orig_content or '（无）'}\n"
        f"【关联保留话题（供把握语境，切勿写进正文）】：{' '.join('#' + t for t in kept_topics)}\n"
        f"请输出 JSON："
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

    # 提取 JSON
    json_match = re.search(r"\{[\s\S]*\}", raw_text)
    if not json_match:
        return None
    parsed = json.loads(json_match.group(0))
    raw_variants = parsed.get("variants")
    if not isinstance(raw_variants, list) or not raw_variants:
        return None

    cleaned_variants: List[Dict[str, str]] = []
    for idx, item in enumerate(raw_variants[:3]):
        t_clean, _ = sanitize_text_deterministic(str(item.get("title", "")), idx)
        c_clean, _ = sanitize_text_deterministic(str(item.get("content", "")), idx + 5)
        cleaned_variants.append({
            "style_key": str(item.get("style_key") or f"llm_{idx}"),
            "style_name": str(item.get("style_name") or f"AI 隐晦方案 {idx + 1}"),
            "title": enforce_title_limit(t_clean),
            "content": enforce_content_limit(c_clean),
            "strategy_note": str(item.get("strategy_note") or "大模型语境隐晦转译 + 本地违禁词二次清洗"),
        })
    return cleaned_variants


async def rewrite_full_note(
    raw_title: str,
    raw_content: str,
    raw_topics: Any,
    settings: Dict[str, Any],
    length_mode: str = "ultra_short",
    max_topics: int = 5,
    auto_fill_cover: bool = True,
    pinned_topics: Optional[List[str]] = None,
    excluded_topics: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    主入口：输入原始标题、文案、话题 -> 输出原稿风控诊断、优化后话题详情、3 套隐晦文案及改写后风控对比。
    """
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
                engine_used = f"llm ({llm_cfg.get('model', 'custom')}) + 本地风控二次兜底"
        except Exception as exc:
            llm_error = str(exc)

    if not variants:
        variants = _build_local_variants(
            orig_title=title,
            orig_content=content,
            theme=theme,
            length_mode=length_mode,
        )

    # 为每个改写方案附上改写后的实时风控分与字数校验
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
