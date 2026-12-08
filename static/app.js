/* 小红书隐晦文案 & 实拍图防封工作台前端逻辑 */

const state = {
  settings: null,
  variants: [],
  activeVariantIdx: 0,
  keptImportantTopics: [],
  keptNormalTopics: [],
  addedCoverTopics: [],
  removedTopics: [], // [{topic, reason}]
  images: [],        // [{image_id, filename, orig_url, processed_url, scan, process, params}]
  activeImageIdx: 0,
  viewMode: "processed", // "processed" | "boxes"
  platformGroups: [],
  auditItems: [],
  auditSelectedKeys: new Set(),
};

// Utilities
function $(id) {
  return document.getElementById(id);
}

function showToast(msg, duration = 2800) {
  const box = $("toastContainer");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), duration);
}

async function apiJson(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `请求失败 (${res.status})`);
  }
  return data;
}

function getAllActiveTopics() {
  const all = [
    ...state.keptImportantTopics,
    ...state.keptNormalTopics,
    ...state.addedCoverTopics,
  ];
  return [...new Set(all)];
}

// Live Char Counters
function updateRawCounters() {
  $("rawTitleCount").textContent = `${$("rawTitle").value.trim().length} 字`;
  $("rawContentCount").textContent = `${$("rawContent").value.trim().length} 字`;
}

let diagnoseTimer = null;
function updateFinalCountersAndDiagnose() {
  const t = $("finalTitle").value.trim();
  const c = $("finalContent").value.trim();
  const tEl = $("finalTitleCount");
  const cEl = $("finalContentCount");
  tEl.textContent = `${t.length} / 20`;
  cEl.textContent = `${c.length} / 500`;
  tEl.classList.toggle("over-limit", t.length > 20);
  cEl.classList.toggle("over-limit", c.length > 500);

  clearTimeout(diagnoseTimer);
  diagnoseTimer = setTimeout(async () => {
    if (!t && !c) return;
    try {
      const res = await apiJson("/api/diagnose", {
        method: "POST",
        body: JSON.stringify({
          title: t,
          content: c,
          topics: getAllActiveTopics(),
        }),
      });
      renderAfterScore(res.diagnosis);
    } catch (_) {}
  }, 320);
}

function renderBeforeScore(diag) {
  const valEl = $("beforeScoreVal");
  valEl.textContent = `${diag.risk_score} 分`;
  valEl.className = `score-num ${diag.risk_level}`;
  $("beforeScoreLabel").textContent = diag.risk_label;

  const detailsBox = $("riskDetailsBox");
  const listEl = $("riskIssueList");
  listEl.innerHTML = "";
  if (diag.issues && diag.issues.length > 0) {
    detailsBox.hidden = false;
    $("riskDetailsSummary").textContent = `查看原稿命中的高危点（${diag.issues.length} 项）`;
    for (const item of diag.issues) {
      const li = document.createElement("li");
      li.innerHTML = `<strong>[${item.location}] ${escapeHtml(item.word)}</strong>：${escapeHtml(item.reason)}（${escapeHtml(item.suggestion)}）`;
      listEl.appendChild(li);
    }
  } else {
    detailsBox.hidden = true;
  }
}

