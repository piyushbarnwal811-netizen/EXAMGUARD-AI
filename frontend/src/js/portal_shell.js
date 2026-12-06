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
    sessionStorage.removeItem("eg_rating_prompt_skipped");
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

  // ---------------------------------------------------------------------------
  // Platform Ratings (Public Showcase for Everyone + Admin/Teacher Login Prompt)
  // ---------------------------------------------------------------------------
  let cachedPublicRatings = null;
  let cachedMyRatingState = null;

  function renderStarsText(score) {
    const n = Math.max(0, Math.min(5, Math.round(Number(score || 0))));
    return "★".repeat(n) + "☆".repeat(5 - n);
  }

  function ensureRatingModals() {
    if (!document.getElementById("egPublicReviewsModal")) {
      const pubModal = document.createElement("div");
      pubModal.id = "egPublicReviewsModal";
      pubModal.className = "portal-modal-backdrop";
      pubModal.style.zIndex = "99990";
      pubModal.innerHTML =
        '<div class="portal-modal" style="max-width:640px;max-height:85vh;overflow-y:auto;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:14px;">' +
        '<div><h3 style="margin:0;">⭐ Platform Ratings &amp; Verified Reviews</h3><span class="muted" style="font-size:0.8rem;">Feedback from verified Institute Owners &amp; Teachers</span></div>' +
        '<button type="button" class="button-secondary btn-sm" id="egClosePublicReviews">✕</button>' +
        "</div>" +
        '<div id="egPublicReviewsBody" class="muted">Loading ratings...</div>' +
        "</div>";
      document.body.appendChild(pubModal);
      pubModal.querySelector("#egClosePublicReviews")?.addEventListener("click", function () {
        pubModal.classList.remove("open");
      });
      pubModal.addEventListener("click", function (e) {
        if (e.target === pubModal) pubModal.classList.remove("open");
      });
    }

    if (!document.getElementById("egRatePlatformModal")) {
      const rateModal = document.createElement("div");
      rateModal.id = "egRatePlatformModal";
      rateModal.className = "portal-modal-backdrop";
      rateModal.style.zIndex = "99995";
      rateModal.innerHTML =
        '<div class="portal-modal" style="max-width:460px;text-align:center;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">' +
        '<span class="hero-shield-badge" style="margin:0;">⭐ Rate ExamGuard AI</span>' +
        '<button type="button" class="button-secondary btn-sm" id="egCloseRateModal">✕</button>' +
        "</div>" +
        '<h3 style="margin:10px 0 4px;">How is your ExamGuard AI experience?</h3>' +
        '<p class="muted" style="font-size:0.84rem;margin:0 0 14px;">Your rating helps coaching owners, teachers &amp; students discover verified platform quality.</p>' +
        '<div id="egStarPicker" style="display:flex;justify-content:center;gap:8px;margin-bottom:12px;">' +
        [1, 2, 3, 4, 5].map(function (v) {
          return '<button type="button" data-eg-star="' + v + '" style="font-size:2rem;line-height:1;background:transparent;border:none;cursor:pointer;color:#64748b;padding:4px 6px;box-shadow:none;min-height:auto;">★</button>';
        }).join("") +
        "</div>" +
        '<div id="egStarHint" style="font-size:0.82rem;font-weight:700;color:#fbbf24;min-height:20px;margin-bottom:10px;">Select 1 to 5 stars</div>' +
        '<textarea id="egReviewInput" rows="3" maxlength="800" placeholder="Share short feedback about AI proctoring, exam sharing, or dashboard..." style="width:100%;padding:10px;border-radius:8px;background:rgba(15,23,42,0.85);border:1px solid var(--line);color:#fff;margin-bottom:12px;"></textarea>' +
        '<div style="display:flex;gap:10px;justify-content:center;">' +
        '<button type="button" class="button-secondary btn-sm" id="egSkipRateBtn">Maybe Later</button>' +
        '<button type="button" class="button btn-sm" id="egSubmitRateBtn">✅ Submit Rating</button>' +
        "</div>" +
        "</div>";
      document.body.appendChild(rateModal);

      let selectedStars = 0;
      const hints = { 1: "Needs Improvement", 2: "Fair", 3: "Good", 4: "Very Good", 5: "Excellent!" };
      function paintStars(val) {
        rateModal.querySelectorAll("[data-eg-star]").forEach(function (b) {
          const s = Number(b.getAttribute("data-eg-star"));
          b.style.color = s <= val ? "#fbbf24" : "#475569";
        });
        const hint = rateModal.querySelector("#egStarHint");
        if (hint) hint.textContent = val ? val + " / 5 · " + (hints[val] || "") : "Select 1 to 5 stars";
      }
      rateModal.querySelectorAll("[data-eg-star]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          selectedStars = Number(btn.getAttribute("data-eg-star"));
          paintStars(selectedStars);
        });
      });
      rateModal.dataset.selectedStars = "0";
      rateModal._setRating = function (val, text) {
        selectedStars = Number(val || 0);
        paintStars(selectedStars);
        const inp = rateModal.querySelector("#egReviewInput");
        if (inp && typeof text === "string") inp.value = text;
      };

      function dismissPrompt() {
        sessionStorage.setItem("eg_rating_prompt_skipped", "1");
        rateModal.classList.remove("open");
      }
      rateModal.querySelector("#egCloseRateModal")?.addEventListener("click", dismissPrompt);
      rateModal.querySelector("#egSkipRateBtn")?.addEventListener("click", dismissPrompt);

      rateModal.querySelector("#egSubmitRateBtn")?.addEventListener("click", async function () {
        if (!selectedStars || selectedStars < 1 || selectedStars > 5) {
          showToast("Please select a star rating (1 to 5).", "warning");
          return;
        }
        const btn = rateModal.querySelector("#egSubmitRateBtn");
        if (btn) btn.disabled = true;
        try {
          const reviewText = (rateModal.querySelector("#egReviewInput")?.value || "").trim();
          const res = await apiFetch("/ratings", {
            method: "POST",
            body: JSON.stringify({ rating: selectedStars, review_text: reviewText || null }),
          });
          if (res && res.summary) {
            cachedPublicRatings = res.summary;
          }
          cachedMyRatingState = {
            can_rate: true,
            should_prompt: false,
            has_rated: true,
            my_rating: res ? res.my_rating : null,
          };
          rateModal.classList.remove("open");
          showToast("Thank you for rating ExamGuard AI!", "success");
          renderRatingsIntoUI();
        } catch (err) {
          showToast(err.message || "Failed to submit rating.", "warning");
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }
  }

  function openRatePlatformModal() {
    ensureRatingModals();
    const m = document.getElementById("egRatePlatformModal");
    if (!m) return;
    const prev = cachedMyRatingState && cachedMyRatingState.my_rating;
    if (typeof m._setRating === "function") {
      m._setRating(prev ? prev.rating : 0, prev ? (prev.review_text || "") : "");
    }
    m.classList.add("open");
  }

  function openPublicReviewsModal() {
    ensureRatingModals();
    const m = document.getElementById("egPublicReviewsModal");
    const body = document.getElementById("egPublicReviewsBody");
    if (!m || !body) return;
    const d = cachedPublicRatings || { average_rating: 0, total_reviews: 0, distribution: {}, reviews: [] };
    const total = Number(d.total_reviews || 0);
    const avg = Number(d.average_rating || 0).toFixed(1);
    const canRate = Boolean(cachedMyRatingState && cachedMyRatingState.can_rate);

    let html =
      '<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;padding:14px;border-radius:10px;background:rgba(15,23,42,0.75);border:1px solid var(--line);margin-bottom:14px;">' +
      '<div><div style="font-size:2rem;font-weight:800;color:#fbbf24;line-height:1;">' + escapeHtml(avg) + ' <span style="font-size:1rem;color:#94a3b8;">/ 5</span></div>' +
      '<div style="color:#fbbf24;font-size:1.1rem;margin-top:4px;">' + renderStarsText(Math.round(Number(avg))) + '</div>' +
      '<div class="muted" style="font-size:0.78rem;margin-top:2px;">Based on ' + total + ' verified Admin &amp; Teacher review' + (total === 1 ? "" : "s") + "</div></div>" +
      (canRate
        ? '<button type="button" class="button btn-sm" id="egModalWriteRatingBtn">⭐ ' +
          (cachedMyRatingState.has_rated ? "Update My Rating" : "Rate ExamGuard AI") +
          "</button>"
        : '<span class="muted" style="font-size:0.75rem;">Verified reviews by Institute Owners &amp; Teachers</span>') +
      "</div>";

    const reviews = d.reviews || [];
    if (!reviews.length) {
      html += '<p class="muted" style="text-align:center;padding:18px 0;">No reviews submitted yet.</p>';
    } else {
      html += reviews.map(function (rv) {
        return (
          '<div class="card" style="padding:12px 14px;margin-bottom:10px;background:rgba(15,23,42,0.55);">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
          '<div><strong>' + escapeHtml(rv.rater_name) + '</strong>' +
          (rv.institute_name ? ' <span class="muted" style="font-size:0.78rem;">· ' + escapeHtml(rv.institute_name) + "</span>" : "") +
          ' <span class="portal-badge ok" style="font-size:0.68rem;margin-left:6px;">' + escapeHtml(rv.role_label || rv.rater_role) + "</span></div>" +
          '<span style="color:#fbbf24;font-weight:700;">' + renderStarsText(rv.rating) + " (" + escapeHtml(rv.rating) + "/5)</span>" +
          "</div>" +
          (rv.review_text ? '<p style="margin:8px 0 0;font-size:0.86rem;color:#e2e8f0;line-height:1.45;">' + escapeHtml(rv.review_text) + "</p>" : "") +
          "</div>"
        );
      }).join("");
    }
    body.innerHTML = html;
    body.querySelector("#egModalWriteRatingBtn")?.addEventListener("click", function () {
      m.classList.remove("open");
      openRatePlatformModal();
    });
    m.classList.add("open");
  }

  function renderRatingsIntoUI() {
    const d = cachedPublicRatings || { average_rating: 0, total_reviews: 0, reviews: [] };
    const total = Number(d.total_reviews || 0);
    const avg = Number(d.average_rating || 0).toFixed(1);
    const pillLabel = total > 0 ? "⭐ " + avg + "/5 (" + total + ")" : "⭐ Ratings";

    const barTarget = document.querySelector(".portal-topbar-actions") || document.querySelector("header.topbar .nav");
    if (barTarget) {
      let pubPill = document.getElementById("egPublicRatingPill");
      if (!pubPill) {
        pubPill = document.createElement("button");
        pubPill.type = "button";
        pubPill.id = "egPublicRatingPill";
        pubPill.className = "button-secondary btn-sm";
        pubPill.style.cssText = "border-color:rgba(251,191,36,0.45);color:#fbbf24;font-weight:700;";
        pubPill.addEventListener("click", openPublicReviewsModal);
        barTarget.insertBefore(pubPill, barTarget.firstChild);
      }
      pubPill.textContent = pillLabel;

      const canRate = Boolean(cachedMyRatingState && cachedMyRatingState.can_rate);
      let rateBtn = document.getElementById("egRatePlatformPillBtn");
      if (canRate) {
        if (!rateBtn) {
          rateBtn = document.createElement("button");
          rateBtn.type = "button";
          rateBtn.id = "egRatePlatformPillBtn";
          rateBtn.className = "button-secondary btn-sm";
          rateBtn.style.cssText = "border-color:rgba(0,242,254,0.45);color:#00f2fe;font-weight:700;";
          rateBtn.addEventListener("click", openRatePlatformModal);
          pubPill.insertAdjacentElement("afterend", rateBtn);
        }
        rateBtn.textContent = cachedMyRatingState.has_rated
          ? "★ Rated " + cachedMyRatingState.my_rating.rating + "/5"
          : "☆ Rate Platform";
      } else if (rateBtn) {
        rateBtn.remove();
      }
    }

    const showcase = document.getElementById("publicRatingsShowcase");
    if (showcase) {
      const reviews = (d.reviews || []).slice(0, 3);
      let cardsHtml = "";
      if (reviews.length) {
        cardsHtml =
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin-top:12px;text-align:left;">' +
          reviews.map(function (rv) {
            return (
              '<div style="padding:10px 12px;border-radius:8px;background:rgba(15,23,42,0.6);border:1px solid var(--line);">' +
              '<div style="display:flex;justify-content:space-between;gap:6px;font-size:0.78rem;">' +
              '<strong style="color:#f8fafc;">' + escapeHtml(rv.rater_name) + "</strong>" +
              '<span style="color:#fbbf24;">' + renderStarsText(rv.rating) + "</span>" +
              "</div>" +
              '<div class="muted" style="font-size:0.72rem;margin-top:2px;">' + escapeHtml(rv.role_label) + (rv.institute_name ? " · " + escapeHtml(rv.institute_name) : "") + "</div>" +
              (rv.review_text ? '<div style="font-size:0.78rem;color:#cbd5e1;margin-top:6px;">"' + escapeHtml(rv.review_text.slice(0, 120)) + '"</div>' : "") +
              "</div>"
            );
          }).join("") +
          "</div>";
      }
      showcase.innerHTML =
        '<div class="card" style="padding:14px 16px;margin-top:18px;border:1px solid rgba(251,191,36,0.3);background:rgba(15,23,42,0.55);">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">' +
        '<div style="display:flex;align-items:center;gap:10px;">' +
        '<span style="font-size:1.3rem;font-weight:800;color:#fbbf24;">⭐ ' + escapeHtml(avg) + '/5</span>' +
        '<span class="muted" style="font-size:0.82rem;">' + total + ' Verified Institute &amp; Teacher Rating' + (total === 1 ? "" : "s") + "</span>" +
        "</div>" +
        '<button type="button" class="button-secondary btn-sm" id="egShowcaseViewAllBtn">View All Reviews</button>' +
        "</div>" +
        cardsHtml +
        "</div>";
      showcase.querySelector("#egShowcaseViewAllBtn")?.addEventListener("click", openPublicReviewsModal);
    }
  }

  async function refreshPublicRatings() {
    try {
      const resp = await fetch(resolveApiBase() + "/ratings/public");
      if (resp.ok) {
        cachedPublicRatings = await resp.json();
        renderRatingsIntoUI();
      }
    } catch (_err) {
      // ignore if backend offline
    }
  }

  async function checkAndPromptRating() {
    if (!getToken()) {
      cachedMyRatingState = null;
      renderRatingsIntoUI();
      return;
    }
    try {
      const me = await apiFetch("/ratings/me");
      cachedMyRatingState = me;
      renderRatingsIntoUI();
      if (me && me.can_rate && me.should_prompt && !sessionStorage.getItem("eg_rating_prompt_skipped")) {
        openRatePlatformModal();
      }
    } catch (_err) {
      // ignore auth/transient errors
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    refreshPublicRatings();
    if (getToken()) {
      checkAndPromptRating();
    }
  });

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
    refreshPublicRatings: refreshPublicRatings,
    checkAndPromptRating: checkAndPromptRating,
    openPublicReviewsModal: openPublicReviewsModal,
    openRatePlatformModal: openRatePlatformModal,
  };
})(window);
