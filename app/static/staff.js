const state = {
  tab: "pending",
  referrals: { pending: [], handed_off: [], all: [], pending_count: 0, handed_off_count: 0 },
  selectedCaseId: new URLSearchParams(window.location.search).get("caseId") || null,
  isBusy: false,
};

const el = {
  refreshQueueBtn: document.getElementById("refreshQueueBtn"),
  staffErrorBanner: document.getElementById("staffErrorBanner"),
  staffErrorText: document.getElementById("staffErrorText"),
  dismissStaffErrorBtn: document.getElementById("dismissStaffErrorBtn"),
  pendingCount: document.getElementById("pendingCount"),
  handedOffCount: document.getElementById("handedOffCount"),
  queueList: document.getElementById("queueList"),
  detailPane: document.getElementById("detailPane"),
  filterTabs: document.querySelectorAll(".filter-tab"),
};

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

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
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `请求失败 (HTTP ${res.status})`);
  }
  return data;
}

function showError(msg) {
  el.staffErrorText.textContent = msg;
  el.staffErrorBanner.classList.remove("hidden");
}

function clearError() {
  el.staffErrorBanner.classList.add("hidden");
  el.staffErrorText.textContent = "";
}

function syncUrl(caseId) {
  const url = new URL(window.location.href);
  if (caseId) {
    url.searchParams.set("caseId", caseId);
  } else {
    url.searchParams.delete("caseId");
  }
  window.history.replaceState({}, "", url.toString());
}

function renderSourceChips(ids) {
  if (!Array.isArray(ids) || ids.length === 0) return "";
  return ids
    .map(
      (id) =>
        `<button type="button" class="source-chip" data-source="${escapeHtml(id)}">${escapeHtml(id)}</button>`
    )
    .join("");
}

function highlightEvidenceMessage(sourceLabel) {
  const target = document.getElementById(`staff-msg-${sourceLabel}`);
  if (!target) return;
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  target.classList.remove("highlighted");
  void target.offsetWidth;
  target.classList.add("highlighted");
  window.setTimeout(() => target.classList.remove("highlighted"), 1800);
}

function getCurrentList() {
  return state.referrals[state.tab] || [];
}

function getSelectedReferral() {
  if (!state.selectedCaseId) return null;
  return (state.referrals.all || []).find((r) => r.id === state.selectedCaseId) || null;
}

function renderTabs() {
  el.pendingCount.textContent = String(state.referrals.pending_count || 0);
  el.handedOffCount.textContent = String(state.referrals.handed_off_count || 0);
  el.filterTabs.forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === state.tab);
  });
}

function renderQueue() {
  const list = getCurrentList();
  if (list.length === 0) {
    const emptyMsg =
      state.tab === "pending"
        ? "当前没有待接手的转介单。"
        : state.tab === "handed_off"
          ? "当前还没有已接手的转介单。"
          : "暂无已提交的转介单。";
    el.queueList.innerHTML = `<div class="card-body"><div class="empty-state"><p>${emptyMsg}</p></div></div>`;
    return;
  }

  el.queueList.innerHTML = list
    .map((item) => {
      const active = item.id === state.selectedCaseId;
      const badge =
        item.status === "HANDED_OFF"
          ? `<span class="badge badge-handed-off">人工已接手</span>`
          : `<span class="badge badge-amber">待接手</span>`;
      const urgentBadge = item.draft?.urgent_contact_request?.requested
        ? `<span class="badge badge-danger">尽快联系</span>`
        : "";
      return `
        <button
          type="button"
          class="queue-item ${active ? "active" : ""}"
          data-case-id="${escapeHtml(item.id)}"
        >
          <div class="queue-item-top">
            <span class="queue-student">${escapeHtml(item.student.name)} · ${escapeHtml(item.student.department)}</span>
            <div>${urgentBadge} ${badge}</div>
          </div>
          <div class="queue-slot">${escapeHtml(item.booking?.slot_label || "无预约时段")}</div>
          <p class="queue-summary">${escapeHtml(item.draft?.summary || "已提交转介单")}</p>
        </button>
      `;
    })
    .join("");
}

