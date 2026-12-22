(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;
    let portalSummary = null;
  let activeExamTab = "available";
  let cachedResults = [];

  function openResultDetailModal(r) {
    const modal = document.getElementById("stuResultDetailModal");
    const titleEl = document.getElementById("stuResultModalTitle");
    const bodyEl = document.getElementById("stuResultModalBody");
    if (!modal || !bodyEl || !r) return;
    if (titleEl) titleEl.textContent = `📊 ${r.exam_title || "Exam Result"}`;
    const breakdown = Array.isArray(r.question_breakdown) ? r.question_breakdown : [];
    const headerHtml = `
      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(120px, 1fr)); gap:10px; margin-bottom:14px;">
        <div class="stat-card" style="padding:10px;"><div class="stat-title">Score</div><div class="stat-value" style="font-size:1.3rem;">${r.score ?? 0} / ${r.max_marks ?? 0}</div></div>
        <div class="stat-card" style="padding:10px;"><div class="stat-title">Percentage</div><div class="stat-value" style="font-size:1.3rem;">${r.percentage ?? r.score_percentage ?? 0}%</div></div>
        <div class="stat-card" style="padding:10px;"><div class="stat-title">Sahi / Galat</div><div class="stat-value" style="font-size:1.1rem;">✅ ${Number(r.correct_count ?? 0)} · ❌ ${Number(r.wrong_count ?? 0)}</div></div>
        <div class="stat-card" style="padding:10px;"><div class="stat-title">Skipped</div><div class="stat-value" style="font-size:1.3rem;">${Number(r.unanswered_count ?? 0)}</div></div>
      </div>
    `;
    const rowsHtml = breakdown.length
      ? breakdown.map((q) => {
          const qText = q.question || q.question_text || "";
          const chosen = q.your_option || q.selected_option || "";
          const chosenDisp = chosen ? `${chosen}${q.your_text ? ` (${q.your_text})` : ""}` : "—";
          const corrDisp = q.correct_option ? `${q.correct_option}${q.correct_text ? ` (${q.correct_text})` : ""}` : "—";
          return `
          <div style="padding:10px 12px; border:1px solid var(--line); border-radius:8px; margin-bottom:8px;">
            <div style="display:flex; justify-content:space-between; gap:8px; align-items:center;">
              <strong>Q${q.q_no || ""}. ${esc(qText)}</strong>
              <span class="portal-badge ${q.is_correct ? "ok" : chosen ? "danger" : "warn"}">
                ${q.is_correct ? "✅ Sahi" : chosen ? "❌ Galat" : "⏭️ Skipped"}
              </span>
            </div>
            <div class="muted" style="font-size:0.82rem; margin-top:4px;">
              Your Answer: <strong>${esc(chosenDisp)}</strong> · Correct Answer: <strong style="color:#10b981;">${esc(corrDisp)}</strong>
            </div>
          </div>
        `;
        }).join("")
      : '<p class="muted">Question-by-question answer sheet is not available for this exam yet.</p>';
    bodyEl.innerHTML = headerHtml + rowsHtml;
    modal.classList.add("open");
  }

  function renderOverviewResults(sessions) {
    const box = document.getElementById("studentOverviewResults");
    if (!box) return;
    if (!sessions || !sessions.length) {
      box.innerHTML = '<p class="muted">Aapne abhi tak koi exam submit nahi kiya hai. Upar se apna live exam start karein!</p>';
      return;
    }
    box.innerHTML = sessions.map((s, idx) => {
      const pct = s.percentage ?? s.score_percentage;
      const pctText = typeof pct === "number" ? `${pct}%` : "—";
      const scoreText = (s.score != null && s.max_marks != null)
        ? `${s.score} / ${s.max_marks}`
        : `${Number(s.correct_count ?? 0)} / ${Number(s.total_questions ?? 0)}`;
      const published = s.results_published !== false;
      const badgeCls = !published ? "warn" : s.passed === false ? "danger" : "ok";
      const badgeText = !published ? "PENDING" : s.status || (s.passed === false ? "NEEDS WORK" : "GRADED");
      return `
        <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px; border:1px solid var(--line); border-radius:10px; margin-bottom:10px; flex-wrap:wrap;">
          <div>
            <strong>${esc(s.exam_title || `Exam #${s.exam_id || s.session_id}`)}</strong>
            <span class="portal-badge ${badgeCls}" style="margin-left:8px;">${esc(badgeText)}</span>
            <div class="muted" style="font-size:0.84rem; margin-top:4px;">
              ${published
                ? `Score: <strong>${esc(scoreText)}</strong> (${esc(pctText)}) · ✅ ${Number(s.correct_count ?? 0)} Sahi · ❌ ${Number(s.wrong_count ?? 0)} Galat`
                : "Submitted — waiting for result publication"}
            </div>
          </div>
          ${published ? `<button type="button" class="button-secondary btn-sm" data-ov-view-result="${idx}">📋 View Answers</button>` : ""}
        </div>
      `;
    }).join("");
    box.querySelectorAll("[data-ov-view-result]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = sessions[Number(btn.dataset.ovViewResult)];
        if (item) openResultDetailModal(item);
      });
    });
  }

  function isMobileBrowser() {
    const ua = navigator.userAgent || "";
    return /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini|Mobile/i.test(ua) || (navigator.maxTouchPoints > 1 && Math.min(window.innerWidth, window.innerHeight) <= 820);
  }

  function isSafeExamBrowser() {
    const ua = navigator.userAgent || "";
    return (
      ua.includes("ExamGuardBrowser/1.0")
      || /\bSEB\b|SafeExamBrowser/i.test(ua)
      || Boolean(window.SafeExamBrowser)
      || Boolean(window.seb)
    );
  }

  function showStrictSebModal(exam) {
    let modal = document.getElementById("stuStrictSebModal");
    if (!modal) {
      modal = document.createElement("div");
      modal.id = "stuStrictSebModal";
      modal.className = "portal-modal-backdrop";
      document.body.appendChild(modal);
    }
    const examGuardExeUrl = "https://github.com/piyushbarnwal811-netizen/EXAMGUARD-AI/releases/download/v1.0.0/ExamGuard.Browser.exe";
    const examGuardLaunchUrl = `examguard://open?url=${encodeURIComponent(window.location.href)}`;
    const officialSebLaunchUrl = `${location.protocol === "https:" ? "sebs://" : "seb://"}${location.host}${location.pathname}${location.search}`;
    modal.innerHTML = `
      <div class="portal-modal">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <span class="portal-badge warn">🔒 STRICT MODE: SECURE BROWSER REQUIRED</span>
          <button type="button" class="button-secondary btn-sm" id="stuCloseSebModal">Close</button>
        </div>
        <h3 style="margin:6px 0;">${esc(exam.title)}</h3>
        <p class="muted" style="font-size:0.86rem; line-height:1.5;">
          This exam has <strong>Compulsory Secure Browser Mode</strong> enabled. Standard browsers are not permitted. Launch via ExamGuard Browser or Official Signed SEB below:
        </p>
        <div style="display:grid; gap:10px; margin-top:14px;">
          <a href="${esc(examGuardLaunchUrl)}" class="btn-glow" style="text-align:center; padding:12px; text-decoration:none;">🚀 Launch in ExamGuard Browser</a>
          <a href="${esc(examGuardExeUrl)}" target="_blank" rel="noopener" class="button button-secondary btn-sm" style="text-align:center; padding:10px;">⬇️ Download ExamGuard Browser (.exe)</a>
          <a href="${esc(officialSebLaunchUrl)}" class="btn-glow" style="text-align:center; padding:11px; text-decoration:none; background:linear-gradient(135deg,#0ea5e9,#10b981);">🛡️ Launch in Official Safe Exam Browser (SEB)</a>
          <a href="https://safeexambrowser.org/download_en.html" target="_blank" rel="noopener" class="button button-secondary btn-sm" style="text-align:center; padding:10px;">⬇️ Download Official Signed SEB (Windows 11 Safe)</a>
        </div>
      </div>
    `;
    modal.classList.add("open");
    modal.querySelector("#stuCloseSebModal")?.addEventListener("click", () => modal.classList.remove("open"));
  }

  function formatExamWindowText(ex) {
    const parts = [];
    if (ex.starts_at) {
      parts.push(`Starts: ${new Date(ex.starts_at).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })}`);
    }
    if (ex.ends_at) {
      parts.push(`Ends: ${new Date(ex.ends_at).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })}`);
    }
    return parts.join(" · ");
  }

  function isExamTimeExpired(ex) {
    if (!ex) return true;
    if (ex.is_time_over || ex.schedule_state === "ENDED" || String(ex.status || "").toUpperCase() === "ENDED") {
      return true;
    }
    if (ex.ends_at) {
      const endMs = Date.parse(ex.ends_at);
      if (Number.isFinite(endMs) && Date.now() > endMs) return true;
    }
    return false;
  }

  function renderExamCards(list, emptyMsg, allowStart) {
    if (!list || !list.length) {
      return `<p class="muted">${esc(emptyMsg)}</p>`;
    }
    return list.map((ex) => {
      const pc = ex.proctor_config || {};
      const expired = isExamTimeExpired(ex);
      const canStartNow = Boolean(allowStart) && !expired && ex.schedule_state !== "NOT_STARTED";
      const badges = [
        pc.strict_safe_browser ? '<span class="portal-badge warn" style="margin-left:6px;">🔒 ExamGuard Browser Compulsory</span>' : "",
        pc.block_mobile ? '<span class="portal-badge danger" style="margin-left:6px;">🚫📱 Desktop/Laptop Only</span>' : "",
      ].filter(Boolean).join(" ");
      const windowText = formatExamWindowText(ex);
      let statusBadgeCls = "warn";
      let statusBadgeText = ex.status || "SCHEDULED";
      if (ex.attempted || ex.display_status === "COMPLETED") {
        statusBadgeCls = "ok";
        statusBadgeText = "✅ Completed";
      } else if (expired) {
        statusBadgeCls = "danger";
        statusBadgeText = "⏰ Time Over (Closed)";
      } else if (ex.schedule_state === "NOT_STARTED" || ex.display_status === "UPCOMING") {
        statusBadgeCls = "warn";
        statusBadgeText = "📅 Upcoming";
      }
      return `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px; border:1px solid var(--line); border-radius:10px; margin-bottom:10px; flex-wrap:wrap;">
        <div>
          <strong>${esc(ex.title)}</strong>${badges}
          <div class="muted" style="font-size:0.84rem; margin-top:4px;">
            ${esc(ex.exam_mode)} · ${esc(ex.exam_type || "SCHEDULED")} · ${ex.duration_minutes} mins · Passing: ${ex.passing_marks || 0}
          </div>
          ${windowText ? `<div class="muted" style="font-size:0.78rem; margin-top:3px;">🕒 ${esc(windowText)}</div>` : ""}
          ${ex.instructions ? `<div class="muted" style="font-size:0.78rem; margin-top:4px;">${esc(ex.instructions)}</div>` : ""}
        </div>
        ${canStartNow
          ? `<button type="button" class="button btn-sm" data-launch-exam="${ex.id}" data-exam-ends-at="${esc(ex.ends_at || "")}">▶ Start Exam</button>`
          : `<span class="portal-badge ${statusBadgeCls}">${esc(statusBadgeText)}</span>`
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
        if (isExamTimeExpired(examObj)) {
          P.showToast("⏰ Exam ka time over ho chuka hai. Ab yeh start nahi hoga.", "warning");
          loadSummary().catch(() => {});
          return;
        }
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
          const resolvedSlug = data.slug || String(data.exam_id || "exam_default");
          localStorage.setItem("examguard_exam_id", resolvedSlug);
          localStorage.setItem("examguard_token_exam_id", resolvedSlug);
          if (portalSummary?.student) {
            if (portalSummary.student.roll_no) localStorage.setItem("examguard_roll_no", portalSummary.student.roll_no);
            if (portalSummary.student.name) localStorage.setItem("examguard_student_name", portalSummary.student.name);
          }
          window.location.href = data.launch_url;
        } catch (err) {
          P.showToast(err.message, "warning");
          if (String(err.message || "").includes("EXAM_ENDED")) {
            loadSummary().catch(() => {});
          }
        }
      });
    });
  }

  function renderExamTab() {
    if (!portalSummary) return;
    const holder = document.getElementById("studentExamTabList");
    const pastList = portalSummary.exams_past || portalSummary.exams_completed || [];
    if (activeExamTab === "available") {
      holder.innerHTML = renderExamCards(portalSummary.exams_available, "No live exams available right now.", true);
      wireStartButtons(holder);
    } else if (activeExamTab === "upcoming") {
      holder.innerHTML = renderExamCards(portalSummary.exams_upcoming, "No upcoming scheduled exams.", false);
    } else if (activeExamTab === "ongoing") {
      holder.innerHTML = renderExamCards((portalSummary.exams_ongoing || []).filter((x) => !isExamTimeExpired(x)), "No in-progress exam sessions.", true);
      wireStartButtons(holder);
    } else {
      holder.innerHTML = renderExamCards(pastList, "No past or completed exams recorded yet.", false);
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

    const ovUp = document.getElementById("studentOverviewUpcoming");
    if (ovUp) {
      ovUp.innerHTML = renderExamCards(portalSummary.exams_upcoming, "No upcoming scheduled exams.", false);
    }

    const ovPast = document.getElementById("studentOverviewPast");
    if (ovPast) {
      ovPast.innerHTML = renderExamCards(portalSummary.exams_past || portalSummary.exams_completed || [], "No past or time-over exams yet.", false);
    }

    renderOverviewResults(portalSummary.completed_sessions || []);

    const sharedEmail = portalSummary.shared_student_email || stu.shared_student_email || "";
    document.getElementById("stuProfileCard").innerHTML = `
      <div><strong>Name:</strong> ${esc(stu.name)}</div>
      <div style="margin-top:6px;"><strong>Roll Number:</strong> <code>${esc(stu.roll_no)}</code></div>
      <div style="margin-top:6px;"><strong>Coaching Shared Login Email:</strong> <code>${esc(sharedEmail || stu.email || "—")}</code></div>
      <div style="margin-top:6px;"><strong>Personal Email:</strong> ${esc(stu.email || "—")}</div>
      <div style="margin-top:6px;"><strong>Phone:</strong> ${esc(stu.phone || "—")}</div>
      <div style="margin-top:6px;"><strong>Institute:</strong> ${esc(portalSummary.institute_name || "—")}</div>
    `;
    renderExamTab();
  }

  async function loadResults() {
    const list = await P.apiFetch("/exam/student/results");
    cachedResults = Array.isArray(list) ? list : [];
    const tbody = document.getElementById("studentResultsTableBody");
    tbody.innerHTML = cachedResults.map((r, idx) => `
      <tr>
        <td><strong>${esc(r.exam_title)}</strong></td>
        <td><span class="portal-badge ${r.results_published ? "ok" : "warn"}">${esc(r.status)}</span></td>
        <td>${r.results_published ? `${r.score} / ${r.max_marks}<br><small class="muted">✅ ${Number(r.correct_count ?? 0)} Sahi · ❌ ${Number(r.wrong_count ?? 0)} Galat</small>` : "Pending release"}</td>
        <td>${r.results_published ? `${r.percentage}%` : "—"}</td>
        <td>${r.results_published ? `${r.trust_score}%` : "—"}</td>
        <td><small>${esc((r.submitted_at || "").slice(0, 19).replace("T", " "))}</small></td>
        <td>${r.results_published ? `<button type="button" class="button-secondary btn-sm" data-stu-view-result="${idx}">📋 View Answers</button>` : "—"}</td>
      </tr>
    `).join("") || '<tr><td colspan="7" class="muted">No exam submissions yet.</td></tr>';
    tbody.querySelectorAll("[data-stu-view-result]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = cachedResults[Number(btn.dataset.stuViewResult)];
        if (item) openResultDetailModal(item);
      });
    });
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

    document.getElementById("stuResultModalClose")?.addEventListener("click", () => {
      document.getElementById("stuResultDetailModal")?.classList.remove("open");
    });
    document.getElementById("stuGoAllResultsBtn")?.addEventListener("click", () => {
      document.querySelector('[data-section="results"]')?.click();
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

    let scheduleRefreshInFlight = false;
    window.setInterval(() => {
      if (!portalSummary || scheduleRefreshInFlight) return;
      const nowMs = Date.now();
      const shouldTransition =
        (portalSummary.exams_available || []).some((ex) => ex.ends_at && nowMs > Date.parse(ex.ends_at)) ||
        (portalSummary.exams_ongoing || []).some((ex) => ex.ends_at && nowMs > Date.parse(ex.ends_at)) ||
        (portalSummary.exams_upcoming || []).some((ex) => ex.starts_at && nowMs >= Date.parse(ex.starts_at));
      if (shouldTransition) {
        scheduleRefreshInFlight = true;
        loadSummary()
          .catch(() => {})
          .finally(() => {
            setTimeout(() => { scheduleRefreshInFlight = false; }, 3000);
          });
      }
    }, 2000);
  });
})();
