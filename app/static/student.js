import { escapeHtml, followEvidenceLink, renderMessageBody, renderModelMetrics, renderSourceChips } from "./evidence.js";
import { startRecording } from "./recording.js";

const STORAGE_CASE_KEY = "campus_support_active_case_id";

const state = {
  students: [],
  activeCase: null,
  selectedSlotId: null,
  pendingRequestKey: null,
  isEditingDraft: false,
  isBusy: false,
  recording: null,
  attachment: null,
  sendStatus: "",
};

const el = {
  studentSelect: document.getElementById("studentSelect"),
  newCaseBtn: document.getElementById("newCaseBtn"),
  refreshBtn: document.getElementById("refreshBtn"),
  stageDraft: document.getElementById("stageDraft"),
  stageSubmitted: document.getElementById("stageSubmitted"),
  stageHandedOff: document.getElementById("stageHandedOff"),
  caseStatusBadge: document.getElementById("caseStatusBadge"),
  caseIdText: document.getElementById("caseIdText"),
  errorBanner: document.getElementById("errorBanner"),
  errorBannerText: document.getElementById("errorBannerText"),
  dismissErrorBtn: document.getElementById("dismissErrorBtn"),
  handoffBanner: document.getElementById("handoffBanner"),
  handoffBannerText: document.getElementById("handoffBannerText"),
  handoffReceiptBadge: document.getElementById("handoffReceiptBadge"),
  modelTag: document.getElementById("modelTag"),
  studentProfileStrip: document.getElementById("studentProfileStrip"),
  messageStream: document.getElementById("messageStream"),
  composerSection: document.getElementById("composerSection"),
  lockedComposerNote: document.getElementById("lockedComposerNote"),
  messageForm: document.getElementById("messageForm"),
  messageInput: document.getElementById("messageInput"),
  sendMessageBtn: document.getElementById("sendMessageBtn"),
  composerHint: document.getElementById("composerHint"),
  recordBtn: document.getElementById("recordBtn"),
  pickImageBtn: document.getElementById("pickImageBtn"),
  imageInput: document.getElementById("imageInput"),
  attachmentPreview: document.getElementById("attachmentPreview"),
  previewMedia: document.getElementById("previewMedia"),
  removeMediaBtn: document.getElementById("removeMediaBtn"),
  draftEmpty: document.getElementById("draftEmpty"),
  draftView: document.getElementById("draftView"),
  toggleEditDraftBtn: document.getElementById("toggleEditDraftBtn"),
  draftEditForm: document.getElementById("draftEditForm"),
  editSummary: document.getElementById("editSummary"),
  editHelpWanted: document.getElementById("editHelpWanted"),
  editLifeImpact: document.getElementById("editLifeImpact"),
  editContactPref: document.getElementById("editContactPref"),
  cancelEditDraftBtn: document.getElementById("cancelEditDraftBtn"),
  saveDraftBtn: document.getElementById("saveDraftBtn"),
  slotCard: document.getElementById("slotCard"),
  availableSlotCount: document.getElementById("availableSlotCount"),
  slotConflictNotice: document.getElementById("slotConflictNotice"),
  slotGrid: document.getElementById("slotGrid"),
  confirmBookingBtn: document.getElementById("confirmBookingBtn"),
  receiptCard: document.getElementById("receiptCard"),
  receiptStatusBadge: document.getElementById("receiptStatusBadge"),
  receiptBody: document.getElementById("receiptBody"),
  studentTraceDetails: document.getElementById("studentTraceDetails"),
  studentTraceList: document.getElementById("studentTraceList"),
};

function formatTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = data.detail;
    const message = typeof detail === "string" ? detail : detail?.message;
    const error = new Error(message || `请求失败 (HTTP ${res.status})`);
    if (res.status === 409 && detail?.code === "slot_conflict") {
      error.slotConflictCase = detail.case;
    }
    throw error;
  }
  return data;
}

function showError(msg) {
  el.errorBannerText.textContent = msg;
  el.errorBanner.classList.remove("hidden");
}

function clearError() {
  el.errorBanner.classList.add("hidden");
  el.errorBannerText.textContent = "";
}

