(function () {
  "use strict";
  const P = window.ExamGuardPortal;
  const esc = P.escapeHtml;
  let cachedPlans = [];
  let cachedCreditRows = [];

  function formatExpiryDate(iso) {
    if (!iso) return "No Expiry";
    try {
      return new Date(iso).toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
    } catch {
      return String(iso).slice(0, 10);
    }
  }

  function creditStatusBadgeClass(statusText) {
    if (statusText === "Active") return "ok";
    if (statusText === "Limit Reached") return "warn";
    return "danger";
  }

  async function loadCreditsUsage() {
    const search = encodeURIComponent(document.getElementById("saCreditsSearch")?.value.trim() || "");
    const statusFilter = encodeURIComponent(document.getElementById("saCreditsStatusFilter")?.value || "");
    const data = await P.apiFetch(`/super-admin/coaching-usage?search=${search}&status_filter=${statusFilter}`);
    const s = data.summary || {};
    cachedCreditRows = data.institutes || [];

    const kpiEl = document.getElementById("saCreditsKpiGrid");
    if (kpiEl) {
      kpiEl.innerHTML = [
        { label: "Total Institutes", val: s.total_institutes || 0, sub: `${s.active_count || 0} active` },
        { label: "Total Credits Allocated", val: s.total_credits_allocated || 0, sub: `${s.total_tests_used || 0} used` },
        { label: "Remaining Credits Pool", val: s.total_remaining_credits || 0, sub: "Across coachings" },
        { label: "Blocked / Attention", val: (s.limit_reached_count || 0) + (s.expired_count || 0), sub: `${s.limit_reached_count || 0} limit · ${s.expired_count || 0} expired` },
      ].map((c) => `
        <div class="stat-card">
          <div class="stat-header"><span class="stat-title">${esc(c.label)}</span></div>
          <div class="stat-value">${esc(c.val)}</div>
          <div class="stat-sub">${esc(c.sub)}</div>
        </div>
      `).join("");
    }

    const tbody = document.getElementById("saCreditsTableBody");
    if (!tbody) return;
    tbody.innerHTML = cachedCreditRows.map((row) => {
      const pct = Math.min(100, Math.max(0, Number(row.usage_percent || 0)));
      const barColor = row.status === "Expired" || row.remaining_credits <= 0
        ? "#ef4444"
        : (row.remaining_percent <= 15 ? "#f59e0b" : "#10b981");
      return `
        <tr>
          <td><strong>${esc(row.coaching_name)}</strong><br><small class="muted"><code>${esc(row.code)}</code> · @${esc(row.username)}</small></td>
          <td><strong>${row.test_limit}</strong></td>
          <td>${row.tests_used}</td>
          <td><strong style="color:${barColor};">${row.remaining_credits}</strong></td>
          <td style="min-width:170px;">
            <div style="font-size:0.76rem; margin-bottom:4px;">${row.tests_used}/${row.test_limit} Used · ${row.remaining_credits} Left</div>
            <div style="width:100%; height:8px; border-radius:999px; background:rgba(148,163,184,0.2); overflow:hidden;">
              <div style="width:${pct}%; height:100%; background:${barColor}; transition:width 0.25s;"></div>
            </div>
          </td>
          <td><small>${esc(formatExpiryDate(row.plan_expiry))}</small></td>
          <td><span class="portal-badge ${creditStatusBadgeClass(row.status)}">${esc(row.status)}</span></td>
          <td><button type="button" class="button btn-sm" data-manage-credits="${row.coaching_id}">Manage Credits</button></td>
        </tr>
      `;
    }).join("") || '<tr><td colspan="8" class="muted">No coaching institutes found.</td></tr>';

    tbody.querySelectorAll("[data-manage-credits]").forEach((btn) => {
      btn.addEventListener("click", () => openManageCreditsModal(Number(btn.dataset.manageCredits)));
    });
  }

  function renderCreditModalSummary(row) {
    const box = document.getElementById("saCreditModalCurrentBox");
    if (!box || !row) return;
    document.getElementById("saCreditModalInstName").textContent = `${row.coaching_name} (${row.code})`;
    box.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
        <div>
          <strong style="font-size:1.05rem;">${row.tests_used} / ${row.test_limit} Used</strong>
          <span class="muted" style="margin-left:8px;">(${row.remaining_credits} Remaining)</span>
        </div>
        <span class="portal-badge ${creditStatusBadgeClass(row.status)}">${esc(row.status)}</span>
      </div>
      <div class="muted" style="font-size:0.8rem; margin-top:6px;">Plan Expiry: <strong>${esc(formatExpiryDate(row.plan_expiry))}</strong></div>
    `;
    const expInp = document.getElementById("saCreditExpiryInput");
    if (expInp) {
      expInp.value = row.plan_expiry ? String(row.plan_expiry).slice(0, 10) : "";
    }
    const setInp = document.getElementById("saSetExactLimitInput");
    if (setInp) setInp.value = String(row.test_limit);
  }

  function openManageCreditsModal(instId) {
    const row = cachedCreditRows.find((r) => Number(r.coaching_id) === Number(instId));
    if (!row) return;
    document.getElementById("saCreditModalInstId").value = String(row.coaching_id);
    document.getElementById("saResetConfirmBox").style.display = "none";
    renderCreditModalSummary(row);
    document.getElementById("saManageCreditsModal").classList.add("open");
  }

  async function submitCreditUpdate(instId, payload, successMsg) {
    const res = await P.apiFetch(`/super-admin/institutes/${instId}/credits`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    if (res && res.institute) {
      const idx = cachedCreditRows.findIndex((r) => Number(r.coaching_id) === Number(instId));
      if (idx >= 0) cachedCreditRows[idx] = res.institute;
      renderCreditModalSummary(res.institute);
    }
    P.showToast(successMsg || "Coaching credits updated.", "success");
    await loadCreditsUsage();
  }

  async function loadOverview() {
    const data = await P.apiFetch("/super-admin/dashboard");
    const k = data.kpis;
    document.getElementById("saKpiGrid").innerHTML = [
      { label: "Total Institutes", val: k.total_institutes, sub: `${k.active_institutes} active · ${k.suspended_institutes} suspended` },
      { label: "Total Students", val: k.total_students, sub: `${k.total_teachers} teachers · ${k.total_invigilators} invigilators` },
      { label: "Total Exams", val: k.total_exams, sub: `${k.live_exams} live · ${k.upcoming_exams} upcoming` },
      { label: "Total Attempts", val: k.total_exam_attempts, sub: `${k.completed_exams} completed exams` },
      { label: "Revenue (Total)", val: `₹${k.total_revenue_inr}`, sub: `Monthly: ₹${k.monthly_revenue_inr}` },
      { label: "Active Subscriptions", val: k.active_subscriptions, sub: `${k.expiring_subscriptions} expiring ≤ 14 days` },
    ].map((c) => `
      <div class="stat-card">
        <div class="stat-header"><span class="stat-title">${esc(c.label)}</span></div>
        <div class="stat-value">${esc(c.val)}</div>
        <div class="stat-sub">${esc(c.sub)}</div>
      </div>
    `).join("");

    const instChart = Object.entries(data.charts.monthly_institutes || {}).map(([m, c]) => ({ m, c }));
    const revChart = Object.entries(data.charts.monthly_revenue || {}).map(([m, v]) => ({ m, v }));
    P.renderBarChart(document.getElementById("saChartInstitutes"), instChart, "m", "c", "");
    P.renderBarChart(document.getElementById("saChartRevenue"), revChart, "m", "v", "₹");
    P.renderBarChart(document.getElementById("saChartPlans"), data.charts.subscription_distribution || [], "plan", "count", "");

    document.getElementById("saUsageTableBody").innerHTML = (data.institute_usage || []).map((u) => `
      <tr>
        <td><strong>${esc(u.name)}</strong></td>
        <td><code>${esc(u.code)}</code></td>
        <td><span class="portal-badge ${u.status === "ACTIVE" ? "ok" : "danger"}">${esc(u.status)}</span></td>
        <td>${u.students_count} / ${u.max_students}</td>
        <td>${u.exams_count} / ${u.max_exams}</td>
        <td>${u.attempts_count}</td>
      </tr>
    `).join("") || '<tr><td colspan="6" class="muted">No coaching institutes registered yet.</td></tr>';
  }

  async function loadInstitutes() {
    const search = encodeURIComponent(document.getElementById("saInstSearch").value.trim());
    const st = encodeURIComponent(document.getElementById("saInstStatusFilter").value);
    const list = await P.apiFetch(`/super-admin/institutes?search=${search}&status_filter=${st}`);
    document.getElementById("saInstitutesTableBody").innerHTML = list.map((inst) => `
      <tr>
        <td><strong>${esc(inst.name)}</strong><br><small class="muted">${esc(inst.code)} · @${esc(inst.username)}</small></td>
        <td>${esc(inst.contact_person || "—")}<br><small class="muted">${esc(inst.email || "")}</small></td>
        <td>
          <span class="portal-badge ${inst.status === "ACTIVE" ? "ok" : "danger"}">${esc(inst.status)}</span><br>
          <small class="muted">${esc(inst.subscription_plan)} (${esc(inst.subscription_status)})</small>
        </td>
        <td>Students: ${inst.students_count}/${inst.max_students}<br>Exams: ${inst.exams_count}/${inst.max_exams}</td>
        <td style="display:flex; gap:6px; flex-wrap:wrap;">
          <button type="button" class="button-secondary btn-sm" data-inst-sub="${inst.id}">Plan</button>
          <button type="button" class="button-secondary btn-sm" data-inst-toggle="${inst.id}" data-next="${inst.status === "ACTIVE" ? "SUSPENDED" : "ACTIVE"}">${inst.status === "ACTIVE" ? "Suspend" : "Activate"}</button>
          <button type="button" class="button-secondary btn-sm" data-inst-reset="${inst.id}">Reset PW</button>
        </td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No matching institutes found.</td></tr>';

    document.querySelectorAll("[data-inst-toggle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await P.apiFetch(`/super-admin/institutes/${btn.dataset.instToggle}/status`, {
          method: "POST",
          body: JSON.stringify({ status: btn.dataset.next }),
        });
        P.showToast("Institute status updated.", "success");
        loadInstitutes();
      });
    });

    document.querySelectorAll("[data-inst-reset]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pw = window.prompt("Enter new temporary password (min 6 chars):");
        if (!pw || pw.length < 6) return;
        await P.apiFetch(`/super-admin/institutes/${btn.dataset.instReset}/reset-admin-access`, {
          method: "POST",
          body: JSON.stringify({ new_password: pw }),
        });
        P.showToast("Institute Admin access reset.", "success");
      });
    });

    document.querySelectorAll("[data-inst-sub]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!cachedPlans.length) cachedPlans = await P.apiFetch("/super-admin/plans");
        document.getElementById("saSubInstId").value = btn.dataset.instSub;
        document.getElementById("saSubPlanSelect").innerHTML = cachedPlans
          .map((pl) => `<option value="${pl.id}">${esc(pl.name)} (₹${pl.price_monthly}/mo)</option>`)
          .join("");
        document.getElementById("saAssignSubModal").classList.add("open");
      });
    });
  }

  async function loadPlans() {
    cachedPlans = await P.apiFetch("/super-admin/plans");
    document.getElementById("saPlansTableBody").innerHTML = cachedPlans.map((p) => `
      <tr>
        <td><strong>${esc(p.name)}</strong><br><small class="muted">${esc(p.description || "")}</small></td>
        <td><code>${esc(p.code)}</code></td>
        <td>₹${p.price_monthly} / ₹${p.price_quarterly} / ₹${p.price_annual}</td>
        <td>${p.max_students} / ${p.max_teachers} / ${p.max_exams}</td>
        <td><button type="button" class="button-secondary btn-sm" data-edit-plan="${p.id}">Edit</button></td>
      </tr>
    `).join("");

    document.querySelectorAll("[data-edit-plan]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = cachedPlans.find((x) => x.id === Number(btn.dataset.editPlan));
        if (!p) return;
        const form = document.getElementById("saPlanForm");
        document.getElementById("saPlanId").value = p.id;
        form.name.value = p.name;
        form.code.value = p.code;
        form.price_monthly.value = p.price_monthly;
        form.price_quarterly.value = p.price_quarterly;
        form.price_annual.value = p.price_annual;
        form.max_students.value = p.max_students;
        form.max_teachers.value = p.max_teachers;
        form.max_exams.value = p.max_exams;
      });
    });
  }

  async function loadBilling() {
    const data = await P.apiFetch("/super-admin/billing/summary");
    const banner = document.getElementById("saRazorpayBanner");
    banner.innerHTML = data.razorpay_configured
      ? '<strong>Razorpay Gateway:</strong> <span class="portal-badge ok">CONFIGURED &amp; READY</span>'
      : '<strong>Razorpay Gateway:</strong> <span class="portal-badge warn">CONFIGURATION REQUIRED</span> <span class="muted">Set <code>RAZORPAY_KEY_ID</code> and <code>RAZORPAY_KEY_SECRET</code> in backend environment to collect live online payments.</span>';

    document.getElementById("saTxTableBody").innerHTML = (data.transactions || []).map((t) => `
      <tr>
        <td>${esc(t.institute_name)}</td>
        <td>₹${esc(t.amount_inr)}</td>
        <td>${esc(t.gateway)}</td>
        <td><span class="portal-badge ${t.status === "PAID" ? "ok" : "warn"}">${esc(t.status)}</span></td>
        <td><small>${esc((t.created_at || "").slice(0, 10))}</small></td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No payment transactions recorded.</td></tr>';

    document.getElementById("saInvoicesTableBody").innerHTML = (data.invoices || []).map((inv) => `
      <tr>
        <td><code>${esc(inv.invoice_number)}</code></td>
        <td>${esc(inv.institute_name)}</td>
        <td>₹${esc(inv.amount_inr)}</td>
        <td><span class="portal-badge ok">${esc(inv.status)}</span></td>
      </tr>
    `).join("") || '<tr><td colspan="4" class="muted">No invoices generated yet.</td></tr>';
  }

  async function loadUsers() {
    const role = encodeURIComponent(document.getElementById("saUserRoleFilter").value);
    const list = await P.apiFetch(`/super-admin/users?role=${role}`);
    document.getElementById("saUsersTableBody").innerHTML = list.map((u) => `
      <tr>
        <td><strong>${esc(u.full_name)}</strong></td>
        <td>${esc(u.email)}</td>
        <td><span class="portal-badge">${esc(u.role)}</span></td>
        <td>${esc(u.institute_name)}</td>
        <td>${u.mfa_enabled ? "Enabled" : "Off"}</td>
        <td><span class="portal-badge ${u.is_active ? "ok" : "danger"}">${u.is_active ? "ACTIVE" : "DISABLED"}</span></td>
      </tr>
    `).join("") || '<tr><td colspan="6" class="muted">No staff users found.</td></tr>';
  }

  async function loadAnnouncements() {
    const list = await P.apiFetch("/super-admin/announcements");
    document.getElementById("saAnnouncementsList").innerHTML = list.map((a) => `
      <div class="card" style="margin-bottom:10px; padding:12px;">
        <div style="display:flex; justify-content:space-between;">
          <strong>${esc(a.title)}</strong>
          <span class="portal-badge">${esc(a.target_role)}</span>
        </div>
        <p class="muted" style="margin:6px 0 0;">${esc(a.message)}</p>
      </div>
    `).join("") || '<p class="muted">No announcements created yet.</p>';
  }

  async function loadTickets() {
    const list = await P.apiFetch("/super-admin/support-tickets");
    document.getElementById("saTicketsTableBody").innerHTML = list.map((t) => `
      <tr>
        <td>${esc(t.institute_name)}</td>
        <td><strong>${esc(t.subject)}</strong><br><small class="muted">${esc(t.category)} · ${esc(t.description)}</small></td>
        <td><span class="portal-badge ${t.priority === "CRITICAL" ? "danger" : "warn"}">${esc(t.priority)}</span></td>
        <td><span class="portal-badge ${t.status === "RESOLVED" ? "ok" : "warn"}">${esc(t.status)}</span></td>
        <td>
          <button type="button" class="button-secondary btn-sm" data-resolve-ticket="${t.id}">Resolve</button>
        </td>
      </tr>
    `).join("") || '<tr><td colspan="5" class="muted">No support tickets submitted yet.</td></tr>';

    document.querySelectorAll("[data-resolve-ticket]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const notes = window.prompt("Resolution notes:");
        if (notes === null) return;
        await P.apiFetch(`/super-admin/support-tickets/${btn.dataset.resolveTicket}`, {
          method: "PATCH",
          body: JSON.stringify({ status: "RESOLVED", resolution_notes: notes }),
        });
        P.showToast("Ticket marked resolved.", "success");
        loadTickets();
      });
    });
  }

  async function loadSecurity() {
    const data = await P.apiFetch("/super-admin/security-health");
    document.getElementById("saHealthGrid").innerHTML = [
      { k: "Database", v: data.database_status },
      { k: "Failed Logins (24h)", v: data.failed_logins_24h },
      { k: "Locked Accounts", v: data.locked_accounts },
      { k: "Live Sessions", v: data.active_live_sessions },
      { k: "SMTP Delivery", v: data.smtp_configured ? "Ready" : "Not Configured" },
      { k: "Gemini AI", v: data.gemini_configured ? "Ready" : "Fallback Mode" },
    ].map((x) => `<div class="stat-card"><div class="stat-title">${esc(x.k)}</div><div class="stat-value" style="font-size:1.3rem;">${esc(x.v)}</div></div>`).join("");

    document.getElementById("saAuditTableBody").innerHTML = (data.recent_audit_logs || []).map((l) => `
      <tr>
        <td><small>${esc((l.created_at || "").replace("T", " ").slice(0, 19))}</small></td>
        <td>${esc(l.actor_identifier)}</td>
        <td><span class="portal-badge">${esc(l.actor_role)}</span></td>
        <td><code>${esc(l.action)}</code></td>
        <td>${esc(l.resource_type)}</td>
        <td>${esc(l.ip_address || "—")}</td>
      </tr>
    `).join("");
  }

  async function loadSettings() {
    const s = await P.apiFetch("/super-admin/platform-settings");
    document.getElementById("saPlatformName").value = s.platform_name || "ExamGuard AI";
    document.getElementById("saSupportEmail").value = s.support_email || "support@examguard.ai";
    document.getElementById("saMaintenanceMode").checked = Boolean(s.maintenance_mode);
    document.getElementById("saMaintenanceMsg").value = s.maintenance_message || "";
  }

  const sectionLoaders = {
    overview: loadOverview,
    institutes: loadInstitutes,
    credits: loadCreditsUsage,
    plans: loadPlans,
    billing: loadBilling,
    users: loadUsers,
    announcements: loadAnnouncements,
    support: loadTickets,
    security: loadSecurity,
    settings: loadSettings,
  };

  document.addEventListener("DOMContentLoaded", async () => {
    const me = await P.requireSession(["super_admin"]);
    if (!me) return;
    document.getElementById("superAdminIdentity").textContent = me.subject || "Super Administrator";

    P.wireShellControls((sec) => {
      if (sectionLoaders[sec]) sectionLoaders[sec]();
    });

    document.getElementById("saInstFilterBtn").addEventListener("click", loadInstitutes);
    document.getElementById("saLoadUsersBtn").addEventListener("click", loadUsers);
    document.getElementById("saCreditsFilterBtn")?.addEventListener("click", loadCreditsUsage);
    document.getElementById("saCreditsRefreshBtn")?.addEventListener("click", loadCreditsUsage);
    document.getElementById("saCloseCreditsModal")?.addEventListener("click", () => {
      document.getElementById("saManageCreditsModal")?.classList.remove("open");
    });

    document.querySelectorAll("[data-quick-add-credits]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const instId = Number(document.getElementById("saCreditModalInstId")?.value || 0);
        const amount = Number(btn.dataset.quickAddCredits || 0);
        if (!instId || amount <= 0) return;
        await submitCreditUpdate(instId, { operation: "ADD_CREDITS", amount }, `Added +${amount} test credits.`);
      });
    });

    document.getElementById("saAddCreditsForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const instId = Number(document.getElementById("saCreditModalInstId")?.value || 0);
      const amount = Number(document.getElementById("saCustomAddCreditsInput")?.value || 0);
      if (!instId || amount <= 0) return;
      await submitCreditUpdate(instId, { operation: "ADD_CREDITS", amount }, `Added +${amount} test credits.`);
      e.currentTarget.reset();
    });

    document.getElementById("saSetLimitForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const instId = Number(document.getElementById("saCreditModalInstId")?.value || 0);
      const limitVal = Number(document.getElementById("saSetExactLimitInput")?.value);
      if (!instId || Number.isNaN(limitVal) || limitVal < 0) return;
      await submitCreditUpdate(instId, { operation: "SET_LIMIT", test_limit: limitVal }, `Total limit set to ${limitVal}.`);
    });

    document.getElementById("saUpdateExpiryForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const instId = Number(document.getElementById("saCreditModalInstId")?.value || 0);
      const dateStr = document.getElementById("saCreditExpiryInput")?.value || "";
      if (!instId) return;
      await submitCreditUpdate(
        instId,
        dateStr ? { operation: "UPDATE_EXPIRY", plan_expiry: dateStr } : { operation: "UPDATE_EXPIRY", clear_expiry: true },
        dateStr ? `Plan expiry updated to ${dateStr}.` : "Plan expiry cleared."
      );
    });

    document.getElementById("saClearExpiryBtn")?.addEventListener("click", async () => {
      const instId = Number(document.getElementById("saCreditModalInstId")?.value || 0);
      if (!instId) return;
      await submitCreditUpdate(instId, { operation: "UPDATE_EXPIRY", clear_expiry: true }, "Plan expiry cleared.");
    });

    document.getElementById("saResetUsageBtn")?.addEventListener("click", () => {
      const box = document.getElementById("saResetConfirmBox");
      if (box) box.style.display = "block";
    });
    document.getElementById("saResetConfirmNoBtn")?.addEventListener("click", () => {
      const box = document.getElementById("saResetConfirmBox");
      if (box) box.style.display = "none";
    });
    document.getElementById("saResetConfirmYesBtn")?.addEventListener("click", async () => {
      const instId = Number(document.getElementById("saCreditModalInstId")?.value || 0);
      if (!instId) return;
      await submitCreditUpdate(instId, { operation: "RESET_USAGE", confirm: true }, "Usage reset to 0.");
      const box = document.getElementById("saResetConfirmBox");
      if (box) box.style.display = "none";
    });

    document.getElementById("btnNewInstituteModal").addEventListener("click", () => {
      document.getElementById("saInstituteForm").reset();
      document.getElementById("saModalInstId").value = "";
      document.getElementById("saInstituteModal").classList.add("open");
    });
    document.getElementById("saCloseInstModal").addEventListener("click", () => {
      document.getElementById("saInstituteModal").classList.remove("open");
    });
    document.getElementById("saCloseSubModal").addEventListener("click", () => {
      document.getElementById("saAssignSubModal").classList.remove("open");
    });

    document.getElementById("saInstituteForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const submitBtn = f.querySelector('button[type="submit"]');
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "Creating...";
      }
      try {
        await P.apiFetch("/super-admin/institutes", {
          method: "POST",
          body: JSON.stringify({
            name: f.name.value.trim(),
            username: f.username.value.trim(),
            password: f.password.value,
            contact_person: f.contact_person.value.trim() || null,
            email: f.email.value.trim() || null,
            phone: f.phone.value.trim() || null,
            address: f.address.value.trim() || null,
            website: f.website.value.trim() || null,
          }),
        });
        document.getElementById("saInstituteModal").classList.remove("open");
        f.reset();
        P.showToast("Coaching institute registered successfully.", "success");
        loadInstitutes();
        loadOverview();
      } catch (err) {
        P.showToast(err.message || "Failed to register institute.", "error");
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = "Save Institute";
        }
      }
    });

    document.getElementById("saAssignSubForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const instId = document.getElementById("saSubInstId").value;
      await P.apiFetch(`/super-admin/institutes/${instId}/subscription`, {
        method: "POST",
        body: JSON.stringify({
          plan_id: Number(f.plan_id.value),
          billing_cycle: f.billing_cycle.value,
          status: f.status.value,
          amount_paid_inr: Number(f.amount_paid_inr.value || 0),
          notes: f.notes.value || null,
        }),
      });
      document.getElementById("saAssignSubModal").classList.remove("open");
      P.showToast("Subscription assigned and invoice issued.", "success");
      loadInstitutes();
      loadBilling();
    });

    document.getElementById("saCreateInstForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const btn = f.querySelector('button[type="submit"]');
      if (btn) { btn.disabled = true; btn.textContent = "Creating..."; }
      try {
        const res = await P.apiFetch("/super-admin/institutes", {
          method: "POST",
          body: JSON.stringify({
            name: f.name.value.trim(),
            username: f.username.value.trim(),
            password: f.password.value,
            contact_person: f.contact_person.value.trim() || null,
            phone: f.phone.value.trim() || null,
            email: f.email.value.trim() || null,
          }),
        });
        f.reset();
        P.showToast(`Institute '${res.name}' (${res.code}) created successfully!`, "success");
        loadInstitutes();
        loadCreditsUsage();
      } catch (err) {
        P.showToast(err.message || "Failed to create institute.", "warning");
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = "➕ Create Institute"; }
      }
    });

    document.getElementById("saPlanForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      const planId = document.getElementById("saPlanId").value;
      const payload = {
        name: f.name.value,
        code: f.code.value,
        price_monthly: Number(f.price_monthly.value),
        price_quarterly: Number(f.price_quarterly.value),
        price_annual: Number(f.price_annual.value),
        max_students: Number(f.max_students.value),
        max_teachers: Number(f.max_teachers.value),
        max_exams: Number(f.max_exams.value),
      };
      if (planId) {
        await P.apiFetch(`/super-admin/plans/${planId}`, { method: "PATCH", body: JSON.stringify(payload) });
      } else {
        await P.apiFetch("/super-admin/plans", { method: "POST", body: JSON.stringify(payload) });
      }
      document.getElementById("saPlanId").value = "";
      f.reset();
      P.showToast("Subscription plan saved.", "success");
      loadPlans();
    });

    document.getElementById("saPlanResetBtn").addEventListener("click", () => {
      document.getElementById("saPlanId").value = "";
      document.getElementById("saPlanForm").reset();
    });

    document.getElementById("saAnnouncementForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const f = e.currentTarget;
      await P.apiFetch("/super-admin/announcements", {
        method: "POST",
        body: JSON.stringify({
          title: f.title.value,
          target_role: f.target_role.value,
          message: f.message.value,
        }),
      });
      f.reset();
      P.showToast("Announcement published.", "success");
      loadAnnouncements();
    });

    document.getElementById("saSettingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      await P.apiFetch("/super-admin/platform-settings", {
        method: "PATCH",
        body: JSON.stringify({
          platform_name: document.getElementById("saPlatformName").value,
          support_email: document.getElementById("saSupportEmail").value,
          maintenance_mode: document.getElementById("saMaintenanceMode").checked,
          maintenance_message: document.getElementById("saMaintenanceMsg").value,
        }),
      });
      P.showToast("Platform settings updated.", "success");
    });

    document.getElementById("saSetupMfaBtn").addEventListener("click", async () => {
      const res = await P.apiFetch("/auth/mfa/setup", { method: "POST" });
      document.getElementById("saMfaSecretText").textContent = res.secret;
      document.getElementById("saMfaUriText").textContent = res.otpauth_uri;
      document.getElementById("saMfaSetupBox").style.display = "block";
    });
    document.getElementById("saEnableMfaForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      await P.apiFetch("/auth/mfa/toggle", {
        method: "POST",
        body: JSON.stringify({ enable: true, code: e.currentTarget.code.value }),
      });
      P.showToast("TOTP MFA enabled on your account.", "success");
    });
    document.getElementById("saDisableMfaBtn").addEventListener("click", async () => {
      await P.apiFetch("/auth/mfa/toggle", {
        method: "POST",
        body: JSON.stringify({ enable: false }),
      });
      P.showToast("MFA disabled.", "info");
    });

    loadOverview();
  });
})();
