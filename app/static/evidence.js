export function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function renderSourceChips(ids) {
  return (ids || []).map((id) => {
    const label = escapeHtml(id);
    return `<button type="button" class="source-chip" data-source="${label}" aria-label="查看来源 ${label}">${label}</button>`;
  }).join("");
}

export function followEvidenceLink(event) {
  const chip = event.target.closest("button[data-source]");
  if (!chip) return;
  const target = document.getElementById(`msg-${chip.dataset.source}`);
  if (!target) return;
  target.focus({ preventScroll: true });
  target.scrollIntoView({ block: "center" });
}

export function renderMessageBody(message) {
  const label = escapeHtml(message.source_label);
  const url = escapeHtml(message.media_url);
  if (url && message.modality === "audio") {
    return `<audio class="evidence-audio" controls preload="metadata" src="${url}" aria-label="${label} 原始录音"></audio>`;
  }
  if (url && message.modality === "image") {
    return `<a class="evidence-image" href="${url}" target="_blank" rel="noopener">
      <img src="${url}" alt="${label} 上传的图片" loading="lazy" />
      <span>查看原图（新标签页）</span>
    </a>`;
  }
  return `<p class="msg-content">${escapeHtml(message.content)}</p>`;
}

export function renderModelMetrics(payload) {
  if (!payload?.model_calls?.length) return "";
  const calls = payload.model_calls.map(({ elapsed_ms, usage, failed }, index) => {
    const tokens = usage?.total_tokens;
    const result = failed ? "失败" : tokens == null ? "无用量回执" : `${tokens} tokens`;
    return `<li>第 ${index + 1} 次调用 · ${escapeHtml(elapsed_ms)} ms · ${escapeHtml(result)}</li>`;
  }).join("");
  return `<div>本轮整理用时 ${escapeHtml(payload.elapsed_ms)} ms</div><ul>${calls}</ul>`;
}