function syncCaseUrl(caseId) {
  if (!caseId) return;
  localStorage.setItem(STORAGE_CASE_KEY, caseId);
  const url = new URL(window.location.href);
  url.searchParams.set("caseId", caseId);
  window.history.replaceState({}, "", url.toString());
}

function renderProgress(c) {
  el.stageDraft.className = "stage-step";
  el.stageSubmitted.className = "stage-step";
  el.stageHandedOff.className = "stage-step";
  document.getElementById("stageBookingLabel").textContent =
    c.status === "BOOKING_PENDING" ? c.status_label : "预约已登记";

  if (c.status === "DRAFTING") {
    el.stageDraft.classList.add("active");
    el.caseStatusBadge.className = "badge badge-draft";
  } else if (c.status === "SUBMITTED" || c.status === "BOOKING_PENDING") {
    el.stageDraft.classList.add("done");
    el.stageSubmitted.classList.add("active");
    el.caseStatusBadge.className = "badge badge-submitted";
  } else if (c.status === "HANDED_OFF") {
    el.stageDraft.classList.add("done");
    el.stageSubmitted.classList.add("done");
    el.stageHandedOff.classList.add("done");
    el.caseStatusBadge.className = "badge badge-handed-off";
  }

  el.caseStatusBadge.textContent = c.status_label;
  el.caseIdText.textContent = c.id;

  if (c.status === "HANDED_OFF" && c.handoff) {
    el.handoffBanner.classList.remove("hidden");
    const notePart = c.handoff.note ? ` · 备注：${c.handoff.note}` : "";
    el.handoffBannerText.textContent = `心理中心 ${c.handoff.staff_name} 已于 ${formatTime(c.handoff.handed_off_at)} 接手你的转介单${notePart}`;
    el.handoffReceiptBadge.textContent = `回执 ${c.handoff.id}`;
  } else {
    el.handoffBanner.classList.add("hidden");
  }
}

function renderProfileAndMessages(c) {
  const s = c.student;
  el.studentProfileStrip.innerHTML = `
    <span><strong>${escapeHtml(s.name)}</strong>（合成资料）</span>
    <span>学号 <span class="mono">${escapeHtml(s.student_no)}</span></span>
    <span>${escapeHtml(s.department)} · ${escapeHtml(s.grade)}</span>
    <span>默认联系：${escapeHtml(s.contact_handle)}</span>
  `;

  if (el.studentSelect.value !== s.id) {
    el.studentSelect.value = s.id;
  }

  if (!c.messages || c.messages.length === 0) {
    el.messageStream.innerHTML = `
      <div class="empty-state">
        <h3>写下你的困扰，我们可以一起梳理</h3>
        <p>你可以说明近期的感受、对生活或学习的影响，以及偏好的联系时间与方式。</p>
      </div>
    `;
  } else {
    el.messageStream.innerHTML = c.messages
      .map((m) => {
        const isStudent = m.role === "student";
        return `
          <article class="msg-item ${isStudent ? "student" : "assistant"}" id="msg-${escapeHtml(m.source_label)}" tabindex="-1">
            <div class="msg-meta">
              <span class="msg-role">
                <span class="badge badge-draft mono">${escapeHtml(m.source_label)}</span>
                <span>${isStudent ? escapeHtml(s.name) : "求助整理助手"}</span>
              </span>
              <span class="mono">${escapeHtml(formatTime(m.created_at))}</span>
            </div>
            ${renderMessageBody(m)}
          </article>
        `;
      })
      .join("");
    el.messageStream.scrollTop = el.messageStream.scrollHeight;
  }

  const locked = c.status !== "DRAFTING";
  el.composerSection.classList.toggle("hidden", locked);
  el.lockedComposerNote.classList.toggle("hidden", !locked || c.status === "BOOKING_PENDING");
}