function renderAfterScore(diag) {
  const valEl = $("afterScoreVal");
  valEl.textContent = `${diag.risk_score} 分`;
  valEl.className = `score-num ${diag.risk_level}`;
  $("afterScoreLabel").textContent = diag.risk_label;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// Render 3 Rewrite Variants
function renderVariants() {
  const wrap = $("variantCards");
  wrap.innerHTML = "";
  if (!state.variants.length) {
    wrap.innerHTML = `<div class="empty-hint">点击左侧「一键生成隐晦文案」后，将生成 3 套不同人设语感的安全方案</div>`;
    return;
  }

  state.variants.forEach((v, idx) => {
    const card = document.createElement("div");
    card.className = `variant-card ${idx === state.activeVariantIdx ? "active" : ""}`;
    card.innerHTML = `
      <div class="variant-top">
        <span class="variant-style">${escapeHtml(v.style_name)}</span>
        <span class="variant-risk-pill">风险 ${v.after_risk_score} 分 · 标题 ${v.title.length}/20</span>
      </div>
      <div class="variant-title">${escapeHtml(v.title)}</div>
      <div class="variant-content">${escapeHtml(v.content)}</div>
      <div class="variant-note">💡 ${escapeHtml(v.strategy_note)}</div>
    `;
    card.addEventListener("click", () => {
      state.activeVariantIdx = idx;
      applyActiveVariantToEditor();
      renderVariants();
    });
    wrap.appendChild(card);
  });
}

function applyActiveVariantToEditor() {
  const v = state.variants[state.activeVariantIdx];
  if (!v) return;
  $("finalTitle").value = v.title;
  $("finalContent").value = v.content;
  renderAfterScore({
    risk_score: v.after_risk_score,
    risk_level: v.after_risk_level,
    risk_label: v.after_risk_label,
  });
  updateFinalCountersAndDiagnose();
}

// Render Interactive Topic Chips
function renderTopicChips() {
  const activeWrap = $("activeTopicChips");
  const removedWrap = $("removedTopicChips");
  const removedBox = $("removedTopicWrapper");
  activeWrap.innerHTML = "";
  removedWrap.innerHTML = "";

  const createActiveChip = (tag, cls, prefix, bucketName) => {
    const span = document.createElement("span");
    span.className = `chip ${cls}`;
    span.title = "点击可移除该话题";
    span.innerHTML = `${prefix}#${escapeHtml(tag)} <small>×</small>`;
    span.addEventListener("click", () => {
      state[bucketName] = state[bucketName].filter((t) => t !== tag);
      state.removedTopics.push({ topic: tag, reason: "手动移除" });
      renderTopicChips();
      updateFinalCountersAndDiagnose();
    });
    activeWrap.appendChild(span);
  };

  state.keptImportantTopics.forEach((t) =>
    createActiveChip(t, "chip-important", "🔒 ", "keptImportantTopics")
  );
  state.keptNormalTopics.forEach((t) =>
    createActiveChip(t, "chip-normal", "", "keptNormalTopics")
  );
  state.addedCoverTopics.forEach((t) =>
    createActiveChip(t, "chip-cover", "🌿 ", "addedCoverTopics")
  );

  const totalActive = getAllActiveTopics().length;
  $("finalTopicCount").textContent = `${totalActive} 个保留`;

  if (state.removedTopics.length > 0) {
    removedBox.hidden = false;
    state.removedTopics.forEach((item, idx) => {
      const span = document.createElement("span");
      span.className = "chip chip-removed";
      span.title = `剔除原因：${item.reason}（点击可恢复保留）`;
      span.innerHTML = `#${escapeHtml(item.topic)} <small>+恢复</small>`;
      span.addEventListener("click", () => {
        state.removedTopics.splice(idx, 1);
        if (!getAllActiveTopics().includes(item.topic)) {
          state.keptNormalTopics.push(item.topic);
        }
        renderTopicChips();
        updateFinalCountersAndDiagnose();
      });
      removedWrap.appendChild(span);
    });
  } else {
    removedBox.hidden = true;
  }
}

// Run Copy & Topic Optimization
async function runCopyRewrite() {
  const rawTitle = $("rawTitle").value;
  const rawContent = $("rawContent").value;
  const rawTopics = $("rawTopics").value;

  if (!rawTitle.trim() && !rawContent.trim() && !rawTopics.trim()) {
    if (state.images.length > 0) {
      // Only images uploaded, re-roll image stealth
      await reprocessActiveImage(true);
      return;
    }
    showToast("请先输入原始文案/话题，或点击顶部「载入高危测试样本」");
    return;
  }

  const btn = $("btnRunAll");
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 正在隐晦化改写与去敏检测...";

  try {
    const res = await apiJson("/api/rewrite", {
      method: "POST",
      body: JSON.stringify({
        title: rawTitle,
        content: rawContent,
        topics: rawTopics,
        length_mode: $("lengthMode").value,
        max_topics: Number($("maxTopics").value),
        auto_fill_cover: $("autoFillCover").checked,
      }),
    });

    // Backfill auto-split fields if user pasted everything together
    if (!$("rawTitle").value.trim() && res.parsed_input.title) {
      $("rawTitle").value = res.parsed_input.title;
    }
    if (!$("rawTopics").value.trim() && res.parsed_input.topics.length) {
      $("rawTopics").value = res.parsed_input.topics.map((t) => `#${t}`).join(" ");
    }
    updateRawCounters();

    $("engineBadge").textContent =
      res.engine_used === "local_hybrid"
        ? "本地深度语义隐晦引擎"
        : `大模型引擎: ${res.engine_used}`;

    renderBeforeScore(res.before_diagnosis);

    const topOpt = res.topic_optimization;
    state.keptImportantTopics = topOpt.kept_important || [];
    state.keptNormalTopics = topOpt.kept_normal || [];
    state.addedCoverTopics = topOpt.added_cover || [];
    state.removedTopics = topOpt.removed || [];
    renderTopicChips();

    state.variants = res.variants || [];
    state.activeVariantIdx = 0;
    renderVariants();
    applyActiveVariantToEditor();

    if (res.llm_error) {
      showToast(`大模型接口调用异常，已自动切换本地隐晦引擎兜底`);
    } else {
      showToast("✨ 已生成 3 套隐晦文案与精简话题！");
    }
  } catch (err) {
    showToast(`改写失败: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

// Image Upload & Interactive OCR / Hand-Drawn Masking
async function uploadFiles(fileList) {
  if (!fileList || !fileList.length) return;
  const remaining = 8 - state.images.length;
  if (remaining <= 0) {
    showToast("单篇图文最多支持 8 张图片");
    return;
  }

  const fd = new FormData();
  Array.from(fileList)
    .slice(0, remaining)
    .forEach((f) => fd.append("files", f));
  fd.append("anti_dup_strength", $("antiDupSelect").value);
  fd.append("filter_preset", $("filterPresetSelect").value);
  fd.append("mask_style", $("maskStyleSelect").value);
  fd.append("sticker_text", $("stickerTextInput").value || "✨");

  showToast("⏳ 正在执行 Vision OCR 敏感文字识别与防重破指纹...");
  try {
    const res = await fetch("/api/images/upload", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error(data.error || "图片处理失败");

    const prevLen = state.images.length;
    state.images.push(...data.images);
    state.activeImageIdx = prevLen;
    renderImageStudio();
    const totalSens = data.images.reduce((acc, im) => acc + (im.scan.sensitive_count || 0), 0);
    showToast(
      totalSens > 0
        ? `✅ 已处理 ${data.images.length} 张图，自动遮挡 ${totalSens} 处敏感文字/标识`
        : `✅ 已处理 ${data.images.length} 张图，MD5/pHash 指纹与 EXIF 已焕新`
    );
  } catch (err) {
    showToast(`图片上传失败: ${err.message}`);
  }
}

async function importImageUrls(urls) {
  if (!urls || !urls.length) return;
  showToast(`⏳ 正在拉取并防封处理 ${urls.length} 张平台原图...`);
  try {
    const data = await apiJson("/api/images/import-urls", {
      method: "POST",
      body: JSON.stringify({
        urls,
        anti_dup_strength: $("antiDupSelect").value,
        filter_preset: $("filterPresetSelect").value,
        mask_style: $("maskStyleSelect").value,
        sticker_text: $("stickerTextInput").value || "✨",
      }),
    });
    state.images = data.images || [];
    state.activeImageIdx = 0;
    renderImageStudio();
  } catch (err) {
    showToast(`导入平台原图失败: ${err.message}`);
  }
}

async function reprocessActiveImage(newSeed = false) {
  const img = state.images[state.activeImageIdx];
  if (!img) return;

  // 若当前选中的是生成的文字卡片，点“换组图像指纹”直接重新随机渲染一张新指纹卡片
  if (img.params && img.params.is_generated_card) {
    await generateTextCardImage(true);
    return;
  }

  try {
    const data = await apiJson("/api/images/reprocess", {
      method: "POST",
      body: JSON.stringify({
        image_id: img.image_id,
        boxes: img.scan.boxes,
        anti_dup_strength: $("antiDupSelect").value,
        filter_preset: $("filterPresetSelect").value,
        mask_style: $("maskStyleSelect").value,
        sticker_text: $("stickerTextInput").value || "✨",
        seed: newSeed ? null : img.process.seed,
      }),
    });
    state.images[state.activeImageIdx] = data.image;
    renderImageStudio();
  } catch (err) {
    showToast(`重绘失败: ${err.message}`);
  }
}

async function generateTextCardImage(replaceActive = false) {
  let title = $("finalTitle").value.trim() || $("rawTitle").value.trim();
  let content = $("finalContent").value.trim() || $("rawContent").value.trim();

  if (!title && !content) {
    showToast("请先输入文案并点击「一键生成隐晦文案」，再生成文字卡片图");
    return;
  }

  const cardStyle = $("cardStyleSelect").value;
  let sourceImageId = "";
  if (cardStyle === "polaroid_collage") {
    const firstPhoto = state.images.find((im) => !(im.params && im.params.is_generated_card)) || state.images[state.activeImageIdx];
    if (!firstPhoto) {
      showToast("「拍立得手记重塑」需要先上传或从素材库导入 1 张实拍图");
      return;
    }
    sourceImageId = firstPhoto.image_id;
  }

  const btn = $("btnGenerateCard");
  const origTxt = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 生成中...";

  try {
    const data = await apiJson("/api/images/generate-card", {
      method: "POST",
      body: JSON.stringify({
        title,
        content,
        card_style: cardStyle,
        source_image_id: sourceImageId,
      }),
    });

    if (replaceActive && state.images[state.activeImageIdx]) {
      state.images[state.activeImageIdx] = data.image;
    } else {
      if (state.images.length >= 8) {
        state.images[state.activeImageIdx] = data.image;
      } else {
        state.images.push(data.image);
        state.activeImageIdx = state.images.length - 1;
      }
    }
    state.viewMode = "processed";
    $("tabViewProcessed").classList.add("active");
    $("tabViewBoxes").classList.remove("active");
    renderImageStudio();
    showToast("✨ 已生成小红书高存活中文卡片配图（清晰无乱码 · 全新独立指纹）");
  } catch (err) {
    showToast(`生成文字卡失败: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = origTxt;
  }
}

function renderImageStudio() {
  $("imgCountBadge").textContent = `${state.images.length} / 8 张`;
  const strip = $("thumbStrip");
  strip.innerHTML = "";

  if (!state.images.length) {
    strip.hidden = true;
    $("emptyImagePlaceholder").hidden = false;
    $("processedPreviewWrap").hidden = true;
    $("boxEditorWrap").hidden = true;
    $("ocrChipsWrap").hidden = true;
    $("hashMetricsBox").hidden = true;
    $("btnRerollSeed").disabled = true;
    return;
  }

  $("btnRerollSeed").disabled = false;
  strip.hidden = false;
  if (state.activeImageIdx >= state.images.length) {
    state.activeImageIdx = state.images.length - 1;
  }

  state.images.forEach((im, idx) => {
    const item = document.createElement("div");
    item.className = `thumb-item ${idx === state.activeImageIdx ? "active" : ""}`;
    item.innerHTML = `
      <img src="${im.processed_url}" alt="thumb" />
      <button class="thumb-del" type="button" title="移除图片">✕</button>
    `;
    item.addEventListener("click", (e) => {
      if (e.target.classList.contains("thumb-del")) {
        e.stopPropagation();
        state.images.splice(idx, 1);
        renderImageStudio();
        return;
      }
      state.activeImageIdx = idx;
      renderImageStudio();
    });
    strip.appendChild(item);
  });

  const active = state.images[state.activeImageIdx];
  $("emptyImagePlaceholder").hidden = true;

  if (state.viewMode === "processed") {
    $("processedPreviewWrap").hidden = false;
    $("boxEditorWrap").hidden = true;
    $("processedImgEl").src = active.processed_url;
  } else {
    $("processedPreviewWrap").hidden = true;
    $("boxEditorWrap").hidden = false;
    const origImg = $("origImgEl");
    origImg.onload = () => renderOverlayRects(active);
    origImg.src = active.orig_url;
    if (origImg.complete) {
      renderOverlayRects(active);
    }
  }

  // Render OCR & Custom Box Chips
  const boxes = active.scan.boxes || [];
  const chipsWrap = $("ocrChipsWrap");
  const chipsEl = $("ocrBoxChips");
  chipsEl.innerHTML = "";
  chipsWrap.hidden = false;

  if (!boxes.length) {
    chipsEl.innerHTML = `<span class="char-count">画面未检出明显印刷文字（可切换到「原图 OCR 框选」鼠标拖拽手绘遮挡）</span>`;
  } else {
    boxes.forEach((b) => {
      const chip = document.createElement("span");
      chip.className = `chip ${b.enabled ? "chip-ocr-on" : "chip-ocr-off"}`;
      chip.title = `${b.reason}（点击切换遮挡开关）`;
      chip.textContent = `${b.enabled ? "🙈 " : "👁️ "}${b.text.slice(0, 16)}`;
      chip.addEventListener("click", async () => {
        b.enabled = !b.enabled;
        await reprocessActiveImage(false);
      });
      chipsEl.appendChild(chip);
    });
  }

  // Render Hash & Anti-Duplicate Metrics
  const p = active.process;
  $("hashMetricsBox").hidden = false;
  $("md5CompareText").textContent = `${p.before_md5.slice(0, 10)}… ➜ ${p.after_md5.slice(0, 10)}…`;
  $("hammingDistText").textContent = `${p.hamming_distance} bits (dHash 已变异防查重)`;
  const kb = (p.size_bytes / 1024).toFixed(1);
  $("imgSizeSpecText").textContent = `${p.width}×${p.height} · ${kb} KB (<3MB 合规 · EXIF已净空)`;
}

function renderOverlayRects(activeImg) {
  const layer = $("overlayBoxesLayer");
  layer.innerHTML = "";
  const boxes = activeImg.scan.boxes || [];
  boxes.forEach((b) => {
    const div = document.createElement("div");
    div.className = `ocr-rect ${b.enabled ? "enabled" : ""}`;
    div.style.left = `${b.x * 100}%`;
    div.style.top = `${b.y * 100}%`;
    div.style.width = `${b.w * 100}%`;
    div.style.height = `${b.h * 100}%`;
    div.title = `${b.text} — 点击${b.enabled ? "取消" : "启用"}遮挡`;
    div.addEventListener("click", async (e) => {
      e.stopPropagation();
      b.enabled = !b.enabled;
      renderOverlayRects(activeImg);
      await reprocessActiveImage(false);
    });
    layer.appendChild(div);
  });
}

// Mouse Drag to Draw Custom Occlusion Box on Original Image
function initCustomBoxDrawing() {
  const container = $("boxCanvasContainer");
  let isDrawing = false;
  let startX = 0;
  let startY = 0;
  let tempDiv = null;

  container.addEventListener("mousedown", (e) => {
    if (e.target.classList.contains("ocr-rect")) return;
    const active = state.images[state.activeImageIdx];
    if (!active) return;

    const rect = container.getBoundingClientRect();
    isDrawing = true;
    startX = (e.clientX - rect.left) / rect.width;
    startY = (e.clientY - rect.top) / rect.height;

    tempDiv = document.createElement("div");
    tempDiv.className = "ocr-rect-drawing";
    $("overlayBoxesLayer").appendChild(tempDiv);
  });

  window.addEventListener("mousemove", (e) => {
    if (!isDrawing || !tempDiv) return;
    const rect = container.getBoundingClientRect();
    const curX = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const curY = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    const x = Math.min(startX, curX);
    const y = Math.min(startY, curY);
    const w = Math.abs(curX - startX);
    const h = Math.abs(curY - startY);

    tempDiv.style.left = `${x * 100}%`;
    tempDiv.style.top = `${y * 100}%`;
    tempDiv.style.width = `${w * 100}%`;
    tempDiv.style.height = `${h * 100}%`;
  });

  window.addEventListener("mouseup", async (e) => {
    if (!isDrawing) return;
    isDrawing = false;
    if (tempDiv) {
      tempDiv.remove();
      tempDiv = null;
    }
    const active = state.images[state.activeImageIdx];
    if (!active) return;

    const rect = container.getBoundingClientRect();
    const curX = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const curY = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    const x = Math.min(startX, curX);
    const y = Math.min(startY, curY);
    const w = Math.abs(curX - startX);
    const h = Math.abs(curY - startY);

    if (w < 0.015 || h < 0.015) return; // ignore tiny accidental clicks

    active.scan.boxes.push({
      id: `custom_${Date.now()}`,
      text: "[手绘遮挡区]",
      kind: "custom",
      confidence: 1.0,
      x,
      y,
      w,
      h,
      is_sensitive: true,
      enabled: true,
      reason: "用户手绘框选遮挡区",
    });

    await reprocessActiveImage(false);
    showToast("✅ 已添加手绘遮挡区域并更新防封图");
  });
}

// Settings & Platform Groups Loading
async function loadAppSettings() {
  try {
    const data = await apiJson("/api/settings");
    state.settings = data.settings;
    renderProtectedPreview();
  } catch (_) {}
}

function renderProtectedPreview() {
  const wrap = $("protectedPreviewTags");
  wrap.innerHTML = "";
  const kws = (state.settings && state.settings.protected_topic_keywords) || [];
  kws.forEach((k) => {
    const s = document.createElement("span");
    s.textContent = k;
    wrap.appendChild(s);
  });
}

async function refreshPlatformGroups() {
  const pill = $("platformStatusPill");
  const textEl = $("platformStatusText");
  try {
    const res = await apiJson("/api/platform/groups");
    state.platformGroups = res.groups || [];
    pill.className = "status-pill status-ok";
    textEl.textContent = `平台已连接 (${res.username} · ${state.platformGroups.length}个分组)`;

    const sel1 = $("platformGroupSelect");
    const sel2 = $("importGroupFilter");
    const sel3 = $("auditTargetGroupSelect");
    const prevVal = sel1.value;
    const prevAuditVal = sel3 ? sel3.value : "";
    sel1.innerHTML = `<option value="">不指定分组（默认全部）</option>`;
    sel2.innerHTML = `<option value="-1">全部分组</option>`;
    if (sel3) sel3.innerHTML = `<option value="">保持原素材分组</option>`;

    state.platformGroups.forEach((g) => {
      const opt1 = document.createElement("option");
      opt1.value = g.id;
      opt1.textContent = g.name;
      sel1.appendChild(opt1);

      const opt2 = document.createElement("option");
      opt2.value = g.id;
      opt2.textContent = g.name;
      sel2.appendChild(opt2);

      if (sel3) {
        const opt3 = document.createElement("option");
        opt3.value = g.id;
        opt3.textContent = g.name;
        sel3.appendChild(opt3);
      }
    });
    if (prevVal) sel1.value = prevVal;
    if (sel3 && prevAuditVal) sel3.value = prevAuditVal;
  } catch (err) {
    pill.className = "status-pill status-err";
    textEl.textContent = "平台暂未连通（本地功能正常可用）";
  }
}

// Import Materials Modal
async function loadPlatformMaterials() {
  const container = $("materialListContainer");
  container.innerHTML = `<div class="empty-hint">⏳ 正在从 47.76.171.125 拉取图文素材...</div>`;
  try {
    const grp = $("importGroupFilter").value;
    const kw = encodeURIComponent($("importKeywordInput").value.trim());
    const data = await apiJson(`/api/platform/materials?material_group=${grp}&keyword=${kw}&limit=48`);
    const items = data.materials || [];
    if (!items.length) {
      container.innerHTML = `<div class="empty-hint">当前筛选条件下暂无图文素材</div>`;
      return;
    }

    container.innerHTML = "";
    items.forEach((m) => {
      const card = document.createElement("div");
      card.className = "mat-card";
      const cover = (m.urls && m.urls[0]) || "";
      const topicsText = (m.topics || []).map((t) => `#${t}`).join(" ");
      card.innerHTML = `
        <div class="mat-card-top">
          ${cover ? `<img class="mat-thumb" src="${escapeHtml(cover)}" alt="cover" />` : `<div class="mat-thumb"></div>`}
          <div class="mat-info">
            <span class="mat-group-tag">${escapeHtml(m.material_group_name || "未分组")} · ${m.urls.length}图</span>
            <div class="mat-title" title="${escapeHtml(m.title)}">${escapeHtml(m.title)}</div>
            <div class="mat-desc" title="${escapeHtml(m.content)}">${escapeHtml(m.content)}</div>
          </div>
        </div>
        <div class="mat-topics" title="${escapeHtml(topicsText)}">${escapeHtml(topicsText || "无话题")}</div>
        <button class="btn btn-sm btn-outline btn-block" type="button">✨ 导入工作台一键隐晦优化</button>
      `;
      card.querySelector("button").addEventListener("click", async () => {
        $("importModal").hidden = true;
        $("rawTitle").value = m.title || "";
        $("rawContent").value = m.content || "";
        $("rawTopics").value = topicsText;
        if (m.material_group) {
          $("platformGroupSelect").value = String(m.material_group);
        }
        updateRawCounters();
        await Promise.all([
          runCopyRewrite(),
          m.urls && m.urls.length ? importImageUrls(m.urls) : Promise.resolve(),
        ]);
      });
      container.appendChild(card);
    });
  } catch (err) {
    container.innerHTML = `<div class="empty-hint">拉取失败: ${escapeHtml(err.message)}</div>`;
  }
}

// Audit Published Notes (Deleted & High-Risk Detection + Batch Reimport)
function getFilteredAuditItems() {
  const mode = $("auditFilterMode").value;
  return state.auditItems.filter((it) => {
    if (mode === "deleted") return it.deleted_count > 0;
    if (mode === "high_risk") return it.risk_score >= 20 || (it.ocr_sensitive_hits && it.ocr_sensitive_hits.length > 0);
    if (mode === "flagged") return it.needs_optimize;
    return true;
  });
}

function updateAuditSelectionUI() {
  const visible = getFilteredAuditItems();
  const selectedInVisible = visible.filter((it) => state.auditSelectedKeys.has(it.audit_key));
  $("auditSelectedCountText").textContent = `全选当前列表 (已选 ${state.auditSelectedKeys.size} 条)`;
  $("auditSelectAll").checked = visible.length > 0 && selectedInVisible.length === visible.length;
}

async function runReleaseAudit() {
  const container = $("auditListContainer");
  const btn = $("btnRunAudit");
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 正在访问小红书链接巡检...";
  $("auditBatchResultBox").hidden = true;
  container.innerHTML = `<div class="empty-hint">⏳ 正在拉取「作品发布」记录并并发检测小红书笔记链接存活状态与原图 OCR 风控，请稍候（约 4~8 秒）...</div>`;

  try {
    const scanCount = Number($("auditScanCount").value || 80);
    const checkOcr = $("auditCheckOcr").checked;
    const data = await apiJson("/api/platform/audit-releases", {
      method: "POST",
      body: JSON.stringify({ scan_count: scanCount, check_ocr: checkOcr }),
    });

    state.auditItems = data.items || [];
    state.auditSelectedKeys = new Set(
      state.auditItems.filter((it) => it.needs_optimize && it.urls && it.urls.length > 0).map((it) => it.audit_key)
    );

    const s = data.summary;
    const sumBar = $("auditSummaryBar");
    sumBar.hidden = false;
    sumBar.innerHTML = `
      <span>📋 扫描发布任务：<strong>${s.scanned_releases}</strong> 条</span>
      <span>🔗 探测小红书链接：<strong>${s.checked_links}</strong> 条</span>
      <span style="color:#dc2626">❌ 已被小红书删除：<strong>${s.deleted_links}</strong> 篇</span>
      <span style="color:#059669">✅ 正常存活：<strong>${s.alive_links}</strong> 篇</span>
      <span style="color:#d97706">🚨 检出需优化重导素材：<strong>${s.flagged_materials}</strong> / ${s.unique_materials} 组</span>
    `;
    $("auditBatchBar").hidden = false;
    renderAuditList();
  } catch (err) {
    container.innerHTML = `<div class="empty-hint">巡检失败: ${escapeHtml(err.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

function renderAuditList() {
  const container = $("auditListContainer");
  const list = getFilteredAuditItems();
  updateAuditSelectionUI();

  if (!list.length) {
    container.innerHTML = `<div class="empty-hint">当前筛选条件下没有记录（可切换上方筛选下拉框查看全部）</div>`;
    return;
  }

  container.innerHTML = "";
  list.forEach((it) => {
    const row = document.createElement("div");
    row.className = `audit-row-card ${it.deleted_count > 0 ? "is-deleted" : ""}`;
    const cover = (it.urls && it.urls[0]) || "";
    const topicsStr = (it.topics || []).map((t) => `#${t}`).join(" ");
    const checked = state.auditSelectedKeys.has(it.audit_key);

    const statusBadge =
      it.deleted_count > 0
        ? `<span class="badge-pill badge-del">❌ 已被小红书删除 (${it.deleted_count}/${it.total_publishes}篇)</span>`
        : it.alive_count > 0
        ? `<span class="badge-pill badge-alive">✅ 链接存活 (${it.alive_count}/${it.total_publishes}篇)</span>`
        : `<span class="badge-pill badge-grp">${escapeHtml(it.records[0]?.state_label || "未生成链接")}</span>`;

    const riskBadge =
      it.risk_score >= 20
        ? `<span class="badge-pill badge-warn">⚠️ 文案/话题风控 ${it.risk_score} 分</span>`
        : `<span class="badge-pill badge-grp">文案风控 ${it.risk_score} 分</span>`;

    const ocrBadge =
      it.ocr_sensitive_hits && it.ocr_sensitive_hits.length
        ? `<span class="badge-pill badge-del">🖼️ 原图敏感字: ${escapeHtml(it.ocr_sensitive_hits.slice(0, 2).join(" / "))}</span>`
        : "";

    const linksHtml = (it.records || [])
      .filter((r) => r.zpurl)
      .slice(0, 4)
      .map((r, i) => {
        const isDel = r.note_state === "deleted";
        const tag = isDel ? "已删" : r.note_state === "alive" ? "存活" : "查看";
        return `<a class="xhs-link-pill ${isDel ? "deleted" : ""}" href="${escapeHtml(r.zpurl)}" target="_blank" rel="noopener" title="${escapeHtml(r.detail)}">🔗 笔记链接${i + 1} (${tag}) ↗</a>`;
      })
      .join("");

    row.innerHTML = `
      <div style="padding-top:4px">
        <input type="checkbox" class="audit-item-cb" ${checked ? "checked" : ""} ${!it.urls.length ? "disabled" : ""} />
      </div>
      ${cover ? `<img class="audit-thumb" src="${escapeHtml(cover)}" alt="cover" />` : `<div class="audit-thumb"></div>`}
      <div>
        <div class="audit-badges">
          ${statusBadge}
          ${riskBadge}
          ${ocrBadge}
          <span class="badge-pill badge-grp">分组: ${escapeHtml(it.material_group_name)} · ${it.urls.length}图</span>
        </div>
        <div class="mat-title">${escapeHtml(it.title || "(无标题)")}</div>
        <div class="mat-desc">${escapeHtml(it.content || "(无正文)")}</div>
        <div class="mat-topics" style="margin-top:3px">${escapeHtml(topicsStr || "（发布记录未带话题）")}</div>
        <div style="font-size:11.5px;color:#b45309;margin-top:3px">📌 诊断：${escapeHtml(it.flag_summary)}</div>
        <div class="audit-links-row">${linksHtml}</div>
      </div>
      <div class="audit-row-actions">
        <button class="btn btn-sm btn-outline btn-load-single" type="button">✨ 载入工作台精修</button>
        <button class="btn btn-sm btn-primary btn-auto-single" type="button" ${!it.urls.length ? "disabled" : ""}>🚀 自动优化并重导</button>
      </div>
    `;

    row.querySelector(".audit-item-cb").addEventListener("change", (e) => {
      if (e.target.checked) state.auditSelectedKeys.add(it.audit_key);
      else state.auditSelectedKeys.delete(it.audit_key);
      updateAuditSelectionUI();
    });

    row.querySelector(".btn-load-single").addEventListener("click", async () => {
      $("auditModal").hidden = true;
      $("rawTitle").value = it.title || "";
      $("rawContent").value = it.content || "";
      $("rawTopics").value = topicsStr;
      if (it.material_group) {
        $("platformGroupSelect").value = String(it.material_group);
      }
      $("publishRemark").value = "被删高危优化版";
      updateRawCounters();
      await Promise.all([
        runCopyRewrite(),
        it.urls && it.urls.length ? importImageUrls(it.urls) : Promise.resolve(),
      ]);
    });

    row.querySelector(".btn-auto-single").addEventListener("click", async () => {
      await executeBatchReimport([it]);
    });

    container.appendChild(row);
  });
}

async function executeBatchReimport(itemsToProcess) {
  if (!itemsToProcess || !itemsToProcess.length) {
    showToast("请先勾选需要优化重新导入的素材");
    return;
  }

  const btn = $("btnBatchReimport");
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = `⏳ 正在自动洗稿洗图并重导 (${itemsToProcess.length}条)...`;

  const resBox = $("auditBatchResultBox");
  resBox.hidden = false;
  resBox.innerHTML = `⏳ 正在执行全自动流水线（文案隐晦改写 ➜ 话题保核删危 ➜ Vision OCR 原图打码 & 强力破指纹 ➜ 上传阿里云 OSS & 写入素材列表），共 ${itemsToProcess.length} 条...`;

  try {
    const batchRemark = ($("auditRemarkInput") && $("auditRemarkInput").value.trim()) || "被删优化重导";
    const imageMode = ($("auditImageModeSelect") && $("auditImageModeSelect").value) || "text_card";
    const res = await apiJson("/api/platform/batch-reimport", {
      method: "POST",
      body: JSON.stringify({
        items: itemsToProcess,
        material_group: $("auditTargetGroupSelect").value || null,
        remark_prefix: batchRemark,
        length_mode: $("lengthMode").value,
        max_topics: Number($("maxTopics").value),
        mask_style: $("maskStyleSelect").value,
        image_mode: imageMode,
      }),
    });

    const lines = (res.results || []).map((r) => {
      if (!r.ok) {
        return `<div style="color:#b91c1c">❌ 「${escapeHtml(r.orig_title)}」失败：${escapeHtml(r.error)}</div>`;
      }
      const tags = (r.new_topics || []).map((t) => `#${t}`).join(" ");
      return `<div>✅ 原「${escapeHtml(r.orig_title)}」 ➜ 新标题：<strong>${escapeHtml(r.new_title)}</strong> ｜ 保留话题：${escapeHtml(tags)} ｜ 刷新 ${r.image_count} 张防封图（自动遮挡 ${r.masked_boxes} 处敏感字）</div>`;
    });

    resBox.innerHTML = `
      <div style="font-weight:700;margin-bottom:6px">
        🎉 批量优化重导完成：成功 ${res.succeeded} / ${res.total} 条！已写入 <a href="http://47.76.171.125/video-resources/material-list" target="_blank" rel="noopener">47.76.171.125 素材列表 ↗</a>
      </div>
      ${lines.join("")}
    `;
    showToast(`🚀 已成功优化并重新导入 ${res.succeeded} 条素材至平台素材列表！`);
  } catch (err) {
    resBox.innerHTML = `<div style="color:#b91c1c">❌ 批量重导异常：${escapeHtml(err.message)}</div>`;
    showToast(`批量重导失败: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

// Publish to 47.76.171.125 or Download ZIP
async function downloadZipBundle() {
  const title = $("finalTitle").value.trim();
  const content = $("finalContent").value.trim();
  if (!title && !content && !state.images.length) {
    showToast("当前没有可导出的文案或图片");
    return;
  }

  try {
    const res = await fetch("/api/export/zip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title,
        content,
        topics: getAllActiveTopics(),
        image_ids: state.images.map((im) => im.image_id),
      }),
    });
    if (!res.ok) throw new Error("打包失败");
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `小红书隐晦素材_${Date.now()}.zip`;
    a.click();
    URL.revokeObjectURL(url);
    showToast("📦 已开始下载图文压缩包");
  } catch (err) {
    showToast(`导出失败: ${err.message}`);
  }
}

async function publishToPlatform() {
  const title = $("finalTitle").value.trim();
  const content = $("finalContent").value.trim();
  const topics = getAllActiveTopics();
  const banner = $("publishResultBanner");
  banner.hidden = true;

  if (!title) return showToast("请先生成或填写采用标题");
  if (title.length > 20) return showToast(`标题超过平台 20 字上限（当前 ${title.length} 字）`);
  if (!content) return showToast("请先生成或填写采用正文");
  if (content.length > 500) return showToast(`正文超过平台 500 字上限（当前 ${content.length} 字）`);
  if (!state.images.length) return showToast("上传至平台素材库至少需要 1 张图片");

  const btn = $("btnPublishPlatform");
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 正在直传 OSS 并写入素材库...";

  try {
    const res = await apiJson("/api/platform/publish", {
      method: "POST",
      body: JSON.stringify({
        title,
        content,
        topics,
        image_ids: state.images.map((im) => im.image_id),
        material_group: $("platformGroupSelect").value || null,
        remark: $("publishRemark").value.trim(),
        hs_state: "0",
      }),
    });
    banner.hidden = false;
    banner.className = "result-banner ok";
    banner.textContent = `✅ 已成功上传至 47.76.171.125 素材库！（共上传 ${res.oss_urls.length} 张新指纹图片，可直接前往「作品发布」批量选用）`;
    showToast("🚀 素材已成功写入 47.76.171.125 素材列表！");
  } catch (err) {
    banner.hidden = false;
    banner.className = "result-banner err";
    banner.textContent = `❌ 上传失败：${err.message}`;
    showToast(`上传失败: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

// Event Bindings
document.addEventListener("DOMContentLoaded", async () => {
  await loadAppSettings();
  refreshPlatformGroups();
  initCustomBoxDrawing();

  $("rawTitle").addEventListener("input", updateRawCounters);
  $("rawContent").addEventListener("input", updateRawCounters);
  $("finalTitle").addEventListener("input", updateFinalCountersAndDiagnose);
  $("finalContent").addEventListener("input", updateFinalCountersAndDiagnose);

  // Sample Loader
  $("btnLoadSample").addEventListener("click", async () => {
    $("rawTitle").value = "翻出以前的照片 玻尿酸填充后差别大到不敢相信";
    $("rawContent").value =
      "去重庆铜雀台找院长面诊打了2支媄珀润玻尿酸做鼻基底填充，面中扁平凹陷问题彻底解决了！不青不肿零恢复期，简直换头，想知道价格多少钱的私信我～";
    $("rawTopics").value =
      "#重庆铜雀台 #媄珀润 #MF骨相高光支架 #玻尿酸 #面部微调 #鼻基底填充 #重庆整形医院 #自拍";
    updateRawCounters();
    await runCopyRewrite();
  });

  $("btnClearAll").addEventListener("click", () => {
    $("rawTitle").value = "";
    $("rawContent").value = "";
    $("rawTopics").value = "";
    $("finalTitle").value = "";
    $("finalContent").value = "";
    state.variants = [];
    state.keptImportantTopics = [];
    state.keptNormalTopics = [];
    state.addedCoverTopics = [];
    state.removedTopics = [];
    state.images = [];
    updateRawCounters();
    updateFinalCountersAndDiagnose();
    renderVariants();
    renderTopicChips();
    renderImageStudio();
  });

  $("btnRunAll").addEventListener("click", async () => {
    await runCopyRewrite();
    if (state.images.length > 0) {
      await reprocessActiveImage(true);
    }
  });

  // Add custom topic
  $("btnAddCustomTopic").addEventListener("click", () => {
    const val = $("customTopicInput").value.trim().replace(/^#+/, "");
    if (!val) return;
    if (!getAllActiveTopics().includes(val)) {
      state.keptNormalTopics.push(val);
      renderTopicChips();
      updateFinalCountersAndDiagnose();
    }
    $("customTopicInput").value = "";
  });
  $("customTopicInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("btnAddCustomTopic").click();
    }
  });

  // Copy buttons
  $("btnCopyTitle").addEventListener("click", () => {
    navigator.clipboard.writeText($("finalTitle").value.trim());
    showToast("已复制标题");
  });
  $("btnCopyBodyTopics").addEventListener("click", () => {
    const tags = getAllActiveTopics().map((t) => `#${t}`).join(" ");
    navigator.clipboard.writeText(`${$("finalContent").value.trim()}\n${tags}`.trim());
    showToast("已复制正文与话题");
  });
  $("btnCopyFullNote").addEventListener("click", () => {
    const tags = getAllActiveTopics().map((t) => `#${t}`).join(" ");
    const full = `${$("finalTitle").value.trim()}\n\n${$("finalContent").value.trim()}\n${tags}`.trim();
    navigator.clipboard.writeText(full);
    showToast("📋 已复制完整笔记（标题+正文+话题）");
  });

  // Image Dropzone
  const dz = $("dropzone");
  const fi = $("fileInput");
  dz.addEventListener("click", () => fi.click());
  fi.addEventListener("change", () => {
    uploadFiles(fi.files);
    fi.value = "";
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    uploadFiles(e.dataTransfer.files);
  });

  // Image Controls Auto Reprocess
  ["maskStyleSelect", "antiDupSelect", "filterPresetSelect"].forEach((id) => {
    $(id).addEventListener("change", () => reprocessActiveImage(false));
  });
  $("stickerTextInput").addEventListener("change", () => reprocessActiveImage(false));
  $("btnRerollSeed").addEventListener("click", async () => {
    await reprocessActiveImage(true);
    showToast("🔄 已生成全新 MD5 与感知哈希指纹");
  });
  $("btnGenerateCard").addEventListener("click", () => generateTextCardImage(false));

  $("btnClearCustomBoxes").addEventListener("click", async () => {
    const active = state.images[state.activeImageIdx];
    if (!active) return;
    active.scan.boxes = active.scan.boxes.filter((b) => b.kind !== "custom");
    await reprocessActiveImage(false);
  });

  // View Switcher
  $("tabViewProcessed").addEventListener("click", () => {
    state.viewMode = "processed";
    $("tabViewProcessed").classList.add("active");
    $("tabViewBoxes").classList.remove("active");
    renderImageStudio();
  });
  $("tabViewBoxes").addEventListener("click", () => {
    state.viewMode = "boxes";
    $("tabViewBoxes").classList.add("active");
    $("tabViewProcessed").classList.remove("active");
    renderImageStudio();
  });

  // New Group on Platform
  $("btnNewGroup").addEventListener("click", async () => {
    const name = prompt("请输入要在 47.76.171.125 新建的素材分组名称（例如：12.8铜雀台隐晦优化）：");
    if (!name || !name.trim()) return;
    try {
      const res = await apiJson("/api/platform/groups", {
        method: "POST",
        body: JSON.stringify({ name: name.trim() }),
      });
      await refreshPlatformGroups();
      if (res.created && res.created.id) {
        $("platformGroupSelect").value = String(res.created.id);
      }
      showToast(`✅ 已在平台创建分组「${name.trim()}」`);
    } catch (err) {
      showToast(`创建分组失败: ${err.message}`);
    }
  });

  $("btnDownloadZip").addEventListener("click", downloadZipBundle);
  $("btnPublishPlatform").addEventListener("click", publishToPlatform);

  // Audit Modal Events
  $("btnOpenAuditModal").addEventListener("click", () => {
    $("auditModal").hidden = false;
    if (!state.auditItems.length) {
      runReleaseAudit();
    }
  });
  $("btnRunAudit").addEventListener("click", runReleaseAudit);
  $("auditFilterMode").addEventListener("change", renderAuditList);
  $("auditSelectAll").addEventListener("change", (e) => {
    const visible = getFilteredAuditItems();
    visible.forEach((it) => {
      if (!it.urls || !it.urls.length) return;
      if (e.target.checked) state.auditSelectedKeys.add(it.audit_key);
      else state.auditSelectedKeys.delete(it.audit_key);
    });
    renderAuditList();
  });
  if ($("btnAuditNewGroup")) {
    $("btnAuditNewGroup").addEventListener("click", async () => {
      const name = prompt("请输入用于存放「被删/高危优化后素材」的新分组名（例如：12.8被删优化重导）：");
      if (!name || !name.trim()) return;
      try {
        const res = await apiJson("/api/platform/groups", {
          method: "POST",
          body: JSON.stringify({ name: name.trim() }),
        });
        await refreshPlatformGroups();
        if (res.created && res.created.id) {
          $("auditTargetGroupSelect").value = String(res.created.id);
        }
        showToast(`✅ 已创建分组「${name.trim()}」`);
      } catch (err) {
        showToast(`创建分组失败: ${err.message}`);
      }
    });
  }
  $("btnBatchReimport").addEventListener("click", async () => {
    const selected = state.auditItems.filter((it) => state.auditSelectedKeys.has(it.audit_key));
    await executeBatchReimport(selected);
  });

  // Import Modal
  $("btnOpenImportModal").addEventListener("click", () => {
    $("importModal").hidden = false;
    loadPlatformMaterials();
  });
  $("btnRefreshMaterials").addEventListener("click", loadPlatformMaterials);
  $("importGroupFilter").addEventListener("change", loadPlatformMaterials);

  // Settings Modal
  $("btnOpenSettings").addEventListener("click", async () => {
    await loadAppSettings();
    const s = state.settings || {};
    $("cfgProtectedTopics").value = (s.protected_topic_keywords || []).join(", ");
    $("cfgBlacklistTopics").value = (s.blacklist_topics || []).join(", ");
    $("cfgOcrKeywords").value = (s.image_sensitive_keywords || []).join(", ");
    $("cfgLlmBase").value = (s.llm && s.llm.api_base) || "https://api.deepseek.com/v1";
    $("cfgLlmModel").value = (s.llm && s.llm.model) || "deepseek-chat";
    $("cfgLlmKey").value = (s.llm && s.llm.api_key) || "";
    $("cfgPlatBase").value = (s.platform && s.platform.api_base) || "http://47.76.171.125:9001";
    $("cfgPlatUser").value = (s.platform && s.platform.username) || "777";
    $("cfgPlatPass").value = (s.platform && s.platform.password) || "123456";
    $("settingsModal").hidden = false;
  });

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.preset;
      if (p === "deepseek") {
        $("cfgLlmBase").value = "https://api.deepseek.com/v1";
        $("cfgLlmModel").value = "deepseek-chat";
      } else if (p === "qwen") {
        $("cfgLlmBase").value = "https://dashscope.aliyuncs.com/compatible-mode/v1";
        $("cfgLlmModel").value = "qwen-plus";
      } else if (p === "openai") {
        $("cfgLlmBase").value = "https://api.openai.com/v1";
        $("cfgLlmModel").value = "gpt-4o-mini";
      } else if (p === "gemini") {
        $("cfgLlmBase").value = "https://generativelanguage.googleapis.com/v1beta/openai";
        $("cfgLlmModel").value = "gemini-2.5-flash";
      }
    });
  });

  $("btnSaveSettings").addEventListener("click", async () => {
    const parseList = (v) =>
      v
        .split(/[,，\n;；]+/)
        .map((x) => x.trim().replace(/^#+/, ""))
        .filter(Boolean);

    try {
      const res = await apiJson("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          protected_topic_keywords: parseList($("cfgProtectedTopics").value),
          blacklist_topics: parseList($("cfgBlacklistTopics").value),
          image_sensitive_keywords: parseList($("cfgOcrKeywords").value),
          llm: {
            api_base: $("cfgLlmBase").value.trim(),
            model: $("cfgLlmModel").value.trim(),
            api_key: $("cfgLlmKey").value.trim(),
          },
          platform: {
            api_base: $("cfgPlatBase").value.trim(),
            username: $("cfgPlatUser").value.trim(),
            password: $("cfgPlatPass").value.trim(),
          },
        }),
      });
      state.settings = res.settings;
      renderProtectedPreview();
      $("settingsModal").hidden = true;
      refreshPlatformGroups();
      showToast("✅ 配置已保存");
    } catch (err) {
      showToast(`保存失败: ${err.message}`);
    }
  });

  // Close Modals
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $(btn.dataset.close).hidden = true;
    });
  });
});
