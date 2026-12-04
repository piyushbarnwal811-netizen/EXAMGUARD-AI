(function (global) {
  "use strict";

  function resolveApiBase() {
    const explicit = global.EXAMGUARD_API_BASE || localStorage.getItem("examguard_api_base");
    if (explicit) return String(explicit).replace(/\/$/, "");
    const host = global.location.hostname;
    if (host === "localhost" || host === "127.0.0.1") {
      return global.location.port === "8000" ? "/api" : "http://localhost:8000/api";
    }
    return "https://examguard-ai-317p.onrender.com/api";
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#039;",
      }[c];
    });
  }

  function getToken() {
    return (
      localStorage.getItem("examguard_token") ||
      localStorage.getItem("examguard_admin_token") ||
      localStorage.getItem("token") ||
      ""
    );
  }

  function clearSessionAndRedirect() {
    [
      "examguard_token",
      "token",
      "examguard_admin_token",
      "adminToken",
      "examguard_session_id",
      "user_role",
      "examguard_admin_user",
      "examguard_is_super_admin",
      "examguard_institute_name",
    ].forEach(function (k) {
      localStorage.removeItem(k);
    });
    sessionStorage.removeItem("examguard_admin_session");
    global.location.replace("login.html");
  }

  async function apiFetch(path, options) {
    const opts = Object.assign({}, options || {});
    const headers = Object.assign({}, opts.headers || {});
    const token = getToken();
    if (token && !headers.Authorization) {
      headers.Authorization = "Bearer " + token;
    }
    if (opts.body && !(opts.body instanceof FormData) && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    opts.headers = headers;

    const url = path.startsWith("http") ? path : resolveApiBase() + path;
    const response = await fetch(url, opts);
    const contentType = response.headers.get("content-type") || "";
    let payload = null;
    if (contentType.includes("application/json")) {
      payload = await response.json().catch(function () { return null; });
    } else {
      payload = await response.text().catch(function () { return ""; });
    }

    if (!response.ok) {
      if (response.status === 401) {
        clearSessionAndRedirect();
      }
      const message =
        (payload && typeof payload === "object" && (payload.detail || payload.message)) ||
        (typeof payload === "string" && payload) ||
        "Request failed (" + response.status + ")";
      const err = new Error(message);
      err.status = response.status;
      err.payload = payload;
      throw err;
    }
    return payload;
  }

  function showToast(message, type) {
    let container = document.getElementById("portalToastContainer") || document.getElementById("toastContainer");
    if (!container) {
      container = document.createElement("div");
      container.id = "portalToastContainer";
      container.className = "toast-container";
      document.body.appendChild(container);
    }
    const toast = document.createElement("div");
    toast.className = "toast toast-" + (type || "info");
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(function () {
      toast.remove();
    }, 4000);
  }

  function redirectUrlForRole(role, isSuperAdmin) {
    if (isSuperAdmin || role === "admin") return "super-admin.html";
    if (role === "coaching_admin" || role === "institute_admin") return "admin.html";
    if (role === "teacher") return "teacher.html";
    if (role === "invigilator") return "invigilator.html";
    if (role === "parent") return "parent.html";
    if (role === "student") return "student-dashboard.html";
    return "login.html";
  }

  async function requireSession(allowedRoles, options) {
    const opts = options || {};
    const token = getToken();
    if (!token) {
      global.location.replace("login.html");
      return null;
    }
    try {
      const me = await apiFetch("/auth/me");
      const role = me.role;
      const isSuper = Boolean(me.is_super_admin);
      if (Array.isArray(allowedRoles) && allowedRoles.length > 0) {
        const permitted =
          (allowedRoles.includes("super_admin") && isSuper) ||
          allowedRoles.includes(role);
        if (!permitted) {
          if (!opts.noRedirect) {
            global.location.replace(redirectUrlForRole(role, isSuper));
          }
          return null;
        }
      }
      return me;
    } catch (_err) {
      if (!opts.noRedirect) {
        clearSessionAndRedirect();
      }
      return null;
    }
  }

  async function logout() {
    try {
      await apiFetch("/auth/logout", { method: "POST" });
    } catch (_err) {
      // ignore network error on logout
    }
    clearSessionAndRedirect();
  }

  function renderBarChart(container, items, labelKey, valueKey, unit) {
    if (!container) return;
    if (!items || !items.length) {
      container.innerHTML = '<p class="muted">No analytics data recorded yet.</p>';
      return;
    }
    const maxVal = items.reduce(function (m, it) {
      const v = Number(it[valueKey] || 0);
      return v > m ? v : m;
    }, 1);
    container.innerHTML = items
      .map(function (it) {
        const val = Number(it[valueKey] || 0);
        const pct = Math.max(2, Math.min(100, Math.round((val / maxVal) * 100)));
        return (
          '<div class="portal-bar-row">' +
          '<span title="' + escapeHtml(it[labelKey]) + '">' + escapeHtml(String(it[labelKey]).slice(0, 22)) + "</span>" +
          '<div class="portal-bar-track"><div class="portal-bar-fill" style="width:' + pct + '%"></div></div>' +
          '<strong style="text-align:right;">' + escapeHtml(val) + (unit || "") + "</strong>" +
          "</div>"
        );
      })
      .join("");
  }

  async function refreshNotifications(badgeEl, listEl) {
    try {
      const data = await apiFetch("/notifications");
      if (badgeEl) {
        const count = Number(data.unread_count || 0);
        badgeEl.textContent = count > 99 ? "99+" : String(count);
        badgeEl.style.display = count > 0 ? "inline-flex" : "none";
      }
      if (listEl) {
        const notifs = data.notifications || [];
        const anns = data.announcements || [];
        let html = "";
        if (anns.length) {
          html += '<div style="margin-bottom:14px;"><strong style="font-size:0.78rem;color:#38bdf8;">ANNOUNCEMENTS</strong>';
          html += anns.map(function (a) {
            return (
              '<div style="padding:10px;border:1px solid rgba(56,189,248,0.28);border-radius:8px;margin-top:8px;background:rgba(56,189,248,0.06);">' +
              '<div style="font-weight:700;font-size:0.86rem;">' + escapeHtml(a.title) + "</div>" +
              '<div class="muted" style="font-size:0.8rem;margin-top:4px;">' + escapeHtml(a.message) + "</div>" +
              "</div>"
            );
          }).join("");
          html += "</div>";
        }
        if (!notifs.length) {
          html += '<p class="muted">No notifications yet.</p>';
        } else {
          html += notifs.map(function (n) {
            return (
              '<div class="card" style="padding:10px 12px;margin-bottom:8px;border-color:' +
              (n.is_read ? "var(--line)" : "rgba(0,242,254,0.45)") + ';">' +
              '<div style="display:flex;justify-content:space-between;gap:8px;">' +
              '<strong style="font-size:0.85rem;">' + escapeHtml(n.title) + "</strong>" +
              (n.is_read
                ? '<span class="muted" style="font-size:0.72rem;">Read</span>'
                : '<button type="button" class="button-secondary btn-sm" data-mark-read="' + n.id + '">Mark read</button>') +
              "</div>" +
              '<p class="muted" style="font-size:0.8rem;margin:4px 0 0;">' + escapeHtml(n.message) + "</p>" +
              "</div>"
            );
          }).join("");
        }
        listEl.innerHTML = html;
        listEl.querySelectorAll("[data-mark-read]").forEach(function (btn) {
          btn.addEventListener("click", async function () {
            await apiFetch("/notifications/" + btn.getAttribute("data-mark-read") + "/read", { method: "PATCH" });
            refreshNotifications(badgeEl, listEl);
          });
        });
      }
    } catch (_err) {
      // silently ignore poll failures
    }
  }

  function wireShellControls(onSectionSelect) {
    const sidebar = document.getElementById("portalSidebar");
    const toggleBtn = document.getElementById("portalMobileToggle");
    if (toggleBtn && sidebar) {
      toggleBtn.addEventListener("click", function () {
        sidebar.classList.toggle("open");
      });
    }

    document.querySelectorAll("[data-section-target]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const target = btn.getAttribute("data-section-target");
        document.querySelectorAll("[data-section-target]").forEach(function (b) {
          b.classList.toggle("active", b === btn);
        });
        document.querySelectorAll(".portal-section").forEach(function (sec) {
          sec.classList.toggle("active", sec.id === "sec-" + target);
        });
        if (sidebar) sidebar.classList.remove("open");
        if (typeof onSectionSelect === "function") onSectionSelect(target);
      });
    });

    const bellBtn = document.getElementById("portalNotifBell");
    const drawer = document.getElementById("portalNotifDrawer");
    const closeDrawer = document.getElementById("portalNotifClose");
    const badgeEl = document.getElementById("portalNotifBadge");
    const listEl = document.getElementById("portalNotifList");
    const markAllBtn = document.getElementById("portalNotifReadAll");

    if (bellBtn && drawer) {
      bellBtn.addEventListener("click", function () {
        drawer.classList.toggle("open");
        refreshNotifications(badgeEl, listEl);
      });
    }
    if (closeDrawer && drawer) {
      closeDrawer.addEventListener("click", function () {
        drawer.classList.remove("open");
      });
    }
    if (markAllBtn) {
      markAllBtn.addEventListener("click", async function () {
        await apiFetch("/notifications/read-all", { method: "POST" });
        refreshNotifications(badgeEl, listEl);
      });
    }
    if (badgeEl) {
      refreshNotifications(badgeEl, listEl);
    }

    document.querySelectorAll("[data-portal-logout]").forEach(function (btn) {
      btn.addEventListener("click", logout);
    });
  }

  global.ExamGuardPortal = {
    resolveApiBase: resolveApiBase,
    escapeHtml: escapeHtml,
    getToken: getToken,
    apiFetch: apiFetch,
    showToast: showToast,
    redirectUrlForRole: redirectUrlForRole,
    requireSession: requireSession,
    logout: logout,
    renderBarChart: renderBarChart,
    refreshNotifications: refreshNotifications,
    wireShellControls: wireShellControls,
  };
})(window);