function renderDraft(c) {
  const draft = c.draft;
  if (!draft) {
    el.draftEmpty.classList.remove("hidden");
    el.draftView.classList.add("hidden");
    el.draftEditForm.classList.add("hidden");
    el.toggleEditDraftBtn.classList.add("hidden");
    return;
  }

  el.draftEmpty.classList.add("hidden");
  const canEdit = c.status === "DRAFTING";
  el.toggleEditDraftBtn.classList.toggle("hidden", !canEdit);
  el.toggleEditDraftBtn.textContent = state.isEditingDraft ? "返回预览" : "编辑草稿";

  if (state.isEditingDraft && canEdit) {
    el.draftView.classList.add("hidden");
    el.draftEditForm.classList.remove("hidden");
    el.editSummary.value = draft.summary || "";
    el.editHelpWanted.value = draft.help_wanted?.value || "";
    el.editLifeImpact.value = draft.life_impact?.value || "";
    el.editContactPref.value = draft.contact_preference?.value || "";
    return;
  }

  el.draftEditForm.classList.add("hidden");
  el.draftView.classList.remove("hidden");

  const fieldDefs = [
    ["help_wanted", "希望获得的帮助"],
    ["life_impact", "困扰对当下生活的影响"],
    ["contact_preference", "联系偏好"],
  ];

  const fieldsHtml = fieldDefs
    .map(([key, title]) => {
      const f = draft[key] || { value: "", status: "needs_confirmation", evidence_ids: [] };
      const statusBadge =
        f.status === "confirmed"
          ? `<span class="badge badge-emerald">有依据</span>`
          : `<span class="badge badge-amber">待确认</span>`;
      const body = f.value
        ? `<p class="draft-field-value">${escapeHtml(f.value)}</p>`
        : `<p class="draft-field-empty">尚未提供充分信息，可继续补充或直接编辑草稿。</p>`;
      return `
        <div class="draft-field">
          <div class="draft-field-head">
            <span class="draft-field-title">${title}</span>
            <div class="draft-field-tags">
              ${renderSourceChips(f.evidence_ids)}
              ${statusBadge}
            </div>
          </div>
          ${body}
        </div>
      `;
    })
    .join("");

  const urgent = draft.urgent_contact_request;
  const urgentHtml = urgent?.requested
    ? `
      <div class="urgent-box">
        <div class="draft-field-head">
          <strong>学生明确表达希望尽快联系</strong>
          <div class="draft-field-tags">${renderSourceChips(urgent.evidence_ids)}</div>
        </div>
        <div>原文摘录：${escapeHtml(urgent.quote || "（已记录尽快联系诉求）")}</div>
      </div>
    `
    : "";

  const pendingList = Array.isArray(draft.pending_confirmations) ? draft.pending_confirmations : [];
  const pendingHtml =
    c.status === "DRAFTING" && pendingList.length > 0
      ? `
        <div class="pending-box">
          <strong>待确认事项</strong>
          <ul>${pendingList.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>
        </div>
      `
      : "";

  el.draftView.innerHTML = `
    <div class="draft-summary">${escapeHtml(draft.summary)}</div>
    ${fieldsHtml}
    ${urgentHtml}
    ${pendingHtml}
  `;
}

