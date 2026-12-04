(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;
  let portalSummary = null;
  let activeExamTab = "available";

  function renderExamCards(list, emptyMsg, allowStart) {
    if (!list || !list.length) {
      return `<p class="muted">${esc(emptyMsg)}</p>`;
    }
    return list.map((ex) => `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px; border:1px solid var(--line); border-radius:10px; margin-bottom:10px; flex-wrap:wrap;">
        <div>
          <strong>${esc(ex.title)}</strong>
          <div class="muted" style="font-size:0.84rem; margin-top:4px;">
            ${esc(ex.exam_mode)} · ${esc(ex.exam_type || "SCHEDULED")} · ${ex.duration_minutes} mins · Passing: ${ex.passing_marks || 0}
          </div>
          ${ex.instructions ? `<div class="muted" style="font-size:0.78rem; margin-top:4px;">${esc(ex.instructions)}</div>` : ""}
        </div>
        ${
          allowStart
            ? `<button type="button" class="button btn-sm" data-launch-exam="${ex.id}">▶ Start Exam</button>`
            : `<span class="portal-badge">${esc(ex.status)}</span>`
        }
      </div>
    `).join("");
  }

  function wireStartButtons(container) {
    container.querySelectorAll("[data-launch-exam]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const data = await P.apiFetch(`/exam/student/exams/${btn.dataset.launchExam}/start`, { method: "POST" });
          localStorage.setItem("examguard_token", data.access_token);
          localStorage.setItem("examguard_session_id", String(data.session_id));
          localStorage.setItem("examguard_proctor_config", JSON.stringify(data.proctor_config || {}));
          window.location.href = data.launch_url;
        } catch (err) {
          P.showToast(err.message, "warning");
        }
      });
    });
  }

  function renderExamTab() {
    if (!portalSummary) return;
    const holder = document.getElementById("studentExamTabList");
    if (activeExamTab === "available") {
      holder.innerHTML = renderExamCards(portalSummary.exams_available, "No live exams available right now.", true);
      wireStartButtons(holder);
    } else if (activeExamTab === "upcoming") {
      holder.innerHTML = renderExamCards(portalSummary.exams_upcoming, "No upcoming scheduled exams.", false);
    } else if (activeExamTab === "ongoing") {
      holder.innerHTML = renderExamCards(portalSummary.exams_ongoing, "No in-progress exam sessions.", true);
      wireStartButtons(holder);
    } else {
      holder.innerHTML = renderExamCards(portalSummary.exams_completed, "No completed exams recorded yet.", false);
    }
  }

  async function loadSummary() {
    portalSummary = await P.apiFetch("/exam/student/portal-summary");
    const stu = portalSummary.student || {};
    document.getElementById("studentWelcomeTitle").textContent = `Welcome, ${stu.name || "Student"}`;
    document.getElementById("studentIdentityLine").textContent = `${stu.roll_no || ""} · ${stu.email || ""} · ${portalSummary.institute_name || "ExamGuard AI"}`;

    document.getElementById("statAvailableExams").textContent = String((portalSummary.exams_available || []).length);
    document.getElementById("statUpcomingExams").textContent = String((portalSummary.exams_upcoming || []).length);
    document.getElementById("statCompletedExams").textContent = String((portalSummary.completed_sessions || []).length);

    const scores = (portalSummary.completed_sessions || [])
      .map((s) => s.score_percentage)
      .filter((v) => typeof v === "number");
    document.getElementById("statBestScore").textContent = scores.length ? Math.max(...scores) + "%" : "—";

    const ov = document.getElementById("studentOverviewExams");
    ov.innerHTML = renderExamCards(portalSummary.exams_available, "No live exams published right now. Check Upcoming tab for scheduled exams.", true);
    wireStartButtons(ov);

    document.getElementById("stuProfileCard").innerHTML = `
      <div><strong>Name:</strong> ${esc(stu.name)}</div>
      <div style="margin-top:6px;"><strong>Roll Number:</strong> <code>${esc(stu.roll_no)}</code></div>
      <div style="margin-top:6px;"><strong>Email:</strong> ${esc(stu.email)}</div>
      <div style="margin-top:6px;"><strong>Phone:</strong> ${esc(stu.phone || "—")}</div>
      <div style="margin-top:6px;"><strong>Institute:</strong> ${esc(portalSummary.institute_name || "—")}</div>
    `;
    renderExamTab();
  }

  async function loadResults() {
    const list = await P.apiFetch("/exam/student/results");
    document.getElementById("studentResultsTableBody").innerHTML = list.map((r) => `
      <tr>
        <td><strong>${esc(r.exam_title)}</strong></td>
        <td><span class="portal-badge ${r.results_published ? "ok" : "warn"}">${esc(r.status)}</span></td>
        <td>${r.results_published ? `${r.score} / ${r.max_marks}` : "Pending release"}</td>
        <td>${r.results_published ? `${r.percentage}%` : "—"}</td>
        <td>${r.results_published ? `${r.trust_score}%` : "—"}</td>
        <td><small>${esc((r.submitted_at || "").slice(0, 19).replace("T", " "))}</small></td>
      </tr>
    `).join("") || '<tr><td colspan="6" class="muted">No exam submissions yet.</td></tr>';
  }

  async function loadPerformance() {
    const p = await P.apiFetch("/exam/student/performance");
    document.getElementById("stuPerfKpis").innerHTML = [
      { l: "Questions Answered", v: p.total_answered },
      { l: "Correct Answers", v: p.total_correct },
      { l: "Overall Accuracy", v: `${p.overall_accuracy_pct}%` },
    ].map((c) => `<div class="stat-card"><div class="stat-title">${esc(c.l)}</div><div class="stat-value" style="font-size:1.5rem;">${esc(c.v)}</div></div>`).join("");

    P.renderBarChart(document.getElementById("stuTopicChart"), p.topics || [], "topic", "accuracy_pct", "%");

    const weakHtml = (p.weak_topics || []).map((t) => `<span class="portal-badge danger" style="margin:3px;">${esc(t.topic)} (${t.accuracy_pct}%)</span>`).join("") || '<span class="muted">None flagged</span>';
    const strongHtml = (p.strong_topics || []).map((t) => `<span class="portal-badge ok" style="margin:3px;">${esc(t.topic)} (${t.accuracy_pct}%)</span>`).join("") || '<span class="muted">Complete more questions to build profile</span>';
    document.getElementById("stuWeakStrongBox").innerHTML = `
      <div style="margin-bottom:12px;"><strong>Needs Improvement (&lt;60%):</strong><div style="margin-top:6px;">${weakHtml}</div></div>
      <div><strong>Strong Topics (≥60%):</strong><div style="margin-top:6px;">${strongHtml}</div></div>
    `;
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const me = await P.requireSession(["student"]);
    if (!me) return;

    P.wireShellControls((sec) => {
      if (sec === "overview" || sec === "exams" || sec === "profile") loadSummary();
      if (sec === "results") loadResults();
      if (sec === "performance") loadPerformance();
    });

    document.querySelectorAll("[data-stu-exam-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeExamTab = btn.dataset.stuExamTab;
        document.querySelectorAll("[data-stu-exam-tab]").forEach((b) => b.classList.toggle("active", b === btn));
        renderExamTab();
      });
    });

    document.getElementById("stuChangePinForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/auth/change-pin", {
        method: "POST",
        body: JSON.stringify({
          current_pin: f.current_pin.value || null,
          new_pin: f.new_pin.value,
        }),
      });
      f.reset();
      P.showToast("Access PIN updated successfully.", "success");
    });

    loadSummary();
  });
})();
