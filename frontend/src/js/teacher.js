(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;
  let cachedQuestions = [];

  async function loadDashboard() {
    const d = await P.apiFetch("/teacher/dashboard");
    const k = d.kpis;
    document.getElementById("tKpiGrid").innerHTML = [
      { l: "Assigned Courses / Batches", v: `${k.assigned_courses} / ${k.assigned_batches}` },
      { l: "Assigned Students", v: k.assigned_students },
      { l: "My Exams", v: `${k.total_exams} (${k.active_exams} live)` },
      { l: "Pending Evaluations", v: k.pending_evaluations },
      { l: "Class Avg Score", v: k.class_average_pct != null ? `${k.class_average_pct}%` : "—" },
    ].map((c) => `<div class="stat-card"><div class="stat-title">${esc(c.l)}</div><div class="stat-value" style="font-size:1.5rem;">${esc(c.v)}</div></div>`).join("");

    document.getElementById("tRecentExamsBody").innerHTML = (d.recent_exams || []).map((ex) => `
      <tr>
        <td><strong>${esc(ex.title)}</strong></td>
        <td>${esc(ex.exam_type)}</td>
        <td>${esc(ex.exam_mode)}</td>
        <td><span class="portal-badge ${ex.status === "LIVE" ? "ok" : ""}">${esc(ex.status)}</span></td>
        <td>${ex.results_published ? "Published" : "Pending"}</td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No exams assigned yet.</td></tr>';
  }

  async function loadClasses() {
    const d = await P.apiFetch("/teacher/my-classes");
    document.getElementById("tCoursesList").innerHTML = (d.courses || []).map((c) => `<div>• <strong>${esc(c.name)}</strong> (${esc(c.code)})</div>`).join("") || '<span class="muted">No courses assigned.</span>';
    document.getElementById("tSubjectsList").innerHTML = (d.subjects || []).map((s) => `<div>• <strong>${esc(s.name)}</strong></div>`).join("") || '<span class="muted">No subjects assigned.</span>';
    document.getElementById("tBatchesList").innerHTML = (d.batches || []).map((b) => `<div>• <strong>${esc(b.name)}</strong> <small class="muted">${esc(b.timings || "")}</small></div>`).join("") || '<span class="muted">No batches assigned.</span>';

    const sel = document.getElementById("tExamBatchSelect");
    if (sel) {
      sel.innerHTML = '<option value="">Select Batch (optional)</option>' + (d.batches || []).map((b) => `<option value="${b.id}">${esc(b.name)}</option>`).join("");
    }

    document.getElementById("tStudentsBody").innerHTML = (d.students || []).map((st) => `
      <tr>
        <td><code>${esc(st.roll_no || "—")}</code></td>
        <td><strong>${esc(st.name)}</strong></td>
        <td>${esc(st.email)}</td>
        <td>${st.batch_id || "—"}</td>
        <td><span class="portal-badge ok">${esc(st.status)}</span></td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No students in your assigned batches.</td></tr>';
  }

  async function loadQuestions() {
    const q = encodeURIComponent(document.getElementById("tQSearch").value.trim());
    cachedQuestions = await P.apiFetch(`/teacher/questions?search=${q}`);
    document.getElementById("tQuestionsBody").innerHTML = cachedQuestions.map((item) => `
      <tr>
        <td>${esc(item.question_text)}</td>
        <td>${esc(item.subject_name || "—")} / ${esc(item.topic || "—")}</td>
        <td>${esc(item.difficulty)}</td>
        <td><strong>${esc(item.correct_option)}</strong></td>
        <td style="display:flex; gap:6px;">
          <button type="button" class="button-secondary btn-sm" data-tq-edit="${item.id}">Edit</button>
          <button type="button" class="button-danger btn-sm" data-tq-del="${item.id}">Delete</button>
        </td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No questions created yet.</td></tr>';

    document.querySelectorAll("[data-tq-edit]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = cachedQuestions.find((x) => x.id === Number(btn.dataset.tqEdit));
        if (!item) return;
        const f = document.getElementById("tQuestionForm");
        document.getElementById("tEditQId").value = item.id;
        f.question_text.value = item.question_text;
        f.option_a.value = item.option_a;
        f.option_b.value = item.option_b;
        f.option_c.value = item.option_c;
        f.option_d.value = item.option_d;
        f.correct_option.value = item.correct_option;
        f.subject_name.value = item.subject_name || "";
        f.topic.value = item.topic || "";
        f.difficulty.value = item.difficulty || "Medium";
        f.marks.value = item.marks;
        f.negative_marks.value = item.negative_marks;
      });
    });

    document.querySelectorAll("[data-tq-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await P.apiFetch(`/teacher/questions/${btn.dataset.tqDel}`, { method: "DELETE" });
          P.showToast("Question deleted.", "success");
          loadQuestions();
        } catch (err) {
          P.showToast(err.message, "warning");
        }
      });
    });
  }

  async function loadExams() {
    const list = await P.apiFetch("/teacher/exams");
    document.getElementById("tExamsBody").innerHTML = list.map((ex) => {
      const pc = ex.proctor_config || {};
      const badges = [
        pc.strict_safe_browser ? '<span class="portal-badge warn">🔒 ExamGuard Browser</span>' : "",
        pc.block_mobile ? '<span class="portal-badge danger">💻 PC Only</span>' : "",
      ].filter(Boolean).join(" ");
      return `
      <tr>
        <td><strong>${esc(ex.title)}</strong><br>${badges}</td>
        <td>${esc(ex.exam_mode)} · ${esc(ex.exam_type)}</td>
        <td>${ex.duration_minutes} mins</td>
        <td><span class="portal-badge ${ex.status === "LIVE" ? "ok" : ""}">${esc(ex.status)}</span></td>
        <td>
          <button type="button" class="button-secondary btn-sm" data-t-pub="${ex.id}" data-next="${!ex.results_published}">
            ${ex.results_published ? "Hide Results" : "Publish Results"}
          </button>
        </td>
      </tr>
    `;
    }).join("") || '<tr><td colspan="5" class="muted">No exams found.</td></tr>';

    document.querySelectorAll("[data-t-pub]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await P.apiFetch(`/teacher/exams/${btn.dataset.tPub}/publish-results?publish=${btn.dataset.next}`, { method: "PATCH" });
          P.showToast("Result publication status updated.", "success");
          loadExams();
        } catch (err) {
          P.showToast(err.message, "warning");
        }
      });
    });
  }

  async function loadSubmissions() {
    const list = await P.apiFetch("/teacher/submissions");
    document.getElementById("tSubmissionsBody").innerHTML = list.map((s) => `
      <tr>
        <td>${esc(s.exam_title)}</td>
        <td><strong>${esc(s.student_name)}</strong> <small class="muted">(${esc(s.roll_no || "")})</small></td>
        <td><span class="portal-badge">${esc(s.status)}</span></td>
        <td>${s.score} / ${s.max_marks}</td>
        <td>${s.trust_score}%</td>
        <td><button type="button" class="button-secondary btn-sm" data-eval-sess="${s.session_id}">Add Feedback</button></td>
      </tr>
    `).join("") || '<tr><td colspan="6" class="muted">No submissions recorded for your batches yet.</td></tr>';

    document.querySelectorAll("[data-eval-sess]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const fb = window.prompt("Enter evaluation feedback for student:");
        if (!fb) return;
        await P.apiFetch(`/teacher/submissions/${btn.dataset.evalSess}/evaluate`, {
          method: "POST",
          body: JSON.stringify({ feedback: fb }),
        });
        P.showToast("Feedback saved and student notified.", "success");
        loadSubmissions();
      });
    });
  }

  async function loadAnalytics() {
    const d = await P.apiFetch("/teacher/analytics");
    P.renderBarChart(document.getElementById("tTopicChart"), d.topic_performance || [], "topic", "accuracy_pct", "%");
  }

  const sectionLoaders = {
    overview: loadDashboard,
    classes: loadClasses,
    questions: loadQuestions,
    exams: async () => { await loadClasses(); await loadExams(); },
    evaluations: loadSubmissions,
    analytics: loadAnalytics,
  };

  document.addEventListener("DOMContentLoaded", async () => {
    const me = await P.requireSession(["teacher", "coaching_admin", "institute_admin", "super_admin"]);
    if (!me) return;
    document.getElementById("teacherIdentity").textContent = `${me.user?.full_name || me.subject} · ${me.institute?.name || "Institute"}`;

    P.wireShellControls((sec) => {
      if (sectionLoaders[sec]) sectionLoaders[sec]();
    });

    document.getElementById("tQFilterBtn").addEventListener("click", loadQuestions);
    document.getElementById("tResetQForm").addEventListener("click", () => {
      document.getElementById("tEditQId").value = "";
      document.getElementById("tQuestionForm").reset();
    });

    document.getElementById("tQuestionForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const editId = document.getElementById("tEditQId").value;
      const payload = {
        question_text: f.question_text.value,
        option_a: f.option_a.value,
        option_b: f.option_b.value,
        option_c: f.option_c.value,
        option_d: f.option_d.value,
        correct_option: f.correct_option.value,
        subject_name: f.subject_name.value || null,
        topic: f.topic.value || null,
        difficulty: f.difficulty.value,
        marks: Number(f.marks.value || 1),
        negative_marks: Number(f.negative_marks.value || 0),
      };
      if (editId) {
        await P.apiFetch(`/teacher/questions/${editId}`, { method: "PUT", body: JSON.stringify(payload) });
      } else {
        await P.apiFetch("/teacher/questions", { method: "POST", body: JSON.stringify(payload) });
      }
      document.getElementById("tEditQId").value = "";
      f.reset();
      P.showToast("Question saved.", "success");
      loadQuestions();
    });

    document.getElementById("tPresetNormalBtn")?.addEventListener("click", () => {
      const f = document.getElementById("tExamForm");
      if (!f) return;
      if (f.strict_safe_browser) f.strict_safe_browser.checked = false;
      if (f.block_mobile) f.block_mobile.checked = false;
      P.showToast("Normal Mode selected: Mobile + Laptop allowed.", "info");
    });
    document.getElementById("tPresetStrictBtn")?.addEventListener("click", () => {
      const f = document.getElementById("tExamForm");
      if (!f) return;
      if (f.strict_safe_browser) f.strict_safe_browser.checked = true;
      if (f.block_mobile) f.block_mobile.checked = true;
      P.showToast("Strict Mode selected: ExamGuard Browser Compulsory + Mobile Blocked.", "warning");
    });

    document.getElementById("tExamForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const startsIso = f.starts_at?.value ? new Date(f.starts_at.value).toISOString() : null;
      const endsIso = f.ends_at?.value ? new Date(f.ends_at.value).toISOString() : null;
      if (startsIso && endsIso && new Date(endsIso) <= new Date(startsIso)) {
        P.showToast("End / Last Time must be strictly after Start Window.", "warning");
        return;
      }
      await P.apiFetch("/teacher/exams", {
        method: "POST",
        body: JSON.stringify({
          title: f.title.value,
          exam_mode: f.exam_mode.value,
          exam_type: f.exam_type.value,
          batch_id: f.batch_id.value ? Number(f.batch_id.value) : null,
          duration_minutes: Number(f.duration_minutes.value || 60),
          starts_at: startsIso,
          ends_at: endsIso,
          passing_marks: Number(f.passing_marks.value || 0),
          negative_marking: Number(f.negative_marking.value || 0),
          status: f.status.value,
          proctor_config: {
            webcam: Boolean(f.proctor_webcam?.checked),
            fullscreen: Boolean(f.proctor_fullscreen?.checked),
            tab_switch: Boolean(f.proctor_fullscreen?.checked),
            strict_safe_browser: Boolean(f.strict_safe_browser?.checked),
            block_mobile: Boolean(f.block_mobile?.checked),
          },
        }),
      });
      f.reset();
      P.showToast("Examination created.", "success");
      loadExams();
    });

    document.getElementById("tExportCsvBtn").addEventListener("click", async () => {
      const url = P.resolveApiBase() + "/teacher/analytics/export";
      const resp = await fetch(url, { headers: { Authorization: "Bearer " + P.getToken() } });
      const blob = await resp.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "teacher_topic_analytics.csv";
      a.click();
    });

    document.getElementById("tChangePwForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/auth/change-password", {
        method: "POST",
        body: JSON.stringify({ current_password: f.current_password.value, new_password: f.new_password.value }),
      });
      f.reset();
      P.showToast("Password changed successfully.", "success");
    });

    loadDashboard();
  });
})();