function renderSlotsOrReceipts(c) {
  if (c.status === "DRAFTING") {
    el.receiptCard.classList.add("hidden");
    if (!c.draft) {
      el.slotCard.classList.add("hidden");
      return;
    }

    el.slotCard.classList.remove("hidden");
    const recommended = new Set(c.draft.recommended_slot_ids || []);
    const latestUpdate = (c.trace_events || []).findLast((event) =>
      ["booking_conflict", "draft_edited", "draft_validated"].includes(event.event_type)
    );
    const conflict = latestUpdate?.event_type === "booking_conflict" ? latestUpdate : null;
    const slots = [...(c.available_slots || [])];
    if (conflict) {
      slots.sort((a, b) => Number(recommended.has(b.id)) - Number(recommended.has(a.id)));
    }
    el.slotConflictNotice.classList.toggle("hidden", !conflict);
    el.slotConflictNotice.textContent = conflict
      ? `${conflict.summary}。${slots.length ? "请重新选择时段并确认。" : "当前暂无可预约空档。"}`
      : "";
    el.availableSlotCount.textContent = `可选 ${slots.length} 个空档`;

    if (state.selectedSlotId && !slots.some((s) => s.id === state.selectedSlotId)) {
      state.selectedSlotId = null;
      state.pendingRequestKey = null;
    }

    if (slots.length === 0) {
      el.slotGrid.innerHTML = `<div class="empty-state"><p>当前暂无可预约空档。</p></div>`;
      el.confirmBookingBtn.disabled = true;
      el.confirmBookingBtn.textContent = "暂无可预约时段";
      return;
    }

    el.slotGrid.innerHTML = slots
      .map((s) => {
        const isSelected = state.selectedSlotId === s.id;
        const isRec = recommended.has(s.id);
        return `
          <button
            type="button"
            class="slot-card ${isSelected ? "selected" : ""}"
            data-slot-id="${escapeHtml(s.id)}"
            aria-pressed="${isSelected ? "true" : "false"}"
          >
            <div class="slot-top">
              <span class="slot-time">${escapeHtml(s.day_label)} ${escapeHtml(s.start_time)}–${escapeHtml(s.end_time)}</span>
              ${isRec ? `<span class="badge badge-draft">推荐</span>` : ""}
            </div>
            <div class="slot-meta">${escapeHtml(s.date_str)} · ${escapeHtml(s.counselor_name)}</div>
            <div class="slot-meta">${escapeHtml(s.channel)}</div>
          </button>
        `;
      })
      .join("");

    const picked = slots.find((s) => s.id === state.selectedSlotId);
    if (picked) {
      el.confirmBookingBtn.disabled = state.isBusy || Boolean(state.recording || state.attachment);
      el.confirmBookingBtn.textContent = `确认预约 ${picked.day_label} ${picked.start_time}–${picked.end_time} 并提交转介`;
    } else {
      el.confirmBookingBtn.disabled = true;
      el.confirmBookingBtn.textContent = "请先选择一个模拟预约时段";
    }
    return;
  }

  el.slotCard.classList.add("hidden");
  el.receiptCard.classList.remove("hidden");

  if (c.status === "BOOKING_PENDING") {
    const slot = escapeHtml(c.pending_booking.slot_label);
    el.receiptStatusBadge.className = "badge badge-submitted";
    el.receiptStatusBadge.textContent = c.status_label;
    el.receiptBody.innerHTML = `
      <p>已确认时段：${slot}</p>
      <p class="hint-text">系统会继续查询这笔预约。刷新页面后仍可查看进度。</p>
    `;
    return;
  }

  if (c.status === "HANDED_OFF") {
    el.receiptStatusBadge.className = "badge badge-handed-off";
    el.receiptStatusBadge.textContent = "人工已接手";
  } else {
    el.receiptStatusBadge.className = "badge badge-submitted";
    el.receiptStatusBadge.textContent = "已提交，等待人工接手";
  }

  const b = c.booking;
  const h = c.handoff;

  const bookingHtml = b
    ? `
      <dl class="receipt-grid">
        <div class="receipt-item">
          <dt>预约时段</dt>
          <dd class="mono">${escapeHtml(b.slot_label)}</dd>
        </div>
        <div class="receipt-item">
          <dt>初谈老师与方式</dt>
          <dd>${escapeHtml(b.counselor_name)} · ${escapeHtml(b.channel)}</dd>
        </div>
        <div class="receipt-item">
          <dt>预约回执号</dt>
          <dd class="mono">${escapeHtml(b.id)}</dd>
        </div>
        <div class="receipt-item">
          <dt>确认登记时间</dt>
          <dd class="mono">${escapeHtml(formatTime(b.confirmed_at))}</dd>
        </div>
      </dl>
    `
    : `<p class="hint-text">暂无预约记录</p>`;

  const handoffHtml = h
    ? `
      <div class="banner banner-emerald" style="margin-bottom:0">
        <div>
          <p class="banner-title">人工已接手</p>
          <p class="banner-body">
            接手人：<strong>${escapeHtml(h.staff_name)}</strong> · 接手时间：<span class="mono">${escapeHtml(formatTime(h.handed_off_at))}</span>
            ${h.note ? `<br/>工作人员备注：${escapeHtml(h.note)}` : ""}
          </p>
        </div>
        <span class="badge badge-emerald mono">${escapeHtml(h.id)}</span>
      </div>
    `
    : `
      <div class="banner banner-amber" style="margin-bottom:0">
        <div>
          <p class="banner-title">等待心理中心工作人员接手</p>
          <p class="banner-body">你的转介单与预约时段已提交至工作人员待接手列表。工作人员接手后，这里会更新为「人工已接手」。</p>
        </div>
      </div>
    `;

  el.receiptBody.innerHTML = `
    ${bookingHtml}
    <hr class="receipt-divider" />
    ${handoffHtml}
  `;
}

