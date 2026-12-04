(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;

  async function loadChildProgress(studentId) {
    if (!studentId) return;
    const d = await P.apiFetch(`/parent/children/${studentId}/progress`);
    document.getElementById("parentUpcomingExams").innerHTML = (d.upcoming_exams || []).map((ex) => `
      <div>• <strong>${esc(ex.title)}</strong> (${esc(ex.status)}) ${ex.starts_at ? "· " + esc(ex.starts_at.slice(0, 16)) : ""}</div>
    `).join("") || '<span class="muted">No upcoming examinations scheduled.</span>';

    document.getElementById("parentResultsBody").innerHTML = (d.published_results || []).map((r) => `
      <tr>
        <td><strong>${esc(r.exam_title)}</strong></td>
        <td><span class="portal-badge ok">${esc(r.status)}</span></td>
        <td>${r.score} / ${r.max_marks}</td>
        <td><small>${esc((r.submitted_at || "").slice(0, 19).replace("T", " "))}</small></td>
      </tr>
    `).join("") || '<tr><td colspan="4" class="muted">No published results yet.</td></tr>';
  }

  async function loadDashboard() {
    try {
      const d = await P.apiFetch("/parent/dashboard");
      const children = d.children || [];
      document.getElementById("parentChildrenList").innerHTML = children.map((c) => `
        <div style="padding:10px; border:1px solid var(--line); border-radius:8px; margin-bottom:8px;">
          <strong>${esc(c.name)}</strong> (${esc(c.roll_no || "")}) · <span class="portal-badge">${esc(c.relationship)}</span>
        </div>
      `).join("") || '<p class="muted">No verified linked students yet. Contact your institute administrator.</p>';

      document.getElementById("parentAnnouncementsList").innerHTML = (d.announcements || []).map((a) => `
        <div style="margin-bottom:8px;"><strong>${esc(a.title)}</strong><div class="muted">${esc(a.message)}</div></div>
      `).join("") || '<span class="muted">No announcements.</span>';

      const sel = document.getElementById("parentChildSelect");
      sel.innerHTML = children.map((c) => `<option value="${c.student_id}">${esc(c.name)} (${esc(c.roll_no)})</option>`).join("");
      if (children.length) {
        loadChildProgress(children[0].student_id);
      }
    } catch (err) {
      if (err.status === 403) {
        document.getElementById("parentPortalDisabledBanner").style.display = "block";
      } else {
        P.showToast(err.message, "warning");
      }
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const me = await P.requireSession(["parent"]);
    if (!me) return;
    document.getElementById("parentIdentity").textContent = `${me.user?.full_name || me.subject} · ${me.institute?.name || "Institute"}`;
    P.wireShellControls();
    document.getElementById("parentChildSelect").addEventListener("change", (e) => loadChildProgress(e.target.value));
    document.getElementById("parentChangePwForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/auth/change-password", {
        method: "POST",
        body: JSON.stringify({ current_password: f.current_password.value, new_password: f.new_password.value }),
      });
      f.reset();
      P.showToast("Password updated.", "success");
    });
    loadDashboard();
  });
})();
