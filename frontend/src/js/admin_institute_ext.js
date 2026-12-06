(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;

  async function loadInstituteOverview() {
    if (!P.getToken()) return;
    try {
      const d = await P.apiFetch("/admin/dashboard");
      const k = d.kpis;
      document.getElementById("instKpiGrid").innerHTML = [
        { l: "Students", v: `${k.total_students} / ${d.institute.max_students}` },
        { l: "Teachers / Invigilators", v: `${k.total_teachers} / ${k.total_invigilators}` },
        { l: "Exams", v: `${k.total_exams} (${k.active_exams} live)` },
        { l: "Total Attempts", v: k.total_attempts },
        { l: "Average Score", v: `${k.average_score_pct}%` },
        { l: "Completion Rate", v: `${k.completion_rate_pct}%` },
        { l: "Flagged Alerts", v: k.flagged_violations },
      ].map((c) => `<div class="stat-card"><div class="stat-title">${esc(c.l)}</div><div class="stat-value" style="font-size:1.35rem;">${esc(c.v)}</div></div>`).join("");

      P.renderBarChart(document.getElementById("instExamPerfChart"), d.charts.exam_performance || [], "exam_title", "avg_pct", "%");

      document.getElementById("instTopPerformers").innerHTML = (d.top_performers || []).map((s) => `
        <div>• <strong>${esc(s.name)}</strong> (${esc(s.roll_no || "")}) — <strong>${s.score_pct}%</strong></div>
      `).join("") || '<span class="muted">No evaluated submissions yet.</span>';

      document.getElementById("instAttentionList").innerHTML = (d.attention_needed || []).map((s) => `
        <div>• <strong>${esc(s.name)}</strong> — Score ${s.score_pct}%, Trust ${s.trust_score}%</div>
      `).join("") || '<span class="muted">No flagged candidates.</span>';
    } catch (_err) {
      // ignore if user not logged in yet
    }
  }

  async function loadAcademicsAndStaff() {
    const [courses, subjects, batches, staff, assigns, parentLinks, students] = await Promise.all([
      P.apiFetch("/admin/courses"),
      P.apiFetch("/admin/subjects"),
      P.apiFetch("/admin/batches"),
      P.apiFetch("/admin/staff"),
      P.apiFetch("/admin/teacher-assignments"),
      P.apiFetch("/admin/parent-links"),
      P.apiFetch("/admin/students").catch(() => []),
    ]);

    const cOpts = '<option value="">Optional</option>' + courses.map((c) => `<option value="${c.id}">${esc(c.name)} (${esc(c.code)})</option>`).join("");
    const bOpts = '<option value="">Optional</option>' + batches.map((b) => `<option value="${b.id}">${esc(b.name)}</option>`).join("");
    const sOpts = '<option value="">Optional</option>' + subjects.map((s) => `<option value="${s.id}">${esc(s.name)}</option>`).join("");

    ["instStuCourseSelect", "instSubCourseSelect", "instBatCourseSelect", "instTaCourseSelect"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.innerHTML = cOpts;
    });
    ["instStuBatchSelect", "instTaBatchSelect", "instExBatchSelect"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.innerHTML = bOpts;
    });
    const taSub = document.getElementById("instTaSubjectSelect");
    if (taSub) taSub.innerHTML = sOpts;

    document.getElementById("instAcademicSummary").innerHTML = `
      <div><strong>Courses (${courses.length}):</strong> ${courses.map((c) => esc(c.name)).join(", ") || "None"}</div>
      <div style="margin-top:4px;"><strong>Subjects (${subjects.length}):</strong> ${subjects.map((s) => esc(s.name)).join(", ") || "None"}</div>
      <div style="margin-top:4px;"><strong>Batches (${batches.length}):</strong> ${batches.map((b) => esc(b.name)).join(", ") || "None"}</div>
    `;

    const teachers = staff.filter((x) => x.role === "TEACHER");
    const invigs = staff.filter((x) => x.role === "INVIGILATOR");
    const taSel = document.getElementById("instTaTeacherSelect");
    if (taSel) taSel.innerHTML = teachers.map((t) => `<option value="${t.user_id}">${esc(t.full_name)} (${esc(t.email)})</option>`).join("") || '<option value="">Add a teacher first</option>';
    const invSel = document.getElementById("instExInvigSelect");
    if (invSel) invSel.innerHTML = '<option value="">Optional</option>' + invigs.map((i) => `<option value="${i.user_id}">${esc(i.full_name)}</option>`).join("");

    document.getElementById("instStaffTableWrap").innerHTML = staff.map((s) => `
      <div style="padding:6px 0; border-bottom:1px solid rgba(148,163,184,0.12); display:flex; justify-content:space-between;">
        <span><strong>${esc(s.full_name)}</strong> (${esc(s.email)})</span>
        <span class="portal-badge">${esc(s.role)}</span>
      </div>
    `).join("") || "No staff accounts yet.";

    document.getElementById("instTaList").innerHTML = assigns.map((a) => `
      <div style="display:flex; justify-content:space-between; padding:4px 0;">
        <span>${esc(a.teacher_name)} (Course:${a.course_id || "-"} / Subj:${a.subject_id || "-"} / Batch:${a.batch_id || "-"})</span>
        <button type="button" class="button-danger btn-sm" data-del-ta="${a.id}">✕</button>
      </div>
    `).join("") || "No teacher assignments yet.";

    document.querySelectorAll("[data-del-ta]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await P.apiFetch(`/admin/teacher-assignments/${btn.dataset.delTa}`, { method: "DELETE" });
        loadAcademicsAndStaff();
      });
    });

    const pStuSel = document.getElementById("instParentStudentSelect");
    if (pStuSel) {
      pStuSel.innerHTML = (students || []).map((st) => `<option value="${st.id}">${esc(st.name)} (${esc(st.roll_no || "")})</option>`).join("");
    }
    document.getElementById("instParentLinksList").innerHTML = parentLinks.map((pl) => `
      <div>• Parent <strong>${esc(pl.parent_name)}</strong> (${esc(pl.parent_email)}) → ${esc(pl.student_name)}</div>
    `).join("") || "No parent links configured.";
  }

  async function loadInstituteExams() {
    const exams = await P.apiFetch("/admin/exams");
    document.getElementById("instExamsTableBody").innerHTML = exams.map((ex) => {
      const pc = ex.proctor_config || {};
      const secBadges = [
        pc.strict_safe_browser ? '<span class="portal-badge warn">🔒 SEB Strict</span>' : "",
        pc.block_mobile ? '<span class="portal-badge danger">💻 PC Only</span>' : "",
      ].filter(Boolean).join(" ");
      return `
      <tr>
        <td><strong>${esc(ex.title)}</strong><br><small class="muted"><code>${esc(ex.slug)}</code></small></td>
        <td>${esc(ex.exam_type)} · ${esc(ex.exam_mode)}<br>${secBadges}</td>
        <td>${ex.duration_minutes}m · Pass:${ex.passing_marks} · Neg:${ex.negative_marking}</td>
        <td><span class="portal-badge ${ex.status === "LIVE" ? "ok" : ""}">${esc(ex.status)}</span></td>
        <td>${ex.results_published ? "Published" : "Hidden"}</td>
        <td style="display:flex; gap:6px; flex-wrap:wrap;">
          <button type="button" class="button-secondary btn-sm" data-ex-toggle="${ex.id}" data-next="${ex.status === "LIVE" ? "ENDED" : "LIVE"}">${ex.status === "LIVE" ? "End Exam" : "Go Live"}</button>
          <button type="button" class="button-secondary btn-sm" data-ex-analytics="${ex.id}">Analytics</button>
          <a class="button-secondary btn-sm" target="_blank" href="${P.resolveApiBase()}/admin/exams/${ex.id}/report-card">Report</a>
        </td>
      </tr>
    `;
    }).join("") || '<tr><td colspan="6" class="muted">No exams created yet.</td></tr>';

    document.querySelectorAll("[data-ex-toggle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await P.apiFetch(`/admin/exams/${btn.dataset.exToggle}/status`, {
          method: "PATCH",
          body: JSON.stringify({ status: btn.dataset.next }),
        });
        P.showToast("Exam status updated.", "success");
        loadInstituteExams();
      });
    });

    document.querySelectorAll("[data-ex-analytics]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const d = await P.apiFetch(`/admin/exams/${btn.dataset.exAnalytics}/analytics`);
        const box = document.getElementById("instExamAnalyticsBox");
        box.style.display = "block";
        box.innerHTML = `<h3 style="margin-top:0;">${esc(d.exam.title)} — Rank List &amp; Question Accuracy (${d.total_candidates} candidates)</h3>` +
          ((d.rank_list || []).map((r) => `<div>#${r.rank} <strong>${esc(r.name)}</strong> (${esc(r.roll_no || "")}) — ${r.score}/${r.max_marks} (${r.percentage}%)</div>`).join("") || '<p class="muted">No submissions recorded.</p>');
      });
    });
  }

  async function loadInstituteSettingsAndBilling() {
    const [s, sub, tickets] = await Promise.all([
      P.apiFetch("/admin/settings"),
      P.apiFetch("/admin/subscription"),
      P.apiFetch("/admin/support-tickets"),
    ]);
    document.getElementById("instSetPolicy").value = s.result_release_policy || "IMMEDIATE";
    document.getElementById("instSetRetention").value = s.evidence_retention_days || 90;
    document.getElementById("instSetParentPortal").checked = Boolean(s.enable_parent_portal);
    document.getElementById("instSetTeacherPub").checked = Boolean(s.allow_teacher_result_publish);
    document.getElementById("instSetAiDebug").checked = Boolean(s.allow_ai_debugger_in_exam);

    const cs = sub.current_subscription || {};
    document.getElementById("instSubscriptionBox").innerHTML = `
      <div><strong>Plan:</strong> ${esc(cs.plan_name)} <span class="portal-badge ok">${esc(cs.status)}</span></div>
      <div style="margin-top:4px;"><strong>Limits:</strong> ${sub.limits.max_students} Students · ${sub.limits.max_teachers} Teachers · ${sub.limits.max_exams} Exams</div>
      <div style="margin-top:4px;"><strong>Razorpay Online Checkout:</strong> ${sub.razorpay_configured ? "Ready" : "Not configured on platform (contact Super Admin)"}</div>
    `;

    document.getElementById("instSupportTicketList").innerHTML = tickets.map((t) => `
      <div>• [${esc(t.status)}] <strong>${esc(t.subject)}</strong> ${t.resolution_notes ? "— " + esc(t.resolution_notes) : ""}</div>
    `).join("") || "No support tickets submitted yet.";
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const role = localStorage.getItem("user_role");
    const isSuper = localStorage.getItem("examguard_is_super_admin") === "true";
    if (P.getToken()) {
      if (isSuper || role === "admin") {
        // Super admins belong on super-admin.html unless inspecting legacy admin.html intentionally
      } else if (role === "teacher" || role === "invigilator" || role === "parent" || role === "student") {
        window.location.replace(P.redirectUrlForRole(role, false));
        return;
      }
    }

    document.querySelectorAll(".admin-tab-btn[data-admin-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const t = btn.dataset.adminTab;
        if (t === "inst-overview") loadInstituteOverview();
        if (t === "inst-academics") loadAcademicsAndStaff();
        if (t === "inst-exams") { loadAcademicsAndStaff(); loadInstituteExams(); }
        if (t === "inst-settings") loadInstituteSettingsAndBilling();
      });
    });

    document.getElementById("instAddStudentForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const res = await P.apiFetch("/admin/students", {
        method: "POST",
        body: JSON.stringify({
          roll_no: f.roll_no.value,
          name: f.name.value,
          email: f.email.value,
          phone: f.phone.value || null,
          course_id: f.course_id.value ? Number(f.course_id.value) : null,
          batch_id: f.batch_id.value ? Number(f.batch_id.value) : null,
        }),
      });
      f.reset();
      document.getElementById("instAddStuStatus").textContent = `Student added! Generated 6-digit PIN: ${res.generated_pin}`;
      P.showToast("Student created successfully.", "success");
    });

    document.getElementById("instCourseForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/courses", { method: "POST", body: JSON.stringify({ name: f.name.value, code: f.code.value }) });
      f.reset();
      loadAcademicsAndStaff();
    });
    document.getElementById("instSubjectForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/subjects", { method: "POST", body: JSON.stringify({ name: f.name.value, course_id: f.course_id.value ? Number(f.course_id.value) : null }) });
      f.reset();
      loadAcademicsAndStaff();
    });
    document.getElementById("instBatchForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/batches", { method: "POST", body: JSON.stringify({ name: f.name.value, course_id: f.course_id.value ? Number(f.course_id.value) : null }) });
      f.reset();
      loadAcademicsAndStaff();
    });

    document.getElementById("instAddStaffForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/staff", {
        method: "POST",
        body: JSON.stringify({ full_name: f.full_name.value, email: f.email.value, password: f.password.value, role: f.role.value }),
      });
      f.reset();
      P.showToast("Staff account added.", "success");
      loadAcademicsAndStaff();
    });

    document.getElementById("instTeacherAssignForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/teacher-assignments", {
        method: "POST",
        body: JSON.stringify({
          user_id: Number(f.user_id.value),
          course_id: f.course_id.value ? Number(f.course_id.value) : null,
          subject_id: f.subject_id.value ? Number(f.subject_id.value) : null,
          batch_id: f.batch_id.value ? Number(f.batch_id.value) : null,
        }),
      });
      P.showToast("Teacher assigned.", "success");
      loadAcademicsAndStaff();
    });

    document.getElementById("instParentLinkForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/parent-links", {
        method: "POST",
        body: JSON.stringify({
          parent_name: f.parent_name.value,
          parent_email: f.parent_email.value,
          parent_password: f.parent_password.value,
          student_id: Number(f.student_id.value),
        }),
      });
      f.reset();
      P.showToast("Parent account linked.", "success");
      loadAcademicsAndStaff();
    });

    document.getElementById("instPresetNormalBtn")?.addEventListener("click", () => {
      const f = document.getElementById("instExamManageForm");
      if (!f) return;
      if (f.strict_safe_browser) f.strict_safe_browser.checked = false;
      if (f.block_mobile) f.block_mobile.checked = false;
      P.showToast("Normal Mode selected: Mobile + Laptop allowed.", "info");
    });
    document.getElementById("instPresetStrictBtn")?.addEventListener("click", () => {
      const f = document.getElementById("instExamManageForm");
      if (!f) return;
      if (f.strict_safe_browser) f.strict_safe_browser.checked = true;
      if (f.block_mobile) f.block_mobile.checked = true;
      P.showToast("Strict Mode selected: SEB Compulsory + Mobile Blocked.", "warning");
    });

    document.getElementById("instExamManageForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/exams", {
        method: "POST",
        body: JSON.stringify({
          title: f.title.value,
          exam_mode: f.exam_mode.value,
          exam_type: f.exam_type.value,
          duration_minutes: Number(f.duration_minutes.value || 60),
          passing_marks: Number(f.passing_marks.value || 0),
          negative_marking: Number(f.negative_marking.value || 0),
          max_attempts: Number(f.max_attempts.value || 1),
          status: f.status.value,
          batch_id: f.batch_id.value ? Number(f.batch_id.value) : null,
          batch_ids: f.batch_id.value ? [Number(f.batch_id.value)] : [],
          invigilator_user_ids: f.invigilator_user_id.value ? [Number(f.invigilator_user_id.value)] : [],
          randomize_questions: f.randomize_questions.checked,
          randomize_options: f.randomize_options.checked,
          proctor_config: {
            webcam: f.proctor_webcam.checked,
            fullscreen: f.proctor_fullscreen.checked,
            tab_switch: f.proctor_fullscreen.checked,
            strict_safe_browser: Boolean(f.strict_safe_browser?.checked),
            block_mobile: Boolean(f.block_mobile?.checked),
          },
        }),
      });
      f.reset();
      P.showToast("Examination created and scheduled.", "success");
      loadInstituteExams();
    });

    document.getElementById("instSettingsForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      await P.apiFetch("/admin/settings", {
        method: "PUT",
        body: JSON.stringify({
          result_release_policy: document.getElementById("instSetPolicy").value,
          evidence_retention_days: Number(document.getElementById("instSetRetention").value || 90),
          enable_parent_portal: document.getElementById("instSetParentPortal").checked,
          allow_teacher_result_publish: document.getElementById("instSetTeacherPub").checked,
          allow_ai_debugger_in_exam: document.getElementById("instSetAiDebug").checked,
        }),
      });
      P.showToast("Institute settings saved.", "success");
    });

    document.getElementById("instSupportTicketForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/admin/support-tickets", {
        method: "POST",
        body: JSON.stringify({ category: f.category.value, subject: f.subject.value, description: f.description.value }),
      });
      f.reset();
      P.showToast("Support ticket submitted to platform team.", "success");
      loadInstituteSettingsAndBilling();
    });
  });
})();