function renderTrace(c) {
  const events = c.trace_events || [];
  el.studentTraceDetails.classList.toggle("hidden", events.length === 0);
  el.studentTraceList.innerHTML = events
    .map(
      (t) => `
        <li class="trace-item">
          <div class="trace-head">
            <span class="trace-type">${escapeHtml(t.event_type)}</span>
            <span class="trace-time">${escapeHtml(formatTime(t.created_at))}</span>
          </div>
          <div>${escapeHtml(t.summary)}</div>
          ${renderModelMetrics(t.payload)}
        </li>
      `
    )
    .join("");
}

function renderAll() {
  if (!state.activeCase) return;
  renderProgress(state.activeCase);
  renderProfileAndMessages(state.activeCase);
  renderComposer();
  renderDraft(state.activeCase);
  renderSlotsOrReceipts(state.activeCase);
  renderTrace(state.activeCase);
}

function renderComposer() {
  const { attachment, isBusy, recording, sendStatus } = state;
  const kind = attachment?.blob.type === "audio/wav" ? "语音" : "图片";
  el.sendMessageBtn.disabled = isBusy || Boolean(recording);
  el.sendMessageBtn.textContent = sendStatus ? "正在整理草稿…" : attachment ? `发送${kind}` : "发送并整理草稿";
  el.recordBtn.disabled = isBusy || Boolean(attachment) || Boolean(recording && !recording.stop);
  el.recordBtn.textContent = recording ? "结束录音" : "录制语音";
  el.recordBtn.setAttribute("aria-pressed", String(Boolean(recording?.stop)));
  el.pickImageBtn.disabled = isBusy || Boolean(attachment || recording);
  el.removeMediaBtn.disabled = isBusy;
  el.newCaseBtn.disabled = isBusy || Boolean(recording);
  el.refreshBtn.disabled = isBusy || Boolean(recording);
  el.messageInput.readOnly = isBusy;
  el.toggleEditDraftBtn.disabled = isBusy;
  el.saveDraftBtn.disabled = isBusy;
  el.composerHint.textContent = sendStatus || (
    recording?.stop ? "正在录音。点击「结束录音」可先试听。" :
    recording ? "正在打开麦克风…" :
    attachment ? `${kind}已就绪。输入框里的文字可在附件发送后另行发送。` :
    "发送消息后会更新草稿和可选预约时段。"
  );
  if (state.activeCase && state.activeCase.status === "DRAFTING" && state.selectedSlotId) {
    el.confirmBookingBtn.disabled = isBusy || Boolean(recording || attachment);
  }
}

function setBusy(busy, hintText = "") {
  state.isBusy = busy;
  state.sendStatus = hintText;
  renderComposer();
}

function setAttachment(blob) {
  if (state.attachment) URL.revokeObjectURL(state.attachment.url);
  state.attachment = blob ? { blob, url: URL.createObjectURL(blob) } : null;
  el.attachmentPreview.classList.toggle("hidden", !blob);
  el.previewMedia.replaceChildren();
  if (blob) {
    const isAudio = blob.type === "audio/wav";
    const preview = document.createElement(isAudio ? "audio" : "img");
    preview.src = state.attachment.url;
    if (isAudio) {
      preview.className = "evidence-audio";
      preview.controls = true;
      preview.setAttribute("aria-label", "待发送的语音");
    } else {
      preview.alt = "待发送的图片";
    }
    el.previewMedia.append(preview);
  }
  renderComposer();
}

async function createNewCase(studentId) {
  clearError();
  state.selectedSlotId = null;
  state.pendingRequestKey = null;
  state.isEditingDraft = false;
  const created = await apiFetch("/api/cases", {
    method: "POST",
    body: JSON.stringify({ student_id: studentId || null }),
  });
  setAttachment(null);
  state.activeCase = created;
  syncCaseUrl(created.id);
  renderAll();
}

function fetchCase(caseId, recoverBooking = false) {
  const url = `/api/cases/${encodeURIComponent(caseId)}`;
  return recoverBooking ? apiFetch(`${url}/recover-booking`, { method: "POST" }) : apiFetch(url);
}

