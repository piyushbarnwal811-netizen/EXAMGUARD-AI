(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;

  async function loadDashboard() {
    const d = await P.apiFetch("/invigilator/dashboard");
    const k = d.kpis;
    document.getElementById("invKpiGrid").innerHTML = [
      { l: "Assigned Exams", v: k.assigned_exams },
      { l: "Active Live Sessions", v: k.active_live_sessions },
      { l: "Flagged Sessions (<70%)", v: k.flagged_sessions },
      { l: "Pending Violations", v: k.pending_violations },
      { l: "Escalated Incidents", v: k.escalated_incidents },
    ].map((c) => `<div class="stat-card"><div class="stat-title">${esc(c.l)}</div><div class="stat-value" style="font-size:1.5rem;">${esc(c.v)}</div></div>`).join("");

    document.getElementById("invRecentAlertsBody").innerHTML = (d.recent_alerts || []).map((a) => `
      <tr>
        <td><small>${esc((a.timestamp || "").replace("T", " ").slice(0, 19))}</small></td>
        <td><strong>${esc(a.student_name)}</strong> (${esc(a.roll_no || "")})</td>
        <td><code>${esc(a.event_type)}</code></td>
        <td><span class="portal-badge ${a.review_status === "VERIFIED" ? "danger" : "warn"}">${esc(a.review_status)}</span></td>
        <td>${a.escalated_to_admin ? "Yes" : "No"}</td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No alerts recorded in assigned exams yet.</td></tr>';
  }

  async function loadAssignedExams() {
    const exams = await P.apiFetch("/invigilator/exams");
    document.getElementById("invExamsBody").innerHTML = exams.map((ex) => `
      <tr>
        <td><strong>${esc(ex.title)}</strong></td>
        <td>${esc(ex.exam_mode)}</td>
        <td>${ex.duration_minutes} mins</td>
        <td><span class="portal-badge ${ex.status === "LIVE" ? "ok" : ""}">${esc(ex.status)}</span></td>
        <td><button type="button" class="button-secondary btn-sm" data-open-live-exam="${ex.id}">View Sessions</button></td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No examinations assigned to you yet.</td></tr>';

    const sel = document.getElementById("invLiveExamSelect");
    if (sel) {
      sel.innerHTML = exams.map((ex) => `<option value="${ex.id}">${esc(ex.title)} (${esc(ex.status)})</option>`).join("") || '<option value="">No assigned exams</option>';
    }
    document.querySelectorAll("[data-open-live-exam]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (sel) sel.value = btn.dataset.openLiveExam;
        document.querySelector('[data-section-target="live"]')?.click();
      });
    });
  }

  async function loadLiveSessions() {
    const sel = document.getElementById("invLiveExamSelect");
    if (!sel || !sel.value) {
      await loadAssignedExams();
    }
    const examId = sel ? sel.value : "";
    if (!examId) {
      document.getElementById("invLiveBody").innerHTML = '<tr><td colspan="5" class="muted">No assigned exam selected.</td></tr>';
      return;
    }
    const rows = await P.apiFetch(`/invigilator/exams/${examId}/live-sessions`);
    document.getElementById("invLiveBody").innerHTML = rows.map((s) => `
      <tr>
        <td><strong>${esc(s.student_name)}</strong><br><small class="muted">${esc(s.roll_no || "")}</small></td>
        <td><span class="portal-badge ${s.is_frozen ? "danger" : "ok"}">${esc(s.status)}${s.is_frozen ? " · PAUSED" : ""}</span></td>
        <td>${s.trust_score}%</td>
        <td>${s.online_ws ? '<span class="portal-badge ok">ONLINE</span>' : '<span class="muted">Offline</span>'}</td>
        <td style="display:flex; gap:6px; flex-wrap:wrap;">
          <button type="button" class="button-secondary btn-sm" data-ctrl="${s.session_id}" data-act="${s.is_frozen ? "RESUME" : "PAUSE"}">${s.is_frozen ? "Resume" : "Pause"}</button>
          <button type="button" class="button-secondary btn-sm" data-ctrl="${s.session_id}" data-act="WARN">Warn</button>
          <button type="button" class="button-danger btn-sm" data-ctrl="${s.session_id}" data-act="TERMINATE">Terminate</button>
        </td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No active or recorded sessions for this exam yet.</td></tr>';

    document.querySelectorAll("[data-ctrl]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const act = btn.dataset.act;
        const reason = act === "RESUME" ? "Resumed by invigilator" : window.prompt(`Reason for ${act}:`);
        if (reason === null) return;
        await P.apiFetch(`/invigilator/sessions/${btn.dataset.ctrl}/control`, {
          method: "POST",
          body: JSON.stringify({ action: act, reason }),
        });
        P.showToast(`Session ${act} recorded.`, "info");
        loadLiveSessions();
      });
    });
  }

  async function loadViolations() {
    const st = encodeURIComponent(document.getElementById("invViolFilter").value);
    const list = await P.apiFetch(`/invigilator/violations?review_status=${st}`);
    document.getElementById("invViolationsBody").innerHTML = list.map((v) => `
      <tr>
        <td><strong>${esc(v.student_name)}</strong><br><small>${esc(v.roll_no || "")}</small></td>
        <td><code>${esc(v.event_type)}</code></td>
        <td><small>${esc(v.details || "—")}</small>${v.invigilator_notes ? `<br><em>Note: ${esc(v.invigilator_notes)}</em>` : ""}</td>
        <td><span class="portal-badge ${v.review_status === "VERIFIED" ? "danger" : v.review_status === "DISMISSED" ? "ok" : "warn"}">${esc(v.review_status)}</span></td>
        <td style="display:flex; gap:6px; flex-wrap:wrap;">
          <button type="button" class="button-secondary btn-sm" data-v-act="${v.id}" data-v-st="VERIFIED" data-esc="false">Verify</button>
          <button type="button" class="button-secondary btn-sm" data-v-act="${v.id}" data-v-st="DISMISSED" data-esc="false">Dismiss</button>
          <button type="button" class="button-danger btn-sm" data-v-act="${v.id}" data-v-st="VERIFIED" data-esc="true">Escalate</button>
        </td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No matching violation logs found.</td></tr>';

    document.querySelectorAll("[data-v-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const note = window.prompt("Optional invigilator notes:") || "";
        await P.apiFetch(`/invigilator/violations/${btn.dataset.vAct}/action`, {
          method: "POST",
          body: JSON.stringify({
            review_status: btn.dataset.vSt,
            invigilator_notes: note,
            escalate_to_admin: btn.dataset.esc === "true",
          }),
        });
        P.showToast("Violation review saved.", "success");
        loadViolations();
      });
    });
  }

  async function loadReports() {
    const d = await P.apiFetch("/invigilator/reports");
    document.getElementById("invReportSummaryBody").innerHTML = (d.summary_by_exam || []).map((r) => `
      <tr><td><strong>${esc(r.exam_title)}</strong></td><td>${r.total_violations}</td><td>${r.escalated_count}</td><td>${r.terminated_sessions}</td></tr>
    `).join("") || '<tr><td colspan="4" class="muted">No report data yet.</td></tr>';
    document.getElementById("invEscalatedBody").innerHTML = (d.escalated_incidents || []).map((i) => `
      <tr><td>${esc(i.student_name)} (${esc(i.roll_no || "")})</td><td><code>${esc(i.event_type)}</code></td><td>${esc(i.notes || "—")}</td><td><small>${esc((i.timestamp || "").slice(0, 19))}</small></td></tr>
    `).join("") || '<tr><td colspan="4" class="muted">No escalated incidents.</td></tr>';
  }

  const sectionLoaders = {
    overview: loadDashboard,
    exams: loadAssignedExams,
    live: loadLiveSessions,
    violations: loadViolations,
    reports: loadReports,
  };

  document.addEventListener("DOMContentLoaded", async () => {
    const me = await P.requireSession(["invigilator", "coaching_admin", "institute_admin", "super_admin"]);
    if (!me) return;
    document.getElementById("invigIdentity").textContent = `${me.user?.full_name || me.subject} · ${me.institute?.name || "Institute"}`;
    P.wireShellControls((sec) => {
      if (sectionLoaders[sec]) sectionLoaders[sec]();
    });
    document.getElementById("invRefreshLiveBtn").addEventListener("click", loadLiveSessions);
    document.getElementById("invViolRefreshBtn").addEventListener("click", loadViolations);
    document.getElementById("invChangePwForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/auth/change-password", {
        method: "POST",
        body: JSON.stringify({ current_password: f.current_password.value, new_password: f.new_password.value }),
      });
      f.reset();
      P.showToast("Password changed.", "success");
    });
    loadDashboard();
  });
})();
