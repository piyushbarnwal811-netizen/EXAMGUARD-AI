(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;
  let portalSummary = null;
  let activeExamTab = "available";

  function isMobileBrowser() {
    const ua = navigator.userAgent || "";
    return /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini|Mobile/i.test(ua) || (navigator.maxTouchPoints > 1 && Math.min(window.innerWidth, window.innerHeight) <= 820);
  }

  function isSafeExamBrowser() {
    return /SEB|SafeExamBrowser/i.test(navigator.userAgent || "") || Boolean(window.SafeExamBrowser) || Boolean(window.seb);
  }

  function showStrictSebModal(exam) {
    let modal = document.getElementById("stuStrictSebModal");
    if (!modal) {
      modal = document.createElement("div");
      modal.id = "stuStrictSebModal";
      modal.className = "portal-modal-backdrop";
      document.body.appendChild(modal);
    }
    const apiBase = P.resolveApiBase();
    const token = P.getToken();
    const sebConfigUrl = `${apiBase}/download/seb-config${token ? "?token=" + encodeURIComponent(token) : ""}`;
    const sebExeUrl = `${apiBase}/download/safe-browser`;
    const launchPage = exam.exam_mode === "CODING" ? "exam.html" : "mcq-exam.html";
    const sebsUrl = `sebs://${window.location.host}/src/pages/${launchPage}?exam_id=${encodeURIComponent(exam.slug || exam.id)}`;
    modal.innerHTML = `
      <div class="portal-modal">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <span class="portal-badge warn">🔒 STRICT MODE: SAFE BROWSER REQUIRED</span>
          <button type="button" class="button-secondary btn-sm" id="stuCloseSebModal">Close</button>
        </div>
        <h3 style="margin:6px 0;">${esc(exam.title)}</h3>
        <p class="muted" style="font-size:0.86rem; line-height:1.5;">
          This exam has <strong>Strict Safe Exam Browser Mode</strong> enabled. Standard browsers are not permitted. Launch via Safe Exam Browser below:
        </p>
        <div style="display:grid; gap:10px; margin-top:14px;">
          <a href="${esc(sebsUrl)}" class="btn-glow" style="text-align:center; padding:12px; text-decoration:none;">🚀 Open in Safe Exam Browser</a>
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
            <a href="${esc(sebConfigUrl)}" class="button button-secondary btn-sm" style="text-align:center;">⬇️ Config (.seb)</a>
            <a href="${esc(sebExeUrl)}" class="button button-secondary btn-sm" style="text-align:center;">💻 Safe Browser (.exe)</a>
          </div>
        </div>
      </div>
    `;
    modal.classList.add("open");
    modal.querySelector("#stuCloseSebModal")?.addEventListener("click", () => modal.classList.remove("open"));
  }

  function renderExamCards(list, emptyMsg, allowStart) {
    if (!list || !list.length) {
      return `<p class="muted">${esc(emptyMsg)}</p>`;
    }
    return list.map((ex) => {
      const pc = ex.proctor_config || {};
      const badges = [
        pc.strict_safe_browser ? '<span class="portal-badge warn" style="margin-left:6px;">🔒 Safe Browser Compulsory</span>' : "",
        pc.block_mobile ? '<span class="portal-badge danger" style="margin-left:6px;">🚫📱 Desktop/Laptop Only</span>' : "",
      ].filter(Boolean).join(" ");
      return `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px; border:1px solid var(--line); border-radius:10px; margin-bottom:10px; flex-wrap:wrap;">
        <div>
          <strong>${esc(ex.title)}</strong>${badges}
          <div class="muted" style="font-size:0.84rem; margin-top:4px;">
            ${esc(ex.exam_mode)} · ${esc(ex.exam_type || "SCHEDULED")} · ${ex.duration_minutes} mins · Passing: ${ex.passing_marks || 0}
          </div>
          ${ex.instructions ? `<div class="muted" style="font-size:0.78rem; margin-top:4px;">${esc(ex.instructions)}</div>` : ""}
        </div>
        ${allowStart
          ? `<button type="button" class="button btn-sm" data-launch-exam="${ex.id}">▶ Start Exam</button>`
          : `<span class="portal-badge">${esc(ex.status)}</span>`
        }
      </div>
    `;
    }).join("");
  }

  function wireStartButtons(container) {
    const allExams = []
      .concat(portalSummary?.exams_available || [])
      .concat(portalSummary?.exams_ongoing || []);
    container.querySelectorAll("[data-launch-exam]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const examObj = allExams.find((x) => String(x.id) === String(btn.dataset.launchExam)) || {};
        const pc = examObj.proctor_config || {};
        if (pc.block_mobile && isMobileBrowser()) {
          P.showToast("Desktop / Laptop Only: Mobile aur tablet par yeh exam open nahi ho sakta.", "warning");
          return;
        }
        if (pc.strict_safe_browser && !isSafeExamBrowser()) {
          showStrictSebModal(examObj);
          return;
        }
        try {
          const data = await P.apiFetch(`/exam/student/exams/${btn.dataset.launchExam}/start`, { method: "POST" });
          localStorage.setItem("examguard_token", data.access_token);
          localStorage.setItem("examguard_session_id", String(data.session_id));
          localStorage.setItem("examguard_proctor_config", JSON.stringify(data.proctor_config || {}));
          localStorage.setItem("examguard_exam_id", data.slug || String(data.exam_id || "exam_default"));
          if (portalSummary?.student) {
            if (portalSummary.student.roll_no) localStorage.setItem("examguard_roll_no", portalSummary.student.roll_no);
            if (portalSummary.student.name) localStorage.setItem("examguard_student_name", portalSummary.student.name);
          }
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
        <td>${r.results_published ? `${r.score} / ${r.max_marks}<br><small class="muted">✅ ${Number(r.correct_count ?? 0)} Sahi · ❌ ${Number(r.wrong_count ?? 0)} Galat</small>` : "Pending release"}</td>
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