async function loadCase(caseId, recoverBooking = false) {
  const data = await fetchCase(caseId, recoverBooking);
  if (data.status !== "DRAFTING") setAttachment(null);
  state.activeCase = data;
  syncCaseUrl(data.id);
  renderAll();
}

async function bootstrap() {
  try {
    const [health, studentResp] = await Promise.all([
      apiFetch("/api/health"),
      apiFetch("/api/students"),
    ]);
    el.modelTag.textContent = health.mock_llm ? "mock-llm" : `模型 ${health.model}`;
    state.students = studentResp.students || [];
    el.studentSelect.innerHTML = state.students
      .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.name)}（${escapeHtml(s.department)}）</option>`)
      .join("");

    const urlCaseId = new URLSearchParams(window.location.search).get("caseId");
    const savedCaseId = localStorage.getItem(STORAGE_CASE_KEY);
    const targetCaseId = urlCaseId || savedCaseId;

    if (targetCaseId) {
      try {
        await loadCase(targetCaseId);
        return;
      } catch {
        localStorage.removeItem(STORAGE_CASE_KEY);
      }
    }

    const casesResp = await apiFetch("/api/cases");
    if (casesResp.cases && casesResp.cases.length > 0) {
      state.activeCase = casesResp.cases[0];
      syncCaseUrl(state.activeCase.id);
      renderAll();
    } else {
      await createNewCase(state.students[0]?.id);
    }
  } catch (err) {
    showError(err.message || "初始化页面失败");
  }
}

// Event Listeners
el.dismissErrorBtn.addEventListener("click", clearError);

el.newCaseBtn.addEventListener("click", async () => {
  setBusy(true);
  try {
    await createNewCase(el.studentSelect.value);
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(false);
  }
});

el.refreshBtn.addEventListener("click", async () => {
  if (!state.activeCase) return;
  clearError();
  setBusy(true);
  try {
    await loadCase(state.activeCase.id, state.activeCase.status === "BOOKING_PENDING");
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(false);
  }
});

document.querySelectorAll(".sample-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    if (state.isBusy) return;
    el.messageInput.value = btn.dataset.sample || "";
    el.messageInput.focus();
  });
});

el.pickImageBtn.addEventListener("click", () => el.imageInput.click());
el.imageInput.addEventListener("change", () => {
  const file = el.imageInput.files[0];
  el.imageInput.value = "";
  if (!file) return;
  clearError();
  if (!["image/png", "image/jpeg"].includes(file.type) || !file.size || file.size > 4 * 1024 * 1024) {
    showError("请选择不超过 4 MiB 的 PNG 或 JPEG 图片");
    return;
  }
  setAttachment(file);
  el.sendMessageBtn.focus();
});

el.recordBtn.addEventListener("click", async () => {
  if (!state.activeCase || state.isBusy || state.attachment) return;
  if (state.recording?.stop) {
    state.recording.stop();
    state.recording.stop = null;
    renderComposer();
    return;
  }
  clearError();
  state.recording = {};
  renderComposer();
  const failed = (message) => {
    state.recording = null;
    renderComposer();
    showError(message);
    el.recordBtn.focus();
  };
  try {
    const stop = await startRecording((blob) => {
      state.recording = null;
      setAttachment(blob);
      el.sendMessageBtn.focus();
    }, failed);
    if (state.recording) state.recording.stop = stop;
    renderComposer();
    el.recordBtn.focus();
  } catch (error) {
    failed(
      error.name === "NotAllowedError" ? "未获得麦克风权限，请允许录音后重试。" :
      error.name === "NotFoundError" ? "未找到麦克风。" : error.message
    );
  }
});

el.removeMediaBtn.addEventListener("click", () => {
  const trigger = state.attachment?.blob.type === "audio/wav" ? el.recordBtn : el.pickImageBtn;
  setAttachment(null);
  trigger.focus();
});

el.messageForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.activeCase || state.isBusy || state.recording) return;
  const content = el.messageInput.value.trim();
  const media = state.attachment?.blob;
  if (!content && !media) return;

  clearError();
  setBusy(true, "正在调用模型整理求助草稿并查询可用预约时段，请稍候…");
  try {
    const path = `/api/cases/${encodeURIComponent(state.activeCase.id)}/messages`;
    const updated = media
      ? await apiFetch(`${path}/media`, { method: "POST", headers: { "Content-Type": media.type }, body: media })
      : await apiFetch(path, { method: "POST", body: JSON.stringify({ content }) });
    if (media) setAttachment(null);
    else el.messageInput.value = "";
    state.activeCase = updated;
    state.isEditingDraft = false;
    state.selectedSlotId = null;
    state.pendingRequestKey = null;
    renderAll();
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(false);
  }
});

el.toggleEditDraftBtn.addEventListener("click", () => {
  state.isEditingDraft = !state.isEditingDraft;
  renderDraft(state.activeCase);
});

el.cancelEditDraftBtn.addEventListener("click", () => {
  state.isEditingDraft = false;
  renderDraft(state.activeCase);
});

el.draftEditForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.activeCase || state.isBusy) return;
  clearError();
  setBusy(true);
  try {
    const updated = await apiFetch(`/api/cases/${encodeURIComponent(state.activeCase.id)}/draft`, {
      method: "PATCH",
      body: JSON.stringify({
        summary: el.editSummary.value,
        help_wanted: el.editHelpWanted.value,
        life_impact: el.editLifeImpact.value,
        contact_preference: el.editContactPref.value,
      }),
    });
    state.activeCase = updated;
    state.isEditingDraft = false;
    state.selectedSlotId = null;
    state.pendingRequestKey = null;
    renderAll();
  } catch (err) {
    showError(err.message);
  } finally {
    setBusy(false);
  }
});

el.slotGrid.addEventListener("click", (e) => {
  const card = e.target.closest(".slot-card");
  if (!card || !state.activeCase || state.isBusy) return;
  const slotId = card.dataset.slotId;
  if (state.selectedSlotId !== slotId) {
    state.selectedSlotId = slotId;
    const rand = crypto.randomUUID ? crypto.randomUUID().slice(0, 12) : `${Date.now()}`;
    state.pendingRequestKey = `req-${state.activeCase.id}-${slotId}-${rand}`;
  }
  renderSlotsOrReceipts(state.activeCase);
});

el.confirmBookingBtn.addEventListener("click", async () => {
  if (state.activeCase?.status !== "DRAFTING" || !state.selectedSlotId || state.isBusy || state.recording || state.attachment) return;
  clearError();
  if (!state.pendingRequestKey) {
    const rand = crypto.randomUUID ? crypto.randomUUID().slice(0, 12) : `${Date.now()}`;
    state.pendingRequestKey = `req-${state.activeCase.id}-${state.selectedSlotId}-${rand}`;
  }
  setBusy(true);
  el.confirmBookingBtn.textContent = "正在写入模拟预约服务…";
  try {
    const updated = await apiFetch(
      `/api/cases/${encodeURIComponent(state.activeCase.id)}/confirm-booking`,
      {
        method: "POST",
        body: JSON.stringify({
          slot_id: state.selectedSlotId,
          request_id: state.pendingRequestKey,
        }),
      }
    );
    state.activeCase = updated;
    state.isEditingDraft = false;
    state.selectedSlotId = null;
    state.pendingRequestKey = null;
    renderAll();
  } catch (err) {
    if (err.slotConflictCase) {
      state.activeCase = err.slotConflictCase;
      state.selectedSlotId = null;
      state.pendingRequestKey = null;
      renderAll();
    } else {
      showError(err.message);
      renderSlotsOrReceipts(state.activeCase);
    }
  } finally {
    setBusy(false);
  }
});

document.addEventListener("click", followEvidenceLink);

let polling = false;
window.setInterval(async () => {
  const current = state.activeCase;
  if (document.hidden || state.isBusy || polling || !current) return;
  const recoverBooking = current.status === "BOOKING_PENDING";
  if (!recoverBooking && current.status !== "SUBMITTED") return;
  polling = true;
  try {
    const latest = await fetchCase(current.id, recoverBooking);
    if (state.isBusy || state.activeCase !== current) return;
    if (recoverBooking || latest.status !== current.status || latest.updated_at !== current.updated_at) {
      state.activeCase = latest;
      renderAll();
    }
  } catch {
    // ignore background polling error
  } finally {
    polling = false;
  }
}, 5000);

bootstrap();