function renderDetail() {
  const r = getSelectedReferral();
  if (!r) {
    el.detailPane.innerHTML = `
      <div class="card-body">
        <div class="empty-state">
          <h3>请选择左侧转介单查看详情</h3>
          <p>打开待接手转介单后，可核对求助草稿、原始消息与模拟预约回执，并点击「确认接手」。</p>
        </div>
      </div>
    `;
    return;
  }

  const s = r.student;
  const b = r.booking;
  const h = r.handoff;
  const draft = r.draft || {};
  const isHandedOff = r.status === "HANDED_OFF";

  const statusBadge = isHandedOff
    ? `<span class="badge badge-handed-off">人工已接手</span>`
    : `<span class="badge badge-amber">待接手</span>`;

  const handoffPanel = isHandedOff && h
    ? `
      <div class="banner banner-emerald">
        <div>
          <p class="banner-title">已完成人工接手</p>
          <p class="banner-body">
            接手人：<strong>${escapeHtml(h.staff_name)}</strong> · 时间：<span class="mono">${escapeHtml(formatTime(h.handed_off_at))}</span>
            ${h.note ? `<br/>接手备注：${escapeHtml(h.note)}` : ""}
          </p>
        </div>
        <span class="badge badge-emerald mono">回执 ${escapeHtml(h.id)}</span>
      </div>
    `
    : `
      <form id="handoffForm" class="card" style="margin-bottom:16px; border-color: var(--primary-border);">
        <div class="card-header" style="background: var(--primary-soft);">
          <div>
            <h3 class="card-title">确认人工接手</h3>
            <p class="card-subtitle">接手后会写入独立接手回执，并将学生端状态同步更新为「人工已接手」</p>
          </div>
        </div>
        <div class="card-body">
          <div class="form-group">
            <label for="staffNameInput">值班工作人员</label>
            <input id="staffNameInput" class="text-input" type="text" value="王舒老师（心理中心值班）" required />
          </div>
          <div class="form-group">
            <label for="staffNoteInput">接手备注（可选，会展示给学生）</label>
            <input
              id="staffNoteInput"
              class="text-input"
              type="text"
              placeholder="例如：已收到转介单，将按预约时段通过站内消息先与你联系"
            />
          </div>
          <button id="confirmHandoffBtn" type="submit" class="btn btn-primary btn-lg">
            确认接手该转介单
          </button>
        </div>
      </form>
    `;

  const fieldDefs = [
    ["help_wanted", "希望获得的帮助"],
    ["life_impact", "困扰对当下生活的影响"],
    ["contact_preference", "联系偏好"],
  ];

  const draftFieldsHtml = fieldDefs
    .map(([key, title]) => {
      const f = draft[key] || { value: "", status: "needs_confirmation", evidence_ids: [] };
      const tag =
        f.status === "confirmed"
          ? `<span class="badge badge-emerald">有依据</span>`
          : `<span class="badge badge-amber">待确认</span>`;
      return `
        <div class="draft-field">
          <div class="draft-field-head">
            <span class="draft-field-title">${title}</span>
            <div class="draft-field-tags">${renderSourceChips(f.evidence_ids)} ${tag}</div>
          </div>
          <p class="${f.value ? "draft-field-value" : "draft-field-empty"}">
            ${escapeHtml(f.value || "学生未补充该字段")}
          </p>
        </div>
      `;
    })
    .join("");

  const urgentHtml = draft.urgent_contact_request?.requested
    ? `
      <div class="urgent-box">
        <div class="draft-field-head">
          <strong>学生主动提出希望尽快联系</strong>
          <div class="draft-field-tags">${renderSourceChips(draft.urgent_contact_request.evidence_ids)}</div>
        </div>
        <div>原文：${escapeHtml(draft.urgent_contact_request.quote || "（未摘录）")}</div>
      </div>
    `
    : "";

  const studentMessages = (r.messages || []).filter((m) => m.role === "student");
  const evidenceHtml = studentMessages
    .map(
      (m) => `
        <article class="msg-item student" id="staff-msg-${escapeHtml(m.source_label)}">
          <div class="msg-meta">
            <span class="msg-role">
              <span class="source-chip" data-source="${escapeHtml(m.source_label)}">${escapeHtml(m.source_label)}</span>
              <span>学生原文（${escapeHtml(m.modality)}）</span>
            </span>
            <span class="mono">${escapeHtml(formatTime(m.created_at))}</span>
          </div>
          <p class="msg-content">${escapeHtml(m.content)}</p>
        </article>
      `
    )
    .join("");

  const traceHtml = (r.trace_events || [])
    .map(
      (t) => `
        <li class="trace-item">
          <div class="trace-head">
            <span class="trace-type">${escapeHtml(t.event_type)}</span>
            <span class="trace-time">${escapeHtml(formatTime(t.created_at))}</span>
          </div>
          <div>${escapeHtml(t.summary)}</div>
        </li>
      `
    )
    .join("");

  el.detailPane.innerHTML = `
    <div class="card-header">
      <div>
        <h2 class="card-title">${escapeHtml(s.name)} 的转介单</h2>
        <p class="card-subtitle mono">${escapeHtml(r.id)} · 更新于 ${escapeHtml(formatTime(r.updated_at))}</p>
      </div>
      ${statusBadge}
    </div>
    <div class="card-body">
      <div class="profile-strip">
        <span><strong>${escapeHtml(s.name)}</strong>（合成资料）</span>
        <span>学号 <span class="mono">${escapeHtml(s.student_no)}</span></span>
        <span>${escapeHtml(s.department)} · ${escapeHtml(s.grade)}</span>
        <span>联系方式：${escapeHtml(s.contact_handle)}</span>
      </div>

      ${handoffPanel}

      <div class="card" style="margin-bottom:16px;">
        <div class="card-header">
          <h3 class="card-title">模拟预约服务回执</h3>
          <span class="badge badge-emerald">已登记</span>
        </div>
        <div class="card-body">
          <dl class="receipt-grid">
            <div class="receipt-item">
              <dt>预约时段</dt>
              <dd class="mono">${escapeHtml(b?.slot_label || "—")}</dd>
            </div>
            <div class="receipt-item">
              <dt>初谈老师与方式</dt>
              <dd>${escapeHtml(b?.counselor_name || "—")} · ${escapeHtml(b?.channel || "—")}</dd>
            </div>
            <div class="receipt-item">
              <dt>预约回执号</dt>
              <dd class="mono">${escapeHtml(b?.id || "—")}</dd>
            </div>
            <div class="receipt-item">
              <dt>幂等请求 ID</dt>
              <dd class="mono">${escapeHtml(b?.request_id || "—")}</dd>
            </div>
          </dl>
        </div>
      </div>

      <div class="card" style="margin-bottom:16px;">
        <div class="card-header">
          <h3 class="card-title">求助草稿（点击编号可定位原文）</h3>
        </div>
        <div class="card-body">
          <div class="draft-summary">${escapeHtml(draft.summary || "无摘要")}</div>
          ${draftFieldsHtml}
          ${urgentHtml}
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">原始求助消息（证据原文）</h3>
        </div>
        <div class="card-body">
          <div class="message-stream" style="margin-bottom:0; max-height:300px;">
            ${evidenceHtml}
          </div>
        </div>
      </div>

      <details class="trace-details">
        <summary>展开执行轨迹（${(r.trace_events || []).length} 条记录）</summary>
        <ol class="trace-list">${traceHtml}</ol>
      </details>
    </div>
  `;

  const handoffForm = document.getElementById("handoffForm");
  if (handoffForm) {
    handoffForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.isBusy) return;
      const staffName = document.getElementById("staffNameInput").value.trim();
      const note = document.getElementById("staffNoteInput").value.trim();
      if (!staffName) return;

      clearError();
      state.isBusy = true;
      const btn = document.getElementById("confirmHandoffBtn");
      btn.disabled = true;
      btn.textContent = "正在写入接手回执…";

      try {
        await apiFetch(`/api/staff/referrals/${encodeURIComponent(r.id)}/handoff`, {
          method: "POST",
          body: JSON.stringify({ staff_name: staffName, note }),
        });
        state.tab = "handed_off";
        await loadReferrals(r.id);
      } catch (err) {
        showError(err.message);
        btn.disabled = false;
        btn.textContent = "确认接手该转介单";
      } finally {
        state.isBusy = false;
      }
    });
  }
}

async function loadReferrals(preferredCaseId = null) {
  clearError();
  try {
    const data = await apiFetch("/api/staff/referrals");
    state.referrals = data;

    const targetId = preferredCaseId || state.selectedCaseId;
    const exists = targetId && (data.all || []).some((item) => item.id === targetId);
    if (exists) {
      state.selectedCaseId = targetId;
      const matched = data.all.find((item) => item.id === targetId);
      if (state.tab === "pending" && matched.status === "HANDED_OFF" && data.pending_count === 0) {
        state.tab = "handed_off";
      }
    } else if (data.pending.length > 0) {
      state.tab = "pending";
      state.selectedCaseId = data.pending[0].id;
    } else if (data.handed_off.length > 0) {
      state.tab = "handed_off";
      state.selectedCaseId = data.handed_off[0].id;
    } else {
      state.selectedCaseId = null;
    }

    syncUrl(state.selectedCaseId);
    renderTabs();
    renderQueue();
    renderDetail();
  } catch (err) {
    showError(err.message || "加载转介单列表失败");
  }
}

el.dismissStaffErrorBtn.addEventListener("click", clearError);
el.refreshQueueBtn.addEventListener("click", () => loadReferrals(state.selectedCaseId));

el.filterTabs.forEach((btn) => {
  btn.addEventListener("click", () => {
    state.tab = btn.dataset.tab;
    const list = getCurrentList();
    if (!list.some((item) => item.id === state.selectedCaseId)) {
      state.selectedCaseId = list[0]?.id || null;
      syncUrl(state.selectedCaseId);
    }
    renderTabs();
    renderQueue();
    renderDetail();
  });
});

el.queueList.addEventListener("click", (e) => {
  const item = e.target.closest(".queue-item");
  if (!item) return;
  state.selectedCaseId = item.dataset.caseId;
  syncUrl(state.selectedCaseId);
  renderQueue();
  renderDetail();
});

document.addEventListener("click", (e) => {
  const chip = e.target.closest(".source-chip");
  if (!chip) return;
  highlightEvidenceMessage(chip.dataset.source);
});

loadReferrals(state.selectedCaseId);
