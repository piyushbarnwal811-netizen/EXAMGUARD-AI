function resolveApiBase() {
  const configured = localStorage.getItem("examguard_api_base");
  if (configured) return configured.replace(/\/$/, "");
  if (typeof window !== "undefined") {
    const host = window.location.hostname;
    if (host === "localhost" || host === "127.0.0.1") {
      if (window.location.port === "8000") return "/api";
      return "http://localhost:8000/api";
    }
  }
  // Default to live Render backend for production (Vercel frontend)
  return "https://examguard-ai-317p.onrender.com/api";
}

const API_BASE = resolveApiBase();
window.EXAMGUARD_API_BASE = API_BASE;
let studentReadyNotified = false;
let generatedAiQuestions = [];
let adminProblemDrafts = [];
let activeProblemIndex = 0;

const qs = (selector) => document.querySelector(selector);

function getToken() {
  return localStorage.getItem("examguard_token") ||
    localStorage.getItem("token") ||
    localStorage.getItem("adminToken") ||
    localStorage.getItem("examguard_admin_token") ||
    "";
}

function clearStudentAccess() {
  localStorage.removeItem("examguard_token");
  localStorage.removeItem("token");
  localStorage.removeItem("adminToken");
  localStorage.removeItem("examguard_session_id");
  studentReadyNotified = false;
}

function authHeaders(extra = {}) {
  const headers = { ...extra };
  const token = getToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

function setStatus(message, type = "") {
  const status = qs("[data-status]");
  if (!status) return;
  status.className = `status ${type}`.trim();
  status.textContent = message;
}

function showBusy(msg = "Logging in…") {
  setStatus(msg, "info");
}

function setExamStatus(message, type = "") {
  setStatus(message, type);
  const contestStatus = qs("[data-contest-status]");
  if (!contestStatus) return;
  contestStatus.className = `muted ${type}`.trim();
  contestStatus.textContent = message;
}

function saveToken(token, sessionId = null) {
  localStorage.setItem("examguard_token", token);
  localStorage.setItem("token", token);
  localStorage.setItem("adminToken", token);
  localStorage.setItem("examguard_admin_token", token);
  if (sessionId) {
    localStorage.setItem("examguard_session_id", String(sessionId));
  } else {
    localStorage.removeItem("examguard_session_id");
  }
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => {
    const entities = {
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#039;",
    };
    return entities[char];
  });
}

function errorMessageFromPayload(payload, fallback = "Request failed") {
  const detail = payload?.detail;
  if (typeof detail === "string") return detail;
  if (detail?.message) return detail.message;
  if (Array.isArray(detail) && detail.length) return detail[0].msg || fallback;
  return fallback;
}

function backendUnavailableMessage() {
  return `Backend unavailable at ${API_BASE}. Ensure the FastAPI server is running and reachable.`;
}

const AUTH_PATHS = ["/auth/admin-login", "/auth/verify-pin", "/auth/verify-invite"];

async function apiFetch(path, options = {}) {
  const maxTotalMs = 180000; // 3 minutes total
  const maxRetries = 3;
  const retryDelay = 3000;
  const requestTimeoutMs = 120000; // 120 seconds per request
  const start = Date.now();
  let attempt = 0;
  const token = getToken();
  const isFormData = options.body instanceof FormData;
  const defaultHeaders = {
    ...(!isFormData ? { 'Content-Type': 'application/json' } : {}),
    'Authorization': token ? `Bearer ${token}` : '',
    ...(options.headers || {})
  };
  const fetchOptionsBase = { ...options, headers: defaultHeaders };
  while (true) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), requestTimeoutMs);
    const fetchOptions = { ...fetchOptionsBase, signal: controller.signal };
    try {
      const response = await fetch(`${API_BASE}${path}`, fetchOptions);
      clearTimeout(timeoutId);
      if (response.status === 503 && !AUTH_PATHS.includes(path)) {
        const elapsed = Date.now() - start;
        if (elapsed >= maxTotalMs || attempt >= maxRetries) {
          return response;
        }
        setStatus("Connecting to server...", "info");
        await new Promise((r) => setTimeout(r, retryDelay));
        attempt++;
        continue;
      }
      if (response.status === 401 && !AUTH_PATHS.includes(path)) {
        localStorage.removeItem('examguard_token');
        localStorage.removeItem('token');
        localStorage.removeItem('adminToken');
        localStorage.removeItem('examguard_session_id');
        if (!window.location.pathname.includes('login.html')) {
          window.location.href = 'login.html';
        }
        return response;
      }
      return response;
    } catch (err) {
      clearTimeout(timeoutId);
      const elapsed = Date.now() - start;
      // Treat abort (timeout) or network errors as transient
      const isTransient = err.name === 'AbortError' || err instanceof TypeError;
      if (isTransient) {
        if (elapsed >= maxTotalMs || attempt >= maxRetries) {
          throw new Error(backendUnavailableMessage());
        }
        setStatus("Waking up server... Please wait a moment.", "info");
        await new Promise((r) => setTimeout(r, retryDelay));
        attempt++;
        continue;
      }
      throw err;
    }
  }
}

function getInviteTokenFromUrl() {
  const params = new URLSearchParams(window.location.search);
  return params.get("invite") || params.get("invite_token") || params.get("token");
}

function clearInviteTokenFromUrl() {
  const url = new URL(window.location.href);
  url.searchParams.delete("invite");
  url.searchParams.delete("invite_token");
  url.searchParams.delete("token");
  window.history.replaceState({}, document.title, `${url.pathname}${url.search}${url.hash}`);
}

async function postJson(path, payload) {
  const response = await apiFetch(path, {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: "Request failed" }));
    throw new Error(errorMessageFromPayload(error));
  }

  return response.json();
}

async function patchJson(path, payload) {
  const response = await apiFetch(path, {
    method: "PATCH",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload || {}),
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: "Request failed" }));
    throw new Error(errorMessageFromPayload(error));
  }

  return response.json();
}

async function putJson(path, payload) {
  const response = await apiFetch(path, {
    method: "PUT",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: "Request failed" }));
    throw new Error(errorMessageFromPayload(error));
  }

  return response.json();
}

async function getJson(path) {
  const response = await apiFetch(path, {
    headers: authHeaders(),
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: "Request failed" }));
    throw new Error(errorMessageFromPayload(error));
  }

  return response.json();
}

function notifyStudentReady() {
  if (studentReadyNotified) return;
  studentReadyNotified = true;
  window.ExamGuardTracking?.sendEvent?.(
    "EXAM_START",
    "Student exam context initialized.",
    { trigger: "student_ready" }
  );
  document.dispatchEvent(new CustomEvent("examguard:student-ready"));
}

function showExamAccessGate(message = "Use the email exam link to begin. ExamGuard Browser and system checks will run before the exam starts.") {
  const holder = qs("[data-question-list]");
  if (!holder) return;

  holder.innerHTML = `
    <article class="question-area">
      <h2>Invitation Required</h2>
      <p class="muted">${escapeHtml(message)}</p>
    </article>
  `;
}

function setExamSurfaceForPinGate(active) {
  const cameraPanel = qs("[data-camera-panel]");
  if (cameraPanel) cameraPanel.hidden = active;

  [
    "[data-workspace]",
    "[data-lock-screen]",
    "[data-precheck-panel]",
  ].forEach((selector) => {
    const element = qs(selector);
    if (element && active) element.hidden = true;
  });

  const pinGate = qs("[data-invite-pin-gate]");
  if (pinGate) pinGate.hidden = !active;
}

async function startInviteExam() {
  const inviteToken = getInviteTokenFromUrl();
  if (!inviteToken) {
    setExamStatus("Invitation token is missing. Open a fresh exam link.", "warning");
    return;
  }

  clearStudentAccess();
  setExamSurfaceForPinGate(true);
  const linkStatus = qs("[data-invite-link-status]");
  if (linkStatus) linkStatus.textContent = "Verifying your one-time exam link...";
  setExamStatus("Starting exam from your secure invitation link...");
  try {
    const data = await postJson("/auth/verify-invite", {
      token: inviteToken,
    });
    saveToken(data.access_token, data.session_id);
    localStorage.setItem("user_role", "student");
    clearInviteTokenFromUrl();
    setExamSurfaceForPinGate(false);
    setExamStatus("Invitation verified. Opening exam...", "success");

    const isQuestionExamPage = Boolean(qs("[data-question-list]"));
    const isCodingExamPage = Boolean(qs("[data-coding-contest]"));
    if (isQuestionExamPage) {
      await loadQuestions();
    }
    if (isCodingExamPage) {
      notifyStudentReady();
    }
  } catch (error) {
    if (linkStatus) linkStatus.textContent = error.message;
    setExamStatus(error.message, "warning");
  }
}

window.ExamGuardStartInvite = startInviteExam;

function persistStudentAuthAndRedirect(data) {
  localStorage.removeItem("examguard_admin_token");
  localStorage.removeItem("adminToken");
  localStorage.removeItem("examguard_is_super_admin");
  saveToken(data.access_token, data.session_id || "");
  localStorage.setItem("user_role", "student");
  if (data.institute_name) {
    localStorage.setItem("examguard_institute_name", data.institute_name);
  }
  if (data.roll_no) {
    localStorage.setItem("examguard_roll_no", data.roll_no);
  }
  if (data.full_name) {
    localStorage.setItem("examguard_student_name", data.full_name);
  }
  window.location.href = data.redirect_url || "student-dashboard.html";
}

async function handleStudentLogin(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const rollNo = (form.roll_no?.value || form.rollNo?.value || form.student_roll_no?.value || "").trim();
  const pin = (form.pin?.value || form.studentPin?.value || form.student_pin?.value || "").trim();

  try {
    const data = await postJson("/auth/verify-pin", {
      roll_no: rollNo,
      rollNo,
      pin,
      studentPin: pin,
      student_pin: pin,
    });
    setStatus("Login successful. Opening dashboard...", "success");
    persistStudentAuthAndRedirect(data);
  } catch (error) {
    setStatus(error.message, "warning");
  }
}

async function handleStudentPasswordLogin(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const email = (form.email?.value || "").trim();
  const rollNo = (form.roll_no?.value || "").trim();
  const password = form.password?.value || "";
  if (!email || !password) {
    setStatus("Please enter coaching student email and password.", "warning");
    return;
  }
  showBusy("Signing in to student portal…");
  try {
    const data = await postJson("/auth/student-password-login", {
      email,
      roll_no: rollNo || null,
      password,
    });
    setStatus("Login successful! Opening your exams & results...", "success");
    persistStudentAuthAndRedirect(data);
  } catch (error) {
    setStatus(error.message, "warning");
  }
}

async function handleStudentPasswordRegister(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const coachingEmail = (form.coaching_email?.value || "").trim();
  const name = (form.name?.value || "").trim();
  const rollNo = (form.roll_no?.value || "").trim();
  const phone = (form.phone?.value || "").trim();
  const password = form.password?.value || "";
  if (!coachingEmail || !name || !rollNo || !password) {
    setStatus("Please fill coaching email, full name, roll number, and password.", "warning");
    return;
  }
  showBusy("Creating your student account…");
  try {
    const data = await postJson("/auth/student-register-password", {
      coaching_email: coachingEmail,
      name,
      roll_no: rollNo,
      phone: phone || null,
      password,
    });
    setStatus("Password created! Opening your exams & results...", "success");
    persistStudentAuthAndRedirect(data);
  } catch (error) {
    setStatus(error.message, "warning");
  }
}

async function populateCoachingStudentEmailPickers() {
  const loginSel = qs("#stuLoginCoachingPicker");
  const regSel = qs("#stuRegCoachingPicker");
  if (!loginSel && !regSel) return;
  try {
    const list = await getJson("/auth/coaching-student-emails");
    if (!Array.isArray(list) || !list.length) return;
    const optionsHtml = list
      .map(
        (c) =>
          `<option value="${escapeHtml(c.shared_student_email)}">${escapeHtml(c.name)} (${escapeHtml(c.shared_student_email)})</option>`
      )
      .join("");
    if (loginSel) {
      loginSel.innerHTML = `<option value="">-- Coaching chunein (${list.length} available) --</option>${optionsHtml}`;
      loginSel.addEventListener("change", () => {
        const inp = qs('#student-pw-login-form input[name="email"]');
        if (inp && loginSel.value) inp.value = loginSel.value;
      });
    }
    if (regSel) {
      regSel.innerHTML = `<option value="">-- Coaching chunein (${list.length} available) --</option>${optionsHtml}`;
      regSel.addEventListener("change", () => {
        const inp = qs('#student-pw-register-form input[name="coaching_email"]');
        if (inp && regSel.value) inp.value = regSel.value;
      });
    }
    const params = new URLSearchParams(window.location.search);
    const presetEmail = params.get("coaching_email") || params.get("student_email") || "";
    if (presetEmail) {
      const loginInp = qs('#student-pw-login-form input[name="email"]');
      const regInp = qs('#student-pw-register-form input[name="coaching_email"]');
      if (loginInp) loginInp.value = presetEmail;
      if (regInp) regInp.value = presetEmail;
      if (loginSel) loginSel.value = presetEmail;
      if (regSel) regSel.value = presetEmail;
    }
  } catch (_err) {
    // Non-blocking: students can still type coaching shared email manually
  }
}

async function handleAdminLogin(event) {
  event.preventDefault();
  const form = event.currentTarget;

  const usernameInput = form.querySelector('[name="username"]') || form.querySelector('[name="email"]');
  const passwordInput = form.querySelector('[name="password"]');

  if (!usernameInput || !passwordInput) {
    setStatus("Login form is missing username/email or password fields.", "warning");
    return;
  }

  const username = usernameInput.value.trim();
  const password = passwordInput.value;
  const mfaInput = form.querySelector('[name="mfa_code"]');
  const mfaCode = mfaInput ? mfaInput.value.trim() : "";

  if (!username || !password) {
    setStatus("Please enter both username/email and password.", "warning");
    return;
  }

  showBusy("Signing in to portal…");

  try {
    const payload = { username, password };
    if (mfaCode) payload.mfa_code = mfaCode;
    const data = await postJson("/auth/admin-login", payload);
    saveToken(data.access_token);
    sessionStorage.setItem('examguard_admin_session', 'true');
    localStorage.setItem('user_role', data.role || 'admin');
    localStorage.setItem('examguard_admin_token', data.access_token);
    localStorage.setItem('examguard_admin_user', username);
    localStorage.setItem('examguard_is_super_admin', data.is_super_admin ? 'true' : 'false');
    if (data.institute_name) {
      localStorage.setItem('examguard_institute_name', data.institute_name);
      setStatus(`✅ Logged in (${data.role}) – opening portal…`, "success");
    } else {
      localStorage.removeItem('examguard_institute_name');
      setStatus("✅ Login successful – opening portal…", "success");
    }

    const targetUrl =
      data.redirect_url ||
      (data.is_super_admin || data.role === "admin"
        ? "super-admin.html"
        : data.role === "teacher"
          ? "teacher.html"
          : data.role === "invigilator"
            ? "invigilator.html"
            : data.role === "parent"
              ? "parent.html"
              : data.role === "student"
                ? "student-dashboard.html"
                : "admin.html");

    if (window.location.pathname.includes("admin.html") && targetUrl === "admin.html") {
      const loginCard = qs("#adminLoginCard");
      const content = qs("#adminDashboardContent");
      if (loginCard) loginCard.style.display = "none";
      if (content) content.style.display = "block";
      await initializeAdminDashboard();
      window.ExamGuardLoadCreditUsage?.();
      window.ExamGuardPortal?.checkAndPromptRating?.();
    } else {
      window.location.href = targetUrl;
    }
  } catch (error) {
    if (String(error.message || "").includes("MFA_REQUIRED")) {
      const mfaWrap = document.getElementById("mfaInputWrap");
      if (mfaWrap) mfaWrap.style.display = "block";
      setStatus("MFA enabled: please enter your 6-digit authenticator code and click Sign In again.", "warning");
      return;
    }
    setStatus(error.message || "Invalid credentials.", "warning");
  }
}

function handleAdminLogout() {
  sessionStorage.removeItem("examguard_admin_session");
  sessionStorage.removeItem("eg_rating_prompt_skipped");
  localStorage.removeItem("examguard_admin_token");
  localStorage.removeItem("adminToken");
  localStorage.removeItem("examguard_token");
  localStorage.removeItem("token");
  localStorage.removeItem("user_role");
  localStorage.removeItem("examguard_admin_user");
  localStorage.removeItem("examguard_is_super_admin");
  localStorage.removeItem("examguard_institute_name");
  window.location.href = "login.html?tab=admin";
}

const mcqState = {
  questions: [],
  currentIndex: 0,
  answers: {},
  markedForReview: new Set(),
};

function renderMcqWorkspace() {
  const holder = qs("[data-question-list]");
  if (!holder || !mcqState.questions.length) return;

  const total = mcqState.questions.length;
  const current = mcqState.questions[mcqState.currentIndex];
  if (!current) return;
  const qId = current.id;
  const answeredCount = Object.keys(mcqState.answers).length;
  const currentSelected = mcqState.answers[qId];
  const isMarked = mcqState.markedForReview.has(qId);
  const optionIds = Array.isArray(current.option_ids) ? current.option_ids : null;
  const selectedSlotIdx = currentSelected && optionIds ? optionIds.indexOf(currentSelected) : -1;
  const selectedDisplayLetter = selectedSlotIdx >= 0 ? String.fromCharCode(65 + selectedSlotIdx) : currentSelected;

  const countBadge = qs("[data-mcq-count-badge]");
  if (countBadge) countBadge.textContent = `${answeredCount}/${total} Answered`;

  holder.innerHTML = `
    <div class="mcq-split-layout">
      <!-- Left: Active Question Card -->
      <section class="mcq-question-card">
        <div class="mcq-q-header">
          <div class="mcq-q-meta">
            <span class="mcq-q-number-pill">Question ${mcqState.currentIndex + 1} of ${total}</span>
            <span class="mcq-type-badge">Multiple Choice (MCQ)</span>
            <span class="mcq-points-badge">+4.0 Marks</span>
          </div>
          <div class="mcq-q-actions">
            <button type="button" class="btn-mcq-tool ${isMarked ? 'active' : ''}" id="btnMarkReview" title="Mark this question to review later">
              ${isMarked ? '★ Marked for Review' : '☆ Mark for Review'}
            </button>
            <button type="button" class="btn-mcq-tool" id="btnClearResponse" title="Clear your selected answer">
              🧹 Clear Choice
            </button>
          </div>
        </div>

        <div class="mcq-q-body">
          <h2 class="mcq-q-title">${escapeHtml(current.question)}</h2>
          
          <div class="mcq-options-grid">
            ${(current.options || [])
      .map((optionText, idx) => {
        const displayLetter = String.fromCharCode(65 + idx);
        const canonicalValue = (optionIds && optionIds[idx]) || displayLetter;
        const isSelected = currentSelected === canonicalValue;
        return `
                  <label class="mcq-option-item ${isSelected ? 'selected' : ''}">
                    <div class="mcq-option-letter">${displayLetter}</div>
                    <input
                      type="radio"
                      name="q${qId}"
                      value="${canonicalValue}"
                      data-question-id="${qId}"
                      ${isSelected ? 'checked' : ''}
                    />
                    <span class="mcq-option-text">${escapeHtml(optionText)}</span>
                    <span class="mcq-check-bubble">${isSelected ? '✓' : ''}</span>
                  </label>
                `;
      })
      .join("")}
          </div>
        </div>

        <div class="mcq-q-footer">
          <button type="button" class="button-secondary btn-mcq-nav" id="btnPrevQ" ${mcqState.currentIndex === 0 ? 'disabled' : ''}>
            ← Previous
          </button>
          <div class="mcq-footer-status">
            ${currentSelected ? `<span class="mcq-saved-pill">✓ Saved (Option ${escapeHtml(selectedDisplayLetter)})</span>` : '<span class="muted">Not answered yet</span>'}
          </div>
          <button type="button" class="btn-glow btn-mcq-nav" id="btnNextQ">
            ${mcqState.currentIndex === total - 1 ? 'Save & Review' : 'Save & Next →'}
          </button>
        </div>
      </section>

      <!-- Right: Question Palette & Navigation Grid -->
      <aside class="mcq-palette-panel">
        <div class="palette-header">
          <h3>Question Palette</h3>
          <p class="muted">Quickly jump to any question</p>
        </div>

        <div class="palette-legend">
          <div class="legend-item"><span class="legend-dot dot-answered"></span> Answered (${answeredCount})</div>
          <div class="legend-item"><span class="legend-dot dot-unanswered"></span> Unanswered (${total - answeredCount})</div>
          <div class="legend-item"><span class="legend-dot dot-review"></span> Marked (${mcqState.markedForReview.size})</div>
        </div>

        <div class="palette-grid">
          ${mcqState.questions
      .map((q, idx) => {
        const isAns = Boolean(mcqState.answers[q.id]);
        const isRev = mcqState.markedForReview.has(q.id);
        const isCurr = idx === mcqState.currentIndex;
        let stateClass = "unanswered";
        if (isRev) stateClass = "review";
        else if (isAns) stateClass = "answered";
        if (isCurr) stateClass += " active-current";

        return `
                <button type="button" class="palette-btn ${stateClass}" data-goto-index="${idx}">
                  ${idx + 1}
                </button>
              `;
      })
      .join("")}
        </div>

        <div class="palette-progress-wrap">
          <div class="progress-bar-bg">
            <div class="progress-bar-fill" style="width: ${Math.round((answeredCount / total) * 100)}%;"></div>
          </div>
          <span class="progress-text">${Math.round((answeredCount / total) * 100)}% Complete</span>
        </div>

        <div class="palette-footer-actions">
          <button type="button" class="btn-glow" id="btnSubmitMcqSection" style="width:100%;padding:12px;">
            🚀 Finalize Objective Section
          </button>
        </div>
      </aside>
    </div>
  `;

  // Attach Radio change events
  holder.querySelectorAll("input[type='radio']").forEach((input) => {
    input.addEventListener("change", async (e) => {
      mcqState.answers[qId] = e.target.value;
      await submitAnswer(e);
      renderMcqWorkspace();
    });
  });

  // Attach Palette Buttons
  holder.querySelectorAll("[data-goto-index]").forEach((btn) => {
    btn.addEventListener("click", () => {
      mcqState.currentIndex = Number(btn.dataset.gotoIndex);
      renderMcqWorkspace();
    });
  });

  // Previous Button
  holder.querySelector("#btnPrevQ")?.addEventListener("click", () => {
    if (mcqState.currentIndex > 0) {
      mcqState.currentIndex -= 1;
      renderMcqWorkspace();
    }
  });

  // Next / Save & Next Button
  holder.querySelector("#btnNextQ")?.addEventListener("click", () => {
    if (mcqState.currentIndex < total - 1) {
      mcqState.currentIndex += 1;
      renderMcqWorkspace();
    } else {
      showMcqSectionSummaryModal();
    }
  });

  // Mark for Review
  holder.querySelector("#btnMarkReview")?.addEventListener("click", () => {
    if (mcqState.markedForReview.has(qId)) {
      mcqState.markedForReview.delete(qId);
    } else {
      mcqState.markedForReview.add(qId);
    }
    renderMcqWorkspace();
  });

  // Clear Response
  holder.querySelector("#btnClearResponse")?.addEventListener("click", () => {
    delete mcqState.answers[qId];
    renderMcqWorkspace();
  });

  // Submit Section
  holder.querySelector("#btnSubmitMcqSection")?.addEventListener("click", () => {
    showMcqSectionSummaryModal();
  });
}

function renderInlineMcqInstantResultCard(result, fallbackAnswered, fallbackTotal) {
  const host = qs("[data-mcq-workspace]") || qs("[data-question-list]");
  if (!host) return;
  const r = result || {};
  const hasScore = typeof r.score !== "undefined" && r.score !== null;
  const answered = hasScore ? Number(r.answered_count ?? fallbackAnswered) : fallbackAnswered;
  const totalQ = hasScore ? Number(r.total_questions || fallbackTotal || 0) : fallbackTotal;
  const bd = hasScore && Array.isArray(r.question_breakdown) ? r.question_breakdown : [];

  const bdHtml = bd.length
    ? `
      <div style="margin-top:16px;text-align:left;">
        <button type="button" id="btnMainToggleBd" class="button button-secondary" style="width:100%;padding:10px 14px;font-weight:700;">
          📋 Sahi / Galat Questions Dekhein (${bd.length} Questions) ▾
        </button>
        <div id="mainResultBdList" style="display:none;margin-top:10px;max-height:320px;overflow-y:auto;gap:8px;flex-direction:column;">
          ${bd.map((item) => {
      const isOk = item.status === "CORRECT";
      const isWrong = item.status === "WRONG";
      const col = isOk ? "rgba(52,211,153,0.45)" : isWrong ? "rgba(248,113,113,0.45)" : "rgba(148,163,184,0.28)";
      const badge = isOk ? "✅ Sahi" : isWrong ? "❌ Galat" : "⏭️ Skipped";
      return `
              <div style="background:rgba(15,23,42,0.85);border:1px solid ${col};border-radius:10px;padding:10px 12px;">
                <div style="display:flex;justify-content:space-between;font-size:0.8rem;"><strong>Q${Number(item.q_no)}</strong><span>${badge}</span></div>
                <div style="font-size:0.84rem;color:#f1f5f9;margin-top:4px;">${escapeHtml(item.question || "")}</div>
                <div class="muted" style="font-size:0.78rem;margin-top:4px;">
                  Your Answer: <strong>${escapeHtml(item.your_option || "—")}</strong> · Correct: <strong style="color:#34d399;">${escapeHtml(item.correct_option || "—")}</strong>
                </div>
              </div>
            `;
    }).join("")}
        </div>
      </div>
    `
    : "";

  host.hidden = false;
  host.innerHTML = `
    <div class="card exam-hero-card" style="max-width:620px;margin:28px auto;text-align:center;padding:30px 22px;border:1px solid rgba(0,230,118,0.4);">
      <div style="font-size:44px;margin-bottom:8px;">🏆</div>
      <div class="hero-shield-badge" style="border-color:#10b981;color:#34d399;">Instant Exam Result</div>
      <h2 style="margin:14px 0 8px;">Exam Submitted Successfully</h2>
      ${hasScore ? `
        <div style="background:linear-gradient(135deg,rgba(16,185,129,0.16),rgba(14,165,233,0.12));border:1px solid ${r.passed ? "rgba(52,211,153,0.45)" : "rgba(251,191,36,0.45)"};border-radius:14px;padding:18px;margin:14px 0;">
          <div style="font-size:2rem;font-weight:800;color:${r.passed ? "#34d399" : "#fbbf24"};">
            ${Number(r.score)} / ${Number(r.max_marks)} <span style="font-size:1.1rem;color:#f8fafc;">(${Number(r.percentage)}%)</span>
          </div>
          <div style="margin-top:6px;font-weight:700;color:${r.passed ? "#34d399" : "#fbbf24"};">
            ${r.passed ? "✅ PASSED (उत्तीर्ण)" : "📘 COMPLETED"}
          </div>
          <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:12px;font-size:0.85rem;">
            <div><span class="muted">Correct:</span> <strong style="color:#34d399;">${Number(r.correct_count ?? 0)}</strong></div>
            <div><span class="muted">Wrong:</span> <strong style="color:#f87171;">${Number(r.wrong_count ?? 0)}</strong></div>
            <div><span class="muted">Skipped:</span> <strong>${Number(r.unanswered_count ?? 0)}</strong></div>
          </div>
        </div>
      ` : `<p class="muted">Answered ${answered} of ${totalQ} questions. View full result in your Student Portal.</p>`}
      ${bdHtml}
      <div style="display:grid;gap:10px;margin-top:18px;">
        ${hasScore ? `<button type="button" id="btnMainPrintResult" class="button button-secondary">🖨️ Print / Save Scorecard</button>` : ""}
        <a href="student-dashboard.html" class="btn-glow" style="text-align:center;text-decoration:none;padding:12px;">📊 View My Student Portal &amp; History</a>
        <a href="../../index.html" class="button button-secondary" style="text-align:center;text-decoration:none;">🏠 Return to Home</a>
      </div>
    </div>
  `;

  qs("#btnMainToggleBd")?.addEventListener("click", () => {
    const el = qs("#mainResultBdList");
    if (el) el.style.display = el.style.display === "flex" ? "none" : "flex";
  });
  qs("#btnMainPrintResult")?.addEventListener("click", () => {
    const el = qs("#mainResultBdList");
    if (el) el.style.display = "flex";
    window.print();
  });
}

async function showMcqSectionSummaryModal() {
  const total = mcqState.questions.length;
  const answered = Object.keys(mcqState.answers).length;
  const unanswered = total - answered;
  const marked = mcqState.markedForReview.size;

  if (!confirm(`Objective Exam Summary:\n\n• Total Questions: ${total}\n• Answered: ${answered}\n• Unanswered: ${unanswered}\n• Marked for Review: ${marked}\n\nDo you want to submit & view your result?`)) {
    return;
  }

  // Batch-flush all selected answers first so zero answers are lost
  const batchList = Object.entries(mcqState.answers).map(([qId, opt]) => ({
    question_id: Number(qId),
    selected_option: opt,
  }));
  if (batchList.length && getToken()) {
    try {
      await postJson("/exam/answers/batch", { answers: batchList });
    } catch (_e) {
      // ignore if individual answers already saved
    }
  }

  const codingTab = qs('[data-switch-section="coding"]');
  const hasCodingSection = Boolean(codingTab && qs('[data-problem-tabs]') && qs('[data-workspace]'));
  if (hasCodingSection && codingTab) {
    setStatus("Objective exam responses submitted! Moving to Coding section...", "success");
    codingTab.click();
    return;
  }

  // Standalone MCQ / Invite-Link MCQ flow: finalize session and immediately show result!
  let instantResult = null;
  if (getToken()) {
    try {
      const endData = await postJson("/exam/timestamp?event=EXAM_END", {});
      if (endData && endData.result) instantResult = endData.result;
    } catch (_err) {
      try {
        const stData = await getJson("/exam/session-status");
        if (stData && stData.result) instantResult = stData.result;
      } catch (_e2) { }
    }
  }
  try {
    window.ExamGuardDesktop?.notifyExamSubmitted?.();
    window.ExamGuardLockdown?.markSubmitted?.();
    window.ExamGuardMobileLockdown?.deactivate?.();
    if (document.fullscreenElement) document.exitFullscreen().catch(() => { });
  } catch (_e) { }
  setStatus("Exam submitted! Instant result ready.", "success");
  renderInlineMcqInstantResultCard(instantResult, answered, total);
}

async function loadQuestions() {
  const holder = qs("[data-question-list]");
  if (!holder) return;

  if (!getToken()) {
    showExamAccessGate();
    setStatus("Exam access requires your invitation link.", "warning");
    return;
  }

  try {
    const response = await apiFetch("/exam/questions", {
      headers: authHeaders(),
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ detail: "Questions could not be loaded." }));
      const message = errorMessageFromPayload(error, "Questions could not be loaded.");
      setStatus(message, "warning");
      if (response.status === 401 || response.status === 403) {
        showExamAccessGate("Your exam access token is invalid or expired. Open a fresh invitation link.");
      }
      return;
    }
    const questions = await response.json();
    mcqState.questions = questions || [];
    if (mcqState.questions.length) {
      renderMcqWorkspace();
      const mcqContainer = qs("[data-mcq-workspace]");
      if (mcqContainer) mcqContainer.hidden = false;
    } else {
      holder.innerHTML = `
        <div class="card" style="text-align:center;padding:40px;">
          <h3>No Objective Questions Available</h3>
          <p class="muted">This exam is currently configured for programming problems.</p>
        </div>
      `;
    }
  } catch (err) {
    setStatus("Failed to connect to exam server.", "warning");
  }
}

async function submitAnswer(event) {
  const input = event.currentTarget;
  const questionId = Number(input.dataset.questionId);

  try {
    await postJson("/exam/answers", {
      question_id: questionId,
      selected_option: input.value,
    });
    setStatus(`Answer saved for question ${questionId}.`, "success");
  } catch (error) {
    setStatus(error.message, "warning");
  }
}

function renderImportResult(data, targetSelector = "[data-import-result]") {
  const holder = qs(targetSelector);
  if (!holder || !data) return;

  const failures = data.failed_invites || [];
  const hasImportCounts = "inserted" in data || "updated" in data;
  holder.innerHTML = `
    <p><strong>Total:</strong> ${Number(data.total_students || 0)}</p>
    ${hasImportCounts
      ? `<p><strong>Inserted:</strong> ${Number(data.inserted || 0)} / <strong>Updated:</strong> ${Number(data.updated || 0)}</p>`
      : ""
    }
    <p><strong>Invites sent:</strong> ${Number(data.invites_sent || 0)} / <strong>Failed:</strong> ${Number(data.invites_failed || 0)}</p>
    ${failures.length
      ? `<ul>${failures
        .map(
          (item) =>
            `<li>${escapeHtml(item.email)}: ${escapeHtml(item.error)}</li>`
        )
        .join("")}</ul>`
      : ""
    }
  `;
}

async function uploadCsv(event) {
  event.preventDefault();
  const fileInput = qs("#studentsCsv");
  if (!fileInput?.files?.length) {
    setStatus("Please choose a CSV or Excel file.", "warning");
    return;
  }

  const file = fileInput.files[0];
  // If Excel, send as-is (backend handles). For CSV, clean client-side.
  let uploadFile = file;
  if (file.name.toLowerCase().endsWith(".csv")) {
    try {
      const text = await file.text();
      const lines = text.split(/\r?\n/).filter(l => l.trim() !== "");
      if (lines.length === 0) {
        setStatus("CSV file is empty.", "warning");
        return;
      }
      const header = lines[0].split(",");
      const emailIdx = header.findIndex(h => h.trim().toLowerCase() === "email");
      if (emailIdx === -1) {
        // No email column, send original
      } else {
        const cleanedLines = [lines[0]];
        for (let i = 1; i < lines.length; i++) {
          const cols = lines[i].split(",");
          const emailVal = cols[emailIdx]?.trim();
          if (emailVal && emailVal.includes("@")) {
            cleanedLines.push(lines[i]);
          }
        }
        if (cleanedLines.length === 1) {
          setStatus("No valid rows with email found in CSV.", "warning");
          return;
        }
        const cleanedText = cleanedLines.join("\n");
        uploadFile = new Blob([cleanedText], { type: "text/csv" });
      }
    } catch (e) {
      // If any parsing error, fall back to original file
      console.warn("CSV client-side cleaning failed, sending original", e);
    }
  }

  const formData = new FormData();
  formData.append("file", uploadFile, file.name);

  const sendInvitesEl = qs("#sendInvitesOnUpload");
  const sendInvitesFlag = sendInvitesEl ? sendInvitesEl.checked : true;
  formData.append("send_invites", sendInvitesFlag ? "true" : "false");
  const strictModeEl = qs("#sendInvitesStrictMode");
  formData.append("strict_mode", strictModeEl?.checked ? "true" : "false");

  const submitBtn = qs("#uploadSubmitBtn");
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = "⏳ Uploading & Sending Invites...";
  }

  try {
    const response = await apiFetch("/admin/import-students", {
      method: "POST",
      headers: authHeaders(),
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ detail: "Upload failed" }));
      throw new Error(errorMessageFromPayload(error, "Upload failed"));
    }
    const data = await response.json();
    renderImportResult(data);
    const msg = `Students imported: ${data.total_students} total (Inserted: ${data.inserted}, Updated: ${data.updated}). Invites sent: ${data.invites_sent}, Failed: ${data.invites_failed}.`;
    setStatus(msg, data.invites_failed ? "warning" : "success");
    showToast(msg, data.invites_failed ? "warning" : "success");
    await loadStudentsList();
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = "🚀 Upload & Send Invites";
    }
  }
}

function showToast(message, type = "info", duration = 4500) {
  const container = qs("#toastContainer");
  if (!container) return;
  const icons = {
    success: "✅",
    warning: "⚠️",
    error: "❌",
    info: "ℹ️",
  };
  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  toast.innerHTML = `
    <span style="font-size: 1.2rem;">${icons[type] || "ℹ️"}</span>
    <div style="flex: 1;">
      <div style="font-weight: 700; font-size: 0.8rem; letter-spacing: 0.5px; text-transform: uppercase; margin-bottom: 2px;">${type}</div>
      <div>${escapeHtml(message)}</div>
    </div>
  `;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = "0";
    toast.style.transform = "translateX(40px)";
    setTimeout(() => toast.remove(), 300);
  }, duration);
}

let adminStudentsList = [];
let currentStudentFilter = "all";
let studentSearchQuery = "";

async function loadStudentsList() {
  if (!getToken()) return;
  try {
    const students = await getJson("/admin/students");
    adminStudentsList = Array.isArray(students) ? students : [];
    updateStudentStats();
    renderStudentsTable();
  } catch (error) {
    console.warn("Failed to load students list", error);
  }
}

function updateStudentStats() {
  const total = adminStudentsList.length;
  const sent = adminStudentsList.filter((s) => (s.invite_status || "").toUpperCase() === "SENT").length;
  const failed = adminStudentsList.filter((s) => (s.invite_status || "").toUpperCase() === "FAILED").length;
  const pending = adminStudentsList.filter((s) => !s.invite_status || s.invite_status.toUpperCase() === "PENDING").length;

  if (qs("#statTotalStudents")) qs("#statTotalStudents").textContent = total;
  if (qs("#statInvitesSent")) qs("#statInvitesSent").textContent = sent;
  if (qs("#statInvitesPending")) qs("#statInvitesPending").textContent = pending + failed;

  if (qs("#countFilterAll")) qs("#countFilterAll").textContent = total;
  if (qs("#countFilterSent")) qs("#countFilterSent").textContent = sent;
  if (qs("#countFilterPending")) qs("#countFilterPending").textContent = pending;
  if (qs("#countFilterFailed")) qs("#countFilterFailed").textContent = failed;
}

function renderStudentsTable() {
  const tbody = qs("#studentsTableBody");
  if (!tbody) return;

  let filtered = adminStudentsList;
  if (currentStudentFilter === "sent") {
    filtered = filtered.filter((s) => (s.invite_status || "").toUpperCase() === "SENT");
  } else if (currentStudentFilter === "pending") {
    filtered = filtered.filter((s) => !s.invite_status || s.invite_status.toUpperCase() === "PENDING");
  } else if (currentStudentFilter === "failed") {
    filtered = filtered.filter((s) => (s.invite_status || "").toUpperCase() === "FAILED");
  }

  if (studentSearchQuery) {
    const q = studentSearchQuery.toLowerCase();
    filtered = filtered.filter(
      (s) =>
        (s.name || "").toLowerCase().includes(q) ||
        (s.email || "").toLowerCase().includes(q) ||
        (s.roll_no || "").toLowerCase().includes(q)
    );
  }

  if (!filtered.length) {
    tbody.innerHTML = `
      <tr>
        <td colspan="6" style="text-align: center; color: var(--muted); padding: 32px;">
          ${adminStudentsList.length === 0 ? "No students imported yet. Upload an Excel or CSV file above." : "No students match your filter or search."}
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = filtered
    .map((student) => {
      const status = (student.invite_status || "PENDING").toUpperCase();
      let badgeClass = "pending";
      if (status === "SENT") badgeClass = "sent";
      else if (status === "FAILED") badgeClass = "failed";

      const sentAt = student.invite_sent_at ? formatDateTime(student.invite_sent_at) : "Not sent yet";

      return `
        <tr data-student-row="${student.id}">
          <td><strong>${escapeHtml(student.roll_no || "-")}</strong></td>
          <td>${escapeHtml(student.name || "-")}</td>
          <td><code>${escapeHtml(student.email || "-")}</code></td>
          <td>
            <span class="status-tag ${badgeClass}">
              <span class="status-tag-dot"></span>
              ${status}
            </span>
          </td>
          <td class="muted" style="font-size: 0.82rem;">${escapeHtml(sentAt)}</td>
          <td>
            <div style="display: flex; gap: 8px;">
              <button type="button" class="button-secondary btn-sm" data-resend-student="${student.id}">
                ✉️ Resend
              </button>
              <button type="button" class="btn-icon-copy" data-copy-link="${student.id}" data-student-email="${escapeHtml(student.email)}">
                🔗 Copy Link
              </button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

async function resendStudentInvite(studentId) {
  const strictFlag = Boolean(qs("#sendInvitesStrictMode")?.checked);
  const query = strictFlag ? "?strict_mode=true" : "";
  try {
    const result = await postJson(`/admin/students/${studentId}/resend-invite${query}`, {});
    showToast(result.message || "Invite sent successfully!", "success");
    await loadStudentsList();
  } catch (error) {
    showToast(`Failed to resend invite: ${error.message}`, "error");
  }
}

async function resendAllInvites() {
  const btn = qs("#resendAllInvitesBtn");
  const strictFlag = Boolean(qs("#sendInvitesStrictMode")?.checked);
  const strictSuffix = strictFlag ? "&strict_mode=true" : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Sending to all...";
  }
  try {
    const data = await postJson(`/admin/send-invites?resend_all=true${strictSuffix}`, {});
    const msg = `Dispatched: ${data.sent} sent, ${data.failed} failed.`;
    showToast(msg, data.failed ? "warning" : "success");
    setStatus(msg, data.failed ? "warning" : "success");
    await loadStudentsList();
  } catch (error) {
    showToast(`Failed to send invites: ${error.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔄 Resend to All Students";
    }
  }
}

async function sendTestEmail() {
  const input = qs("[data-test-email-address]");
  const toEmail = input?.value.trim();
  if (!toEmail) {
    setStatus("Enter an email address for the delivery test.", "warning");
    showToast("Enter an email address for the delivery test.", "warning");
    input?.focus();
    return;
  }

  const btn = qs("#btnSendTestEmail");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Sending test email...";
  }

  try {
    const result = await postJson("/admin/email-test", { to_email: toEmail });
    setStatus(`Test email sent to ${result.to_email}.`, "success");
    showToast(`Test email successfully delivered to ${result.to_email}!`, "success");
  } catch (error) {
    setStatus(`Test email failed: ${error.message}`, "warning");
    showToast(`Test email failed: ${error.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Send Delivery Test";
    }
  }
}

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  setTimeout(() => {
    try {
      link.remove();
    } catch (_) { }
    URL.revokeObjectURL(url);
  }, 15000);
}

function filenameFromDisposition(headerValue, fallback) {
  if (!headerValue) return fallback;
  const utfMatch = headerValue.match(/filename\*=UTF-8''([^;]+)/i);
  if (utfMatch) return decodeURIComponent(utfMatch[1].replaceAll('"', ""));
  const match = headerValue.match(/filename="?([^";]+)"?/i);
  return match ? match[1] : fallback;
}

function safeFilenamePart(value) {
  return String(value || "Exam").replace(/[^A-Za-z0-9]+/g, "_").replace(/^_+|_+$/g, "") || "Exam";
}

function formatDateTime(value) {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  return date.toLocaleString();
}

function renderExamHistory(exams) {
  const holder = qs("[data-exam-history]");
  if (!holder) return;

  if (!Array.isArray(exams) || !exams.length) {
    holder.innerHTML = `
      <tr>
        <td class="table-empty" colspan="6">No exams scheduled yet.</td>
      </tr>
    `;
    return;
  }

  holder.innerHTML = exams
    .map((exam) => {
      const fallbackName = `Exam_Report_${Number(exam.id)}_${safeFilenamePart(exam.title)}.xlsx`;
      return `
        <tr>
          <td>
            <strong>${escapeHtml(exam.title)}</strong>
            <p class="muted" style="margin: 4px 0 0; font-size: 0.78rem;">ID #${Number(exam.id)}${exam.is_published ? " • Published" : " • Unpublished"}</p>
          </td>
          <td>${escapeHtml(formatDateTime(exam.start_time))}</td>
          <td>${escapeHtml(formatDateTime(exam.end_time))}</td>
          <td><span class="status-tag sent"><span class="status-tag-dot"></span>${escapeHtml(exam.status)}</span></td>
          <td>${Number(exam.students_submitted || 0)} candidates / ${Number(exam.total_submissions || 0)} submissions</td>
          <td>
            <button
              type="button"
              class="button-secondary btn-sm"
              data-download-exam-report="${Number(exam.id)}"
              data-report-filename="${escapeHtml(fallbackName)}"
            >
              📥 Download Excel
            </button>
          </td>
        </tr>
      `;
    })
    .join("");
}

async function loadExamHistory() {
  if (!qs("[data-exam-history]") || !getToken()) return;

  try {
    const data = await getJson("/admin/exam-history");
    renderExamHistory(data);
  } catch (error) {
    renderExamHistory([]);
    setStatus(error.message, "warning");
  }
}

function getCoachingExamFilterQuery() {
  const sel = qs("#coachingSubmissionExamFilter");
  const val = sel ? sel.value : "latest";
  if (val === "all") return "";
  if (val === "latest" || !val) return "?latest_only=true";
  return `?exam_id=${encodeURIComponent(val)}`;
}

async function loadCoachingExamFilterOptions() {
  const sel = qs("#coachingSubmissionExamFilter");
  if (!sel || !getToken()) return;
  try {
    const exams = await getJson("/exam/admin/coaching-exams");
    if (!Array.isArray(exams)) return;
    const prev = sel.value || "latest";
    const opts = [
      `<option value="latest">✨ Latest Generated Test Only</option>`,
      ...exams.map(
        (ex) => `<option value="${Number(ex.id)}">📝 ${escapeHtml(ex.title)} (${Number(ex.candidate_count || 0)} joined)</option>`
      ),
      `<option value="all">📚 All Tests Combined</option>`,
    ];
    sel.innerHTML = opts.join("");
    if ([...sel.options].some((o) => o.value === prev)) {
      sel.value = prev;
    } else {
      sel.value = "latest";
    }
  } catch (_) { }
}

async function loadCoachingSubmissions() {
  const tbody = qs("#coachingSubmissionsTableBody");
  const countEl = qs("#coachingSubmissionsCount");
  if (!tbody || !getToken()) return;

  await loadCoachingExamFilterOptions();
  try {
    const filterQ = getCoachingExamFilterQuery();
    const list = await getJson(`/exam/admin/coaching-submissions${filterQ}`);
    const submissions = Array.isArray(list) ? list : [];
    if (countEl) countEl.textContent = submissions.length;

    if (!submissions.length) {
      tbody.innerHTML = `
        <tr>
          <td colspan="7" style="text-align: center; color: var(--muted); padding: 32px;">
            No candidate submissions yet. As students take the exam from their mobile links, their names and scores will appear here in real-time.
          </td>
        </tr>
      `;
      return;
    }

    tbody.innerHTML = submissions
      .map((item) => {
        const isCompleted = item.status === "Completed";
        const statusBadge = isCompleted
          ? `<span class="status-tag sent"><span class="status-tag-dot"></span>Completed</span>`
          : `<span class="status-tag pending"><span class="status-tag-dot"></span>In Progress</span>`;

        const phoneFlag = (item.phone_violations && item.phone_violations > 0)
          ? `<span class="status-tag failed" style="background:rgba(239,68,68,0.25);color:#ef4444;border-color:#ef4444;font-weight:700;margin-left:6px;animation:pulse 1.5s infinite;">🚨 Phone Detected (${item.phone_violations}x)</span>`
          : "";

        const scoreText = item.total_questions > 0
          ? `<strong>${item.correct_count}</strong> / ${item.total_questions} Correct<div class="muted" style="font-size:0.74rem;">${item.answered_count} Solved / ${item.total_questions}</div>`
          : `${item.answered_count} Answered`;

        const pctText = item.total_questions > 0 ? `${item.score_percentage}%` : "-";
        const dateText = item.submitted_at
          ? formatDateTime(item.submitted_at)
          : (item.started_at ? formatDateTime(item.started_at) : "Just now");

        return `
          <tr>
            <td><strong>${escapeHtml(item.roll_no)}</strong></td>
            <td style="color:#fff;font-weight:600;">${escapeHtml(item.name)}</td>
            <td><span class="format-chip" style="color:#00f2fe;">${escapeHtml(item.coaching_name)}</span></td>
            <td>${scoreText}</td>
            <td><strong style="color:${item.score_percentage >= 50 ? '#34d399' : '#f59e0b'};">${pctText}</strong></td>
            <td><div style="display:flex;align-items:center;flex-wrap:wrap;gap:4px;">${statusBadge} ${phoneFlag}</div></td>
            <td class="muted" style="font-size:0.82rem;">${escapeHtml(dateText)}</td>
          </tr>
        `;
      })
      .join("");
  } catch (error) {
    console.warn("Failed to load coaching submissions", error);
  }
}

// ---------------------------------------------------------------------------
// MULTI-TENANT INSTITUTES & COACHINGS MANAGEMENT
// ---------------------------------------------------------------------------

let institutesDataCache = [];

async function loadInstitutesList() {
  const tbody = qs("#institutesTableBody");
  const countEl = qs("#statTotalInstitutes");
  if (!tbody || !getToken()) return;

  try {
    const list = await getJson("/admin/institutes");
    institutesDataCache = Array.isArray(list) ? list : [];
    if (countEl) countEl.textContent = institutesDataCache.length;
    renderInstitutesTable(institutesDataCache);
  } catch (err) {
    if (tbody) {
      tbody.innerHTML = `
        <tr>
          <td colspan="6" style="text-align:center; color:var(--warning); padding:20px;">
            Failed to load coachings: ${escapeHtml(err.message)}
          </td>
        </tr>
      `;
    }
  }
}

function renderInstitutesTable(institutes) {
  const tbody = qs("#institutesTableBody");
  if (!tbody) return;

  if (!institutes.length) {
    tbody.innerHTML = `
      <tr>
        <td colspan="6" style="text-align: center; color: var(--muted); padding: 32px;">
          No coaching centers added yet. Use the form on the left to add your first coaching/college.
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = institutes
    .map((inst) => {
      const activeBadge = inst.is_active
        ? `<span class="status-tag sent"><span class="status-tag-dot"></span>Active</span>`
        : `<span class="status-tag failed"><span class="status-tag-dot"></span>Inactive</span>`;

      return `
        <tr>
          <td>
            <div style="font-weight: 700; color: #fff;">${escapeHtml(inst.name)}</div>
            ${inst.email ? `<div class="muted" style="font-size: 0.75rem;">${escapeHtml(inst.email)}</div>` : ""}
          </td>
          <td>
            <code style="background: rgba(0, 242, 254, 0.1); color: #00f2fe; padding: 3px 8px; border-radius: 4px; font-weight: 700; font-size: 0.85rem;">
              ${escapeHtml(inst.username)}
            </code>
          </td>
          <td>
            <div>${escapeHtml(inst.contact_person || "-")}</div>
            ${inst.phone ? `<div class="muted" style="font-size: 0.75rem;">📞 ${escapeHtml(inst.phone)}</div>` : ""}
          </td>
          <td>${activeBadge}</td>
          <td style="font-size: 0.8rem; color: var(--muted);">${escapeHtml(inst.created_at || "-")}</td>
          <td>
            <div style="display: flex; gap: 6px; flex-wrap: wrap;">
              <button type="button" class="button-secondary btn-sm" onclick="window.ExamGuardAdmin.copyInstituteCreds('${inst.id}')" title="Copy login info for WhatsApp">
                📋 Copy Login
              </button>
              <button type="button" class="button-secondary btn-sm" onclick="window.ExamGuardAdmin.resetInstitutePasswordPrompt('${inst.id}', '${escapeHtml(inst.name)}')">
                🔑 New Pass
              </button>
              <button type="button" class="button-secondary btn-sm" onclick="window.ExamGuardAdmin.toggleInstituteStatus('${inst.id}')">
                ${inst.is_active ? "⏸️ Deactivate" : "▶️ Activate"}
              </button>
              <button type="button" class="button-danger btn-sm" onclick="window.ExamGuardAdmin.deleteInstitutePrompt('${inst.id}', '${escapeHtml(inst.name)}')">
                🗑️
              </button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

function wireInstituteManagement() {
  const form = qs("#createInstituteForm");
  if (form && !form.dataset.wired) {
    form.dataset.wired = "true";
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = qs("#instName")?.value.trim();
      const username = qs("#instUsername")?.value.trim();
      const password = qs("#instPassword")?.value;
      const contactPerson = qs("#instContact")?.value.trim() || null;
      const phone = qs("#instPhone")?.value.trim() || null;
      const email = qs("#instEmail")?.value.trim() || null;

      if (!name || !username || !password) {
        showToast("Please provide Coaching Name, Login ID, and Password.", "warning");
        return;
      }

      const submitBtn = qs("#btnCreateInstituteSubmit");
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "⏳ Creating...";
      }

      try {
        const payload = {
          name,
          username,
          password,
          contact_person: contactPerson,
          phone,
          email,
        };
        const created = await postJson("/admin/institutes", payload);
        showToast(`🎉 Coaching account "${created.name}" created successfully!`, "success", 4000);

        // Show WhatsApp ready message in success box
        const successBox = qs("#instCreateSuccessBox");
        const detailsEl = qs("#instCreatedDetailsText");
        const waCopyBtn = qs("#btnCopyInstWhatsappMsg");
        const origin = window.location.origin;
        const loginUrl = `${origin}/src/pages/admin.html`;

        const waMsg = `🎓 *ExamGuard AI – Coaching Admin Access*\n🏛️ *Institute:* ${name}\n🔗 *Login Portal:* ${loginUrl}\n👤 *Username (ID):* ${username}\n🔑 *Password:* ${password}\n\n👉 *Instructions:* Open the link above, enter your ID and password to upload questions, create exams, and view your students' real-time results.`;

        if (detailsEl) {
          detailsEl.innerHTML = `
            <div><strong>Institute:</strong> ${escapeHtml(name)}</div>
            <div><strong>Login ID:</strong> <code>${escapeHtml(username)}</code></div>
            <div><strong>Password:</strong> <code>${escapeHtml(password)}</code></div>
            <div style="margin-top:6px; font-size:0.75rem; color:#94a3b8;">Copy these credentials and share them with the coaching center.</div>
          `;
        }

        if (waCopyBtn) {
          waCopyBtn.onclick = () => {
            navigator.clipboard?.writeText(waMsg).then(
              () => showToast("📲 WhatsApp message copied to clipboard!", "success"),
              () => prompt("Copy WhatsApp message:", waMsg)
            );
          };
        }

        if (successBox) successBox.style.display = "block";

        form.reset();
        await loadInstitutesList();
      } catch (err) {
        showToast(err.message || "Failed to create coaching.", "warning");
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = "➕ Create Coaching Account (खाता बनाएं)";
        }
      }
    });
  }

  // Refresh button
  qs("#btnRefreshInstitutes")?.addEventListener("click", () => {
    loadInstitutesList();
    showToast("Institutes list refreshed.", "info", 1500);
  });

  // Search filter
  const searchInput = qs("#instituteSearchInput");
  searchInput?.addEventListener("input", (e) => {
    const q = e.target.value.toLowerCase().trim();
    if (!q) {
      renderInstitutesTable(institutesDataCache);
      return;
    }
    const filtered = institutesDataCache.filter(
      (inst) =>
        (inst.name && inst.name.toLowerCase().includes(q)) ||
        (inst.username && inst.username.toLowerCase().includes(q)) ||
        (inst.phone && inst.phone.toLowerCase().includes(q)) ||
        (inst.contact_person && inst.contact_person.toLowerCase().includes(q))
    );
    renderInstitutesTable(filtered);
  });
}

window.ExamGuardAdmin = {
  copyInstituteCreds: (id) => {
    const inst = institutesDataCache.find((item) => String(item.id) === String(id));
    if (!inst) return;
    const origin = window.location.origin;
    const loginUrl = `${origin}/src/pages/admin.html`;
    const msg = `🎓 *ExamGuard AI – Coaching Admin Access*\n🏛️ *Institute:* ${inst.name}\n🔗 *Login Portal:* ${loginUrl}\n👤 *Username / ID:* ${inst.username}\n\n👉 *Instructions:* Open the link above, enter your Username and Password to access your exam control panel, upload questions, and view student results.`;
    navigator.clipboard?.writeText(msg).then(
      () => showToast(`📋 Login details for "${inst.name}" copied to clipboard!`, "success"),
      () => {
        prompt("Copy Login Details:", msg);
      }
    );
  },

  resetInstitutePasswordPrompt: async (id, name) => {
    const newPass = prompt(`Enter new password for ${name}:`);
    if (!newPass || !newPass.trim()) return;
    try {
      showToast("Updating password...", "info", 1500);
      await postJson(`/admin/institutes/${id}/reset-password`, { new_password: newPass.trim() });
      showToast(`✅ Password reset successfully for ${name}!`, "success");
    } catch (err) {
      showToast(err.message, "warning");
    }
  },

  toggleInstituteStatus: async (id) => {
    try {
      await patchJson(`/admin/institutes/${id}/toggle`, {});
      showToast("Institute status updated.", "info", 1500);
      await loadInstitutesList();
    } catch (err) {
      showToast(err.message, "warning");
    }
  },

  deleteInstitutePrompt: async (id, name) => {
    if (!confirm(`Are you sure you want to delete coaching account "${name}"? This action cannot be undone.`)) return;
    try {
      await apiFetch(`/admin/institutes/${id}`, { method: "DELETE", headers: authHeaders() });
      showToast(`🗑️ Coaching "${name}" deleted.`, "info");
      await loadInstitutesList();
    } catch (err) {
      showToast(err.message, "warning");
    }
  },
};

async function generatePins() {
  try {
    const data = await postJson("/admin/generate-pins", {});
    const header = "roll_no,name,email,pin";
    const rows = data.pins.map((item) =>
      [item.roll_no, item.name, item.email, item.pin]
        .map((value) => `"${String(value).replaceAll('"', '""')}"`)
        .join(",")
    );
    downloadBlob(
      new Blob([[header, ...rows].join("\n")], { type: "text/csv" }),
      "ExamGuard_PINs.csv"
    );
    setStatus(`Generated ${data.total_students} student PINs.`, "success");
    showToast(`Generated & downloaded ${data.total_students} student PINs.`, "success");
  } catch (error) {
    setStatus(error.message, "warning");
    showToast(error.message, "error");
  }
}

async function sendInvites() {
  const btn = qs("[data-send-invites]");
  const strictFlag = Boolean(qs("#sendInvitesStrictMode")?.checked);
  const query = strictFlag ? "?strict_mode=true" : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Sending invites...";
  }
  try {
    const data = await postJson(`/admin/send-invites${query}`, {});
    if (data.status === "warning") {
      setStatus(data.message, "warning");
      showToast(data.message, "warning");
      return;
    }
    renderImportResult(
      {
        total_students: data.sent + data.failed,
        inserted: 0,
        updated: 0,
        invites_sent: data.sent,
        invites_failed: data.failed,
        failed_invites: data.failed_invites || [],
      },
      "[data-invite-result]"
    );
    const msg = `Invites sent: ${data.sent}, Failed: ${data.failed}.`;
    setStatus(msg, data.failed ? "warning" : "success");
    showToast(msg, data.failed ? "warning" : "success");
    await loadStudentsList();
  } catch (error) {
    setStatus(error.message, "warning");
    showToast(error.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "✉️ Send Invites to Pending Students";
    }
  }
}


async function downloadReport(contestId = null, fallbackFilename = "Exam_Report.xlsx") {
  showToast("📥 Preparing Excel report...", "info", 2000);
  try {
    const query = contestId ? `?contest_id=${encodeURIComponent(contestId)}` : "";
    const response = await apiFetch(`/admin/export${query}`, {
      headers: authHeaders(),
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ detail: "Export failed" }));
      throw new Error(errorMessageFromPayload(error, "Export failed"));
    }
    const blob = await response.blob();
    const filename = filenameFromDisposition(
      response.headers.get("content-disposition"),
      fallbackFilename
    );
    downloadBlob(blob, filename);
    showToast("✅ Comprehensive Excel report downloaded successfully!", "success", 4000);
    setStatus("Report downloaded.", "success");
  } catch (error) {
    showToast(`❌ Download failed: ${error.message}`, "error", 5000);
    setStatus(error.message, "warning");
  }
}

async function downloadCandidateResults() {
  showToast("📥 Generating candidate results Excel...", "info", 2000);
  try {
    const filterQ = getCoachingExamFilterQuery();
    const response = await apiFetch(`/exam/admin/export-coaching-results${filterQ}`, {
      headers: authHeaders(),
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ detail: "Export failed" }));
      throw new Error(errorMessageFromPayload(error, "Export failed"));
    }
    const blob = await response.blob();
    const filename = filenameFromDisposition(
      response.headers.get("content-disposition"),
      "ExamGuard_Candidate_Results.xlsx"
    );
    downloadBlob(blob, filename);
    showToast("✅ Candidate results downloaded successfully!", "success", 4000);
  } catch (error) {
    showToast(`❌ Download failed: ${error.message}`, "error", 5000);
  }
}

function toDatetimeLocal(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
  return date.toISOString().slice(0, 16);
}

function defaultContestSchedule() {
  const start = new Date();
  start.setMinutes(start.getMinutes() + 60);
  start.setSeconds(0, 0);
  const end = new Date(start);
  end.setHours(end.getHours() + 1);

  return {
    title: "ExamGuard Pro Coding Contest",
    start_time: start.toISOString(),
    end_time: end.toISOString(),
    is_published: false,
    server_time: "",
    status: "Not saved",
    remaining_seconds: null,
  };
}

function renderSchedule(data, options = {}) {
  const titleInput = qs("#contestTitle");
  const startInput = qs("#contestStartTime");
  const endInput = qs("#contestEndTime");
  const publishedInput = qs("#contestPublished");
  const summary = qs("[data-schedule-summary]");
  if (!data || !titleInput || !startInput || !endInput || !publishedInput) return;

  titleInput.value = data.title || "";
  startInput.value = toDatetimeLocal(data.start_time);
  endInput.value = toDatetimeLocal(data.end_time);
  publishedInput.checked = Boolean(data.is_published);

  if (summary) {
    const serverTime = data.server_time ? new Date(data.server_time) : null;
    const serverTimeText = serverTime && !Number.isNaN(serverTime.getTime())
      ? serverTime.toLocaleString()
      : "";
    const remainingSeconds = Number(data.remaining_seconds);
    summary.innerHTML = `
      <p><strong>Status:</strong> ${escapeHtml(options.statusLabel || data.status || "Not saved")}</p>
      ${options.message ? `<p>${escapeHtml(options.message)}</p>` : ""}
      ${serverTimeText ? `<p><strong>Server time:</strong> ${escapeHtml(serverTimeText)}</p>` : ""}
      ${Number.isFinite(remainingSeconds) ? `<p><strong>Remaining seconds:</strong> ${remainingSeconds}</p>` : ""}
    `;
  }
}

async function loadContestSchedule() {
  if (!qs("#contestScheduleForm")) return null;
  if (!getToken()) {
    renderSchedule(defaultContestSchedule(), {
      statusLabel: "Draft",
      message: "Login as admin before saving this schedule.",
    });
    return null;
  }

  try {
    const data = await getJson("/contest/schedule");
    renderSchedule(data);
    return data;
  } catch (error) {
    renderSchedule(defaultContestSchedule(), {
      statusLabel: "Not saved",
      message: "No schedule is saved yet. Review this draft and save it to create the contest.",
    });
    return null;
  }
}

async function saveContestSchedule(event) {
  event.preventDefault();
  const title = qs("#contestTitle")?.value.trim();
  const startTime = qs("#contestStartTime")?.value;
  const endTime = qs("#contestEndTime")?.value;
  const isPublished = Boolean(qs("#contestPublished")?.checked);

  if (!title || !startTime || !endTime) {
    setStatus("Please fill the contest schedule.", "warning");
    return;
  }

  const startDate = new Date(startTime);
  const endDate = new Date(endTime);
  if (Number.isNaN(startDate.getTime()) || Number.isNaN(endDate.getTime())) {
    setStatus("Please enter a valid contest time window.", "warning");
    return;
  }
  if (endDate <= startDate) {
    setStatus("End time must be after start time.", "warning");
    return;
  }

  const data = await putJson("/contest/schedule", {
    title,
    start_time: startDate.toISOString(),
    end_time: endDate.toISOString(),
    is_published: isPublished,
  });
  renderSchedule(data);
  setStatus("Contest schedule saved.", "success");
  await loadExamHistory();
}

function defaultProblemData() {
  return {
    enabled_languages: ["python", "cpp", "java", "c", "javascript"],
    title: "Sum of Two Numbers",
    statement: "Given two integers A and B, read them from standard input and print their sum.",
    input_format: "The input contains two integers A and B separated by whitespace.",
    output_format: "Print a single integer: A + B.",
    constraints: "-1000000 <= A, B <= 1000000",
    starter_code_python:
      "import sys\n\n" +
      "def solve():\n" +
      "    data = sys.stdin.read().strip().split()\n" +
      "    a, b = map(int, data[:2])\n" +
      "    print(a + b)\n\n" +
      "if __name__ == \"__main__\":\n" +
      "    solve()\n",
    starter_code_cpp:
      "#include <bits/stdc++.h>\n" +
      "using namespace std;\n\n" +
      "int main() {\n" +
      "    long long a, b;\n" +
      "    cin >> a >> b;\n" +
      "    cout << a + b << '\\n';\n" +
      "    return 0;\n" +
      "}\n",
    starter_code_java:
      "import java.util.*;\n\n" +
      "public class Main {\n" +
      "    public static void main(String[] args) {\n" +
      "        Scanner sc = new Scanner(System.in);\n" +
      "        long a = sc.nextLong();\n" +
      "        long b = sc.nextLong();\n" +
      "        System.out.println(a + b);\n" +
      "    }\n" +
      "}\n",
    starter_code_c:
      "#include <stdio.h>\n\n" +
      "int main(void) {\n" +
      "    long long a, b;\n" +
      "    if (scanf(\"%lld %lld\", &a, &b) == 2) {\n" +
      "        printf(\"%lld\\n\", a + b);\n" +
      "    }\n" +
      "    return 0;\n" +
      "}\n",
    starter_code_javascript:
      "const fs = require('fs');\n" +
      "const tokens = fs.readFileSync(0, 'utf8').trim().split(/\\s+/);\n" +
      "if (tokens.length >= 2) {\n" +
      "    console.log(Number(tokens[0]) + Number(tokens[1]));\n" +
      "}\n",
    test_cases: [
      ["2 3", "5", true],
      ["100 250", "350", true],
      ["0 0", "0", false],
      ["-5 12", "7", false],
      ["999999 1", "1000000", false],
      ["-1000000 -1", "-1000001", false],
      ["42 -42", "0", false],
      ["123456 654321", "777777", false],
      ["-700000 300000", "-400000", false],
      ["1000000 1000000", "2000000", false],
    ].map(([input_data, expected_output, is_visible], index) => ({
      sort_order: index + 1,
      input_data,
      expected_output,
      is_visible,
    })),
  };
}

function genericStarterCode() {
  return {
    starter_code_python:
      "import sys\n\n" +
      "def solve():\n" +
      "    data = sys.stdin.read()\n" +
      "    # Write your solution here.\n" +
      "    pass\n\n" +
      "if __name__ == \"__main__\":\n" +
      "    solve()\n",
    starter_code_cpp:
      "#include <bits/stdc++.h>\n" +
      "using namespace std;\n\n" +
      "int main() {\n" +
      "    ios::sync_with_stdio(false);\n" +
      "    cin.tie(nullptr);\n" +
      "    // Write your solution here.\n" +
      "    return 0;\n" +
      "}\n",
    starter_code_java:
      "import java.io.*;\n" +
      "import java.util.*;\n\n" +
      "public class Main {\n" +
      "    public static void main(String[] args) throws Exception {\n" +
      "        // Write your solution here.\n" +
      "    }\n" +
      "}\n",
    starter_code_c:
      "#include <stdio.h>\n\n" +
      "int main(void) {\n" +
      "    // Write your solution here.\n" +
      "    return 0;\n" +
      "}\n",
    starter_code_javascript:
      "const fs = require('fs');\n" +
      "const input = fs.readFileSync(0, 'utf8').trim();\n" +
      "// Write your solution here.\n",
  };
}

function normalizeTestCases(testCases = []) {
  const defaults = defaultProblemData().test_cases;
  return Array.from({ length: 10 }, (_item, index) => {
    const existing = testCases[index] || defaults[index];
    return {
      sort_order: index + 1,
      input_data: existing?.input_data || "",
      expected_output: existing?.expected_output || "",
      is_visible: Boolean(existing?.is_visible),
    };
  });
}

function normalizeProblemDraft(problem = null, index = 0) {
  const base = defaultProblemData();
  const data = problem || base;
  return {
    ...base,
    ...data,
    id: data.id || null,
    order_index: Number(data.order_index || index + 1),
    enabled_languages: Array.isArray(data.enabled_languages) && data.enabled_languages.length
      ? data.enabled_languages
      : ["python", "cpp", "java", "c", "javascript"],
    test_cases: normalizeTestCases(data.test_cases || []),
  };
}

function readProblemFormDraft() {
  const testCases = Array.from({ length: 10 }, (_item, index) => ({
    sort_order: index + 1,
    input_data: qs(`[data-case-input="${index}"]`)?.value || "",
    expected_output: qs(`[data-case-output="${index}"]`)?.value || "",
    is_visible: Boolean(qs(`[data-case-visible="${index}"]`)?.checked),
  }));
  const enabledLanguages = [];
  if (qs("#enablePython")?.checked) enabledLanguages.push("python");
  if (qs("#enableCpp")?.checked) enabledLanguages.push("cpp");
  if (qs("#enableJava")?.checked) enabledLanguages.push("java");
  if (qs("#enableC")?.checked) enabledLanguages.push("c");
  if (qs("#enableJavascript")?.checked) enabledLanguages.push("javascript");

  return {
    id: adminProblemDrafts[activeProblemIndex]?.id || null,
    order_index: activeProblemIndex + 1,
    title: qs("#problemTitle")?.value || "",
    statement: qs("#problemStatement")?.value || "",
    input_format: qs("#problemInputFormat")?.value || "",
    output_format: qs("#problemOutputFormat")?.value || "",
    constraints: qs("#problemConstraints")?.value || "",
    starter_code_python: qs("#starterPython")?.value || "",
    starter_code_cpp: qs("#starterCpp")?.value || "",
    starter_code_java: qs("#starterJava")?.value || "",
    starter_code_c: qs("#starterC")?.value || "",
    starter_code_javascript: qs("#starterJavascript")?.value || "",
    enabled_languages: enabledLanguages,
    test_cases: testCases,
  };
}

function syncActiveProblemDraft() {
  if (!qs("#codingProblemForm") || !adminProblemDrafts.length) return;
  adminProblemDrafts[activeProblemIndex] = normalizeProblemDraft(
    readProblemFormDraft(),
    activeProblemIndex
  );
}

function renderProblemBank() {
  const holder = qs("[data-problem-bank]");
  if (!holder) return;

  holder.innerHTML = adminProblemDrafts
    .map((problem, index) => {
      const visibleCount = (problem.test_cases || []).filter((item) => item.is_visible).length;
      const title = problem.title?.trim() || `Question ${index + 1}`;
      const activeClass = index === activeProblemIndex ? " active" : "";
      return `
        <button type="button" class="problem-bank-item${activeClass}" data-select-problem="${index}">
          <span>Q${index + 1}</span>
          <strong>${escapeHtml(title)}</strong>
          <small>${(problem.test_cases || []).length} cases / ${visibleCount} visible</small>
        </button>
      `;
    })
    .join("");

  const removeButton = qs("[data-remove-problem]");
  if (removeButton) removeButton.disabled = adminProblemDrafts.length <= 1;
}

function setActiveProblemDraft(index) {
  if (index < 0 || index >= adminProblemDrafts.length) return;
  syncActiveProblemDraft();
  activeProblemIndex = index;
  setProblemForm(adminProblemDrafts[activeProblemIndex]);
  renderProblemBank();
}

function setProblemDrafts(problems = []) {
  adminProblemDrafts = (Array.isArray(problems) && problems.length ? problems : [defaultProblemData()])
    .map((problem, index) => normalizeProblemDraft(problem, index));
  activeProblemIndex = Math.min(activeProblemIndex, adminProblemDrafts.length - 1);
  setProblemForm(adminProblemDrafts[activeProblemIndex]);
  renderProblemBank();
}

function addProblemDraft(problem = null) {
  syncActiveProblemDraft();
  const draft = normalizeProblemDraft(problem || {
    ...defaultProblemData(),
    title: `Question ${adminProblemDrafts.length + 1}`,
  }, adminProblemDrafts.length);
  adminProblemDrafts.push(draft);
  activeProblemIndex = adminProblemDrafts.length - 1;
  setProblemForm(draft);
  renderProblemBank();
  qs("#problemTitle")?.focus();
}

function removeActiveProblemDraft() {
  if (adminProblemDrafts.length <= 1) {
    setStatus("At least one coding question is required.", "warning");
    return;
  }

  adminProblemDrafts.splice(activeProblemIndex, 1);
  activeProblemIndex = Math.min(activeProblemIndex, adminProblemDrafts.length - 1);
  setProblemForm(adminProblemDrafts[activeProblemIndex]);
  renderProblemBank();
  setStatus("Question removed. Save to update the contest.", "success");
}

function renderTestCaseInputs(testCases = []) {
  const holder = qs("[data-test-cases]");
  if (!holder) return;

  const defaults = defaultProblemData().test_cases;
  const cases = Array.from({ length: 10 }, (_item, index) => {
    const existing = testCases[index] || defaults[index];
    return {
      input_data: existing?.input_data || "",
      expected_output: existing?.expected_output || "",
      is_visible: Boolean(existing?.is_visible),
    };
  });

  holder.innerHTML = cases
    .map(
      (testCase, index) => `
        <section class="test-case">
          <strong>Case ${index + 1}</strong>
          <label>
            Input
            <textarea data-case-input="${index}" rows="3" required>${escapeHtml(testCase.input_data)}</textarea>
          </label>
          <label>
            Expected
            <textarea data-case-output="${index}" rows="3" required>${escapeHtml(testCase.expected_output)}</textarea>
          </label>
          <label class="check-row">
            <input data-case-visible="${index}" type="checkbox" ${testCase.is_visible ? "checked" : ""} />
            Visible sample
          </label>
        </section>
      `
    )
    .join("");
}

function setProblemForm(data) {
  const problem = data || defaultProblemData();
  if (!qs("#codingProblemForm")) return;

  const enabled = Array.isArray(problem.enabled_languages)
    ? problem.enabled_languages
    : ["python", "cpp", "java", "c", "javascript"];
  const selected = new Set(enabled);

  qs("#problemTitle").value = problem.title || "";
  qs("#problemStatement").value = problem.statement || "";
  qs("#problemInputFormat").value = problem.input_format || "";
  qs("#problemOutputFormat").value = problem.output_format || "";
  qs("#problemConstraints").value = problem.constraints || "";
  qs("#enablePython").checked = selected.has("python");
  qs("#enableCpp").checked = selected.has("cpp");
  qs("#enableJava").checked = selected.has("java");
  if (qs("#enableC")) qs("#enableC").checked = selected.has("c");
  if (qs("#enableJavascript")) qs("#enableJavascript").checked = selected.has("javascript");
  qs("#starterPython").value = problem.starter_code_python || "";
  qs("#starterCpp").value = problem.starter_code_cpp || "";
  qs("#starterJava").value = problem.starter_code_java || "";
  if (qs("#starterC")) qs("#starterC").value = problem.starter_code_c || "";
  if (qs("#starterJavascript")) qs("#starterJavascript").value = problem.starter_code_javascript || "";
  syncStarterVisibility();
  renderTestCaseInputs(problem.test_cases || []);
}

function syncStarterVisibility() {
  const mapping = {
    python: qs("#enablePython")?.checked,
    cpp: qs("#enableCpp")?.checked,
    java: qs("#enableJava")?.checked,
    c: qs("#enableC")?.checked,
    javascript: qs("#enableJavascript")?.checked,
  };
  const textareaIds = {
    python: "#starterPython",
    cpp: "#starterCpp",
    java: "#starterJava",
    c: "#starterC",
    javascript: "#starterJavascript",
  };

  Object.keys(textareaIds).forEach((language) => {
    const field = qs(`[data-language-field="${language}"]`);
    const textarea = qs(textareaIds[language]);
    if (!field || !textarea) return;

    const enabled = Boolean(mapping[language]);
    field.hidden = !enabled;
    textarea.disabled = !enabled;
    textarea.required = enabled;
    textarea.placeholder = enabled ? "Starter code" : "Language disabled";
  });
}

function renderProblemSummary(data) {
  const holder = qs("[data-problem-summary]");
  if (!holder || !data) return;

  const problems = Array.isArray(data) ? data : [data];
  const active = problems[activeProblemIndex] || problems[0] || {};
  const totalCases = problems.reduce(
    (total, problem) => total + (problem.test_cases || []).length,
    0
  );
  const visibleCount = problems.reduce(
    (total, problem) => total + (problem.test_cases || []).filter((item) => item.is_visible).length,
    0
  );
  const enabled = Array.isArray(active.enabled_languages)
    ? active.enabled_languages
    : ["python", "cpp", "java"];
  holder.innerHTML = `
    <p><strong>Questions:</strong> ${problems.length}</p>
    <p><strong>Selected:</strong> ${escapeHtml(active.title || "Question")}</p>
    <p><strong>Enabled languages:</strong> ${escapeHtml(enabled.join(", "))}</p>
    <p><strong>Test cases:</strong> ${totalCases} total / ${visibleCount} visible</p>
  `;
}

function normalizeGeneratedTestCases(question) {
  const rawCases = Array.isArray(question.test_cases) ? question.test_cases : [];
  const sampleInput = question.sample_input || "1";
  const sampleOutput = question.sample_output || "1";
  const cases = rawCases
    .filter((item) => item?.input_data && item?.expected_output)
    .slice(0, 10)
    .map((item, index) => ({
      sort_order: index + 1,
      input_data: String(item.input_data),
      expected_output: String(item.expected_output),
      is_visible: Boolean(item.is_visible),
    }));

  while (cases.length < 10) {
    cases.push({
      sort_order: cases.length + 1,
      input_data: sampleInput,
      expected_output: sampleOutput,
      is_visible: cases.length < 2,
    });
  }

  const visibleCount = cases.filter((item) => item.is_visible).length;
  if (visibleCount !== 2) {
    cases.forEach((item, index) => {
      item.is_visible = index < 2;
    });
  }
  return cases;
}

function generatedQuestionToProblem(question) {
  const base = defaultProblemData();
  const starters = genericStarterCode();
  return {
    ...base,
    title: question.title || "",
    statement: question.statement || "",
    input_format: question.input_format || "Read input from standard input as described in the problem statement.",
    output_format: question.output_format || "Print the required result to standard output.",
    constraints: question.constraints || "Use efficient logic suitable for the selected difficulty.",
    starter_code_python: question.starter_code_python || starters.starter_code_python,
    starter_code_cpp: question.starter_code_cpp || starters.starter_code_cpp,
    starter_code_java: question.starter_code_java || starters.starter_code_java,
    starter_code_c: question.starter_code_c || starters.starter_code_c,
    starter_code_javascript: question.starter_code_javascript || starters.starter_code_javascript,
    test_cases: normalizeGeneratedTestCases(question),
  };
}

function renderAiQuestionResults(questions = []) {
  const holder = qs("[data-ai-question-results]");
  const addAllButton = qs("[data-add-all-ai-questions]");
  if (addAllButton) addAllButton.hidden = !questions.length;
  if (!holder) return;

  if (!questions.length) {
    holder.innerHTML = "";
    return;
  }

  holder.innerHTML = questions
    .map(
      (question, index) => `
        <article class="ai-question-card">
          <div>
            <h4>${escapeHtml(question.title)}</h4>
            <p>${escapeHtml(question.statement)}</p>
            <div class="sample-grid">
              <label>Sample Input<pre>${escapeHtml(question.sample_input)}</pre></label>
              <label>Sample Output<pre>${escapeHtml(question.sample_output)}</pre></label>
            </div>
          </div>
          <div class="ai-question-actions">
            <button type="button" class="button-secondary" data-use-ai-question="${index}">Use</button>
            <button type="button" data-add-ai-question="${index}">Add</button>
          </div>
        </article>
      `
    )
    .join("");
}

async function generateAiQuestions(event) {
  event.preventDefault();
  const topic = qs("#aiTopic")?.value.trim();
  const difficulty = qs("#aiDifficulty")?.value;
  const count = Number(qs("#aiQuestionCount")?.value || 3);

  if (!topic) {
    setStatus("Please enter a topic for AI generation.", "warning");
    return;
  }

  const submitButton = event.currentTarget.querySelector("button[type='submit']");
  if (submitButton) {
    submitButton.disabled = true;
    submitButton.textContent = "Generating...";
  }

  try {
    const data = await postJson("/questions/generate", {
      topic,
      difficulty,
      count,
    });
    generatedAiQuestions = data.questions || [];
    renderAiQuestionResults(generatedAiQuestions);
    setStatus(`Generated ${generatedAiQuestions.length} question(s).`, "success");
  } catch (error) {
    setStatus(error.message, "warning");
  } finally {
    if (submitButton) {
      submitButton.disabled = false;
      submitButton.textContent = "Generate with AI";
    }
  }
}

function useAiQuestion(index) {
  const question = generatedAiQuestions[index];
  if (!question) return;

  const problem = normalizeProblemDraft(generatedQuestionToProblem(question), activeProblemIndex);
  adminProblemDrafts[activeProblemIndex] = problem;
  setProblemForm(problem);
  renderProblemBank();
  renderProblemSummary(adminProblemDrafts);
  setStatus("AI question loaded in the selected question slot.", "success");
  qs("#problemTitle")?.focus();
}

function addAiQuestion(index) {
  const question = generatedAiQuestions[index];
  if (!question) return;

  addProblemDraft(generatedQuestionToProblem(question));
  renderProblemSummary(adminProblemDrafts);
  setStatus("AI question added to the contest list.", "success");
}

function addAllAiQuestions() {
  if (!generatedAiQuestions.length) return;
  syncActiveProblemDraft();
  generatedAiQuestions.forEach((question) => {
    adminProblemDrafts.push(
      normalizeProblemDraft(generatedQuestionToProblem(question), adminProblemDrafts.length)
    );
  });
  activeProblemIndex = adminProblemDrafts.length - generatedAiQuestions.length;
  setProblemForm(adminProblemDrafts[activeProblemIndex]);
  renderProblemBank();
  renderProblemSummary(adminProblemDrafts);
  setStatus(`${generatedAiQuestions.length} AI question(s) added to the contest list.`, "success");
}

async function loadCodingProblem() {
  if (!qs("#codingProblemForm")) return null;
  if (!getToken()) {
    const fallback = normalizeProblemDraft(defaultProblemData(), 0);
    setProblemDrafts([fallback]);
    renderProblemSummary(adminProblemDrafts);
    return null;
  }

  try {
    const data = await getJson("/contest/problems-admin");
    setProblemDrafts(data);
    renderProblemSummary(adminProblemDrafts);
    return data;
  } catch (error) {
    const fallback = normalizeProblemDraft(defaultProblemData(), 0);
    setProblemDrafts([fallback]);
    renderProblemSummary(adminProblemDrafts);
    return null;
  }
}

function validateProblemDraft(problem, index = 0) {
  const label = `Question ${index + 1}`;
  const testCases = normalizeTestCases(problem.test_cases || []).map((item) => ({
    input_data: item.input_data.trim(),
    expected_output: item.expected_output.trim(),
    is_visible: Boolean(item.is_visible),
  }));
  const emptyCaseIndex = testCases.findIndex(
    (item) => !item.input_data || !item.expected_output
  );
  if (emptyCaseIndex !== -1) {
    throw new Error(`${label}, test case ${emptyCaseIndex + 1} needs input and expected output.`);
  }

  const visibleCount = testCases.filter((item) => item.is_visible).length;
  if (visibleCount !== 2) {
    throw new Error(`${label}: Exactly 2 test cases must be marked visible.`);
  }

  const enabledLanguages = Array.isArray(problem.enabled_languages)
    ? problem.enabled_languages
    : [];
  if (!enabledLanguages.length) {
    throw new Error(`${label}: Enable at least one language for the coding contest.`);
  }

  const payload = {
    id: problem.id || null,
    title: (problem.title || "").trim(),
    statement: (problem.statement || "").trim(),
    input_format: (problem.input_format || "").trim(),
    output_format: (problem.output_format || "").trim(),
    constraints: (problem.constraints || "").trim(),
    starter_code_python: enabledLanguages.includes("python") ? (problem.starter_code_python || "").trim() : "",
    starter_code_cpp: enabledLanguages.includes("cpp") ? (problem.starter_code_cpp || "").trim() : "",
    starter_code_java: enabledLanguages.includes("java") ? (problem.starter_code_java || "").trim() : "",
    starter_code_c: enabledLanguages.includes("c") ? (problem.starter_code_c || "").trim() : "",
    starter_code_javascript: enabledLanguages.includes("javascript") ? (problem.starter_code_javascript || "").trim() : "",
    enabled_languages: enabledLanguages,
    test_cases: testCases,
  };

  ["title", "statement", "input_format", "output_format", "constraints"].forEach((field) => {
    if (!payload[field]) {
      throw new Error(`${label}: ${field.replaceAll("_", " ")} is required.`);
    }
  });
  enabledLanguages.forEach((language) => {
    const key = `starter_code_${language}`;
    if (!payload[key]) {
      throw new Error(`${label}: Starter code is required for ${language}.`);
    }
  });

  return payload;
}

function collectCodingProblemPayload() {
  syncActiveProblemDraft();
  return validateProblemDraft(adminProblemDrafts[activeProblemIndex], activeProblemIndex);
}

function collectCodingProblemsPayload() {
  syncActiveProblemDraft();
  return adminProblemDrafts.map((problem, index) => validateProblemDraft(problem, index));
}

async function saveCodingProblem(event) {
  event.preventDefault();
  const data = await putJson("/contest/problems-admin", {
    problems: collectCodingProblemsPayload(),
  });
  setProblemDrafts(data);
  renderProblemSummary(adminProblemDrafts);
  setStatus(`${adminProblemDrafts.length} coding question(s) saved.`, "success");
}

async function loadAdminMcqs() {
  const holder = qs("#adminMcqList");
  if (!holder) return;

  try {
    const response = await apiFetch("/exam/admin/questions", {
      headers: authHeaders(),
    });
    if (!response.ok) return;
    const questions = await response.json();
    const countEl = qs("#adminMcqCount");
    if (countEl) countEl.textContent = questions.length;

    if (!questions.length) {
      holder.innerHTML = `<p class="muted" style="padding:16px;">No objective questions added yet. Use the upload or generator tabs above to add your questions.</p>`;
      return;
    }
    holder.innerHTML = questions
      .map((q, idx) => `
        <article class="card" style="padding:16px;border-radius:10px;background:rgba(15,23,42,0.6);border:1px solid var(--line);">
          <div style="display:flex;align-items:start;justify-content:space-between;gap:12px;">
            <div style="flex:1;">
              <strong style="color:#00f2fe;">Q${idx + 1}.</strong> <span style="font-weight:600;color:#f8fafc;">${escapeHtml(q.question)}</span>
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px;font-size:0.85rem;color:#cbd5e1;">
                <div style="${q.correct_option === 'A' ? 'color:#00e676;font-weight:700;' : ''}"><strong>A:</strong> ${escapeHtml(q.option_a)} ${q.correct_option === 'A' ? '✅' : ''}</div>
                <div style="${q.correct_option === 'B' ? 'color:#00e676;font-weight:700;' : ''}"><strong>B:</strong> ${escapeHtml(q.option_b)} ${q.correct_option === 'B' ? '✅' : ''}</div>
                <div style="${q.correct_option === 'C' ? 'color:#00e676;font-weight:700;' : ''}"><strong>C:</strong> ${escapeHtml(q.option_c)} ${q.correct_option === 'C' ? '✅' : ''}</div>
                <div style="${q.correct_option === 'D' ? 'color:#00e676;font-weight:700;' : ''}"><strong>D:</strong> ${escapeHtml(q.option_d)} ${q.correct_option === 'D' ? '✅' : ''}</div>
              </div>
            </div>
            <button type="button" class="button-danger btn-sm" data-delete-mcq="${q.id}" style="padding:6px 12px;font-size:0.75rem;">Delete</button>
          </div>
        </article>
      `)
      .join("");

    holder.querySelectorAll("[data-delete-mcq]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.dataset.deleteMcq;
        if (confirm(`Delete MCQ Question ${id}?`)) {
          await apiFetch(`/exam/admin/questions/${id}`, {
            method: "DELETE",
            headers: authHeaders(),
          });
          setStatus(`Question ${id} deleted.`, "success");
          loadAdminMcqs();
        }
      });
    });
  } catch (err) {
    console.warn("Failed to load admin MCQs", err);
  }
}

async function handleCreateMcq(e) {
  e.preventDefault();
  const form = e.currentTarget;
  const payload = {
    question_text: form.question_text.value.trim(),
    option_a: form.option_a.value.trim(),
    option_b: form.option_b.value.trim(),
    option_c: form.option_c.value.trim(),
    option_d: form.option_d.value.trim(),
    correct_option: form.correct_option.value.trim().toUpperCase(),
  };

  try {
    await postJson("/exam/admin/questions", payload);
    setStatus("MCQ Question added successfully!", "success");
    form.reset();
    loadAdminMcqs();
  } catch (err) {
    setStatus(err.message, "warning");
  }
}

// ---------------------------------------------------------------------------
// BULK MCQ STUDIO & COACHING PUBLISHING ENGINE
// ---------------------------------------------------------------------------

function parseMcqPasteText(rawText) {
  if (!rawText || !rawText.trim()) return [];
  const blocks = rawText.split(/(?=(?:^|\n)\s*(?:Q\s*\d+[\.\:\)]|\d+[\.\:\)]|Question\s*\d+[\.\:\)]))\s*/i).filter((b) => b.trim().length > 10);
  const questions = [];

  for (const block of blocks) {
    const lines = block.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    if (lines.length < 3) continue;

    let qText = "";
    let optA = "", optB = "", optC = "", optD = "";
    let ans = "";

    for (const line of lines) {
      const matchQ = line.match(/^(?:Q\s*\d+[\.\:\)]|\d+[\.\:\)]|Question\s*\d+[\.\:\)])\s*(.*)/i);
      const matchOptA = line.match(/^[(\[]?A[)\]\.\:]\s*(.*)/i);
      const matchOptB = line.match(/^[(\[]?B[)\]\.\:]\s*(.*)/i);
      const matchOptC = line.match(/^[(\[]?C[)\]\.\:]\s*(.*)/i);
      const matchOptD = line.match(/^[(\[]?D[)\]\.\:]\s*(.*)/i);
      const matchAns = line.match(/^(?:Answer|Ans|Correct|Key)[\:\s\-]+([A-D])/i);

      if (matchAns) {
        ans = matchAns[1].toUpperCase();
      } else if (matchOptA) {
        optA = matchOptA[1].trim();
      } else if (matchOptB) {
        optB = matchOptB[1].trim();
      } else if (matchOptC) {
        optC = matchOptC[1].trim();
      } else if (matchOptD) {
        optD = matchOptD[1].trim();
      } else if (matchQ) {
        qText = matchQ[1].trim();
      } else if (!optA && !qText) {
        qText = line;
      } else if (!optA) {
        qText += " " + line;
      }
    }

    if (qText && optA && optB && optC && optD && ans) {
      questions.push({
        question_text: qText,
        option_a: optA,
        option_b: optB,
        option_c: optC,
        option_d: optD,
        correct_option: ans,
      });
    }
  }

  return questions;
}

function wireMcqStudio() {
  // Sub-Tab Switcher
  const subtabBtns = document.querySelectorAll("[data-mcq-tab]");
  subtabBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      subtabBtns.forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const target = btn.dataset.mcqTab;

      const views = {
        upload: qs("#mcqViewUpload"),
        paste: qs("#mcqViewPaste"),
        ai: qs("#mcqViewAi"),
        single: qs("#mcqViewSingle"),
      };

      Object.keys(views).forEach((k) => {
        if (views[k]) views[k].style.display = k === target ? "block" : "none";
      });
    });
  });

  // Template Download Buttons (.xlsx / .csv) using Render API + Admin Auth
  document.querySelectorAll("[data-download-mcq-template]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const fmt = btn.dataset.downloadMcqTemplate || "xlsx";
      try {
        showToast(`📥 Downloading .${fmt} template...`, "info", 1500);
        const response = await apiFetch(`/exam/admin/questions/sample-template?format=${encodeURIComponent(fmt)}`, {
          headers: authHeaders(),
        });
        if (!response.ok) {
          throw new Error("Template download failed");
        }
        const blob = await response.blob();
        const filename = filenameFromDisposition(
          response.headers.get("content-disposition"),
          `mcq_questions_template.${fmt}`
        );
        downloadBlob(blob, filename);
        showToast(`✅ Template (.${fmt}) downloaded!`, "success");
      } catch (err) {
        showToast(`❌ ${err.message}`, "warning");
      }
    });
  });

  // Excel / CSV File Dropzone
  const dropzone = qs("#mcqDropzoneBox");
  const fileInput = qs("#mcqSheetInput");
  const fileBox = qs("#mcqFileSelectedBox");
  const fileNameEl = qs("#mcqFileSelectedName");
  const fileSizeEl = qs("#mcqFileSelectedSize");
  const removeFileBtn = qs("#removeMcqFileBtn");
  let selectedSheetFile = null;

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.style.borderColor = "var(--accent)";
    });
    dropzone.addEventListener("dragleave", () => {
      dropzone.style.borderColor = "";
    });
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.style.borderColor = "";
      if (e.dataTransfer.files.length) {
        handleFileSelect(e.dataTransfer.files[0]);
      }
    });

    fileInput.addEventListener("change", () => {
      if (fileInput.files.length) {
        handleFileSelect(fileInput.files[0]);
      }
    });

    function handleFileSelect(file) {
      selectedSheetFile = file;
      if (fileNameEl) fileNameEl.textContent = file.name;
      if (fileSizeEl) fileSizeEl.textContent = `${(file.size / 1024).toFixed(1)} KB`;
      if (fileBox) fileBox.style.display = "flex";
    }

    removeFileBtn?.addEventListener("click", (e) => {
      e.stopPropagation();
      selectedSheetFile = null;
      fileInput.value = "";
      if (fileBox) fileBox.style.display = "none";
    });

    // Upload & Import Button
    const uploadBtn = qs("#btnUploadMcqSheet");
    uploadBtn?.addEventListener("click", async () => {
      if (uploadBtn.disabled) return;
      if (!selectedSheetFile) {
        showToast("Please choose or drag an Excel (.xlsx) or CSV file first.", "warning");
        return;
      }
      const statusEl = qs("#mcqUploadStatus");
      if (statusEl) {
        statusEl.innerHTML = `<span style="color:var(--accent);">⏳ Uploading and importing questions...</span>`;
      }

      const origUploadText = uploadBtn.textContent;
      uploadBtn.disabled = true;
      uploadBtn.textContent = "⏳ Importing...";
      const formData = new FormData();
      formData.append("file", selectedSheetFile);

      try {
        const res = await fetch(`${API_BASE}/exam/admin/questions/upload-sheet`, {
          method: "POST",
          headers: authHeaders(),
          body: formData,
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.detail?.message || data.detail || "Upload failed");
        }
        const skipNote = data.skipped_count > 0 ? ` (${data.skipped_count} duplicate/invalid skipped)` : "";
        showToast(`✅ Imported ${data.imported_count} questions${skipNote}!`, "success", 4000);
        if (statusEl) {
          statusEl.innerHTML = `<span style="color:#00e676;">✅ Imported ${data.imported_count} questions${skipNote}!</span>`;
        }
        selectedSheetFile = null;
        fileInput.value = "";
        if (fileBox) fileBox.style.display = "none";
        loadAdminMcqs();
      } catch (err) {
        showToast(err.message, "warning", 5000);
        if (statusEl) {
          statusEl.innerHTML = `<span style="color:var(--warning);">❌ Error: ${err.message}</span>`;
        }
      } finally {
        uploadBtn.disabled = false;
        uploadBtn.textContent = origUploadText;
      }
    });
  }

  // Quick Paper Paste
  const pasteArea = qs("#mcqPasteText");
  const countBadge = qs("#mcqPasteDetectedCount");
  if (pasteArea) {
    pasteArea.addEventListener("input", () => {
      const parsed = parseMcqPasteText(pasteArea.value);
      if (countBadge) {
        countBadge.textContent = `${parsed.length} Questions Detected`;
      }
    });

    const pasteBtn = qs("#btnParsePasteMcq");
    pasteBtn?.addEventListener("click", async () => {
      if (pasteBtn.disabled) return;
      const parsed = parseMcqPasteText(pasteArea.value);
      if (!parsed.length) {
        showToast("No valid questions detected in pasted text. Check format: '1. Q? A) .. B) .. C) .. D) .. Answer: A'", "warning");
        return;
      }

      const origText = pasteBtn.textContent;
      pasteBtn.disabled = true;
      pasteBtn.textContent = "⏳ Importing...";
      try {
        showToast(`Importing ${parsed.length} questions...`, "info");
        const res = await postJson("/exam/admin/questions/bulk", parsed);
        const skipNote = res.skipped_count > 0 ? ` (${res.skipped_count} duplicates skipped)` : "";
        showToast(`✅ Successfully imported ${res.imported_count} questions${skipNote}!`, "success", 4000);
        pasteArea.value = "";
        if (countBadge) countBadge.textContent = "0 Questions Detected";
        loadAdminMcqs();
      } catch (err) {
        showToast(err.message, "warning");
      } finally {
        pasteBtn.disabled = false;
        pasteBtn.textContent = origText;
      }
    });
  }

  // AI Bulk Generator
  qs("#btnGenerateAiMcqs")?.addEventListener("click", async () => {
    const topicInput = qs("#aiMcqTopic");
    const countSelect = qs("#aiMcqCount");
    const diffSelect = qs("#aiMcqDifficulty");
    const statusEl = qs("#aiMcqStatus");

    const topic = topicInput?.value.trim();
    if (!topic) {
      showToast("Please enter a subject or topic for question generation.", "warning");
      topicInput?.focus();
      return;
    }

    const count = Number(countSelect?.value || 5);
    const difficulty = diffSelect?.value || "Medium";

    if (statusEl) statusEl.innerHTML = `<span style="color:var(--accent);">🤖 AI is generating ${count} ${difficulty} MCQs on '${topic}'...</span>`;

    try {
      const res = await postJson("/exam/admin/questions/generate-ai-mcqs", {
        topic,
        count,
        difficulty,
        save_immediately: true,
      });

      showToast(`✅ AI generated and saved ${res.count} questions!`, "success", 4000);
      if (statusEl) {
        statusEl.innerHTML = `<span style="color:#00e676;">✅ Generated and added ${res.count} questions to bank!</span>`;
      }
      loadAdminMcqs();
    } catch (err) {
      showToast(err.message, "warning");
      if (statusEl) statusEl.innerHTML = `<span style="color:var(--warning);">❌ Generation error: ${err.message}</span>`;
    }
  });

  // Clear All MCQs
  const clearBtn = qs("#btnClearAllMcqs");
  clearBtn?.addEventListener("click", async () => {
    if (clearBtn.disabled) return;
    if (confirm("Are you sure you want to DELETE ALL objective questions in the question bank? This action cannot be undone.")) {
      clearBtn.disabled = true;
      try {
        await apiFetch("/exam/admin/questions/all", {
          method: "DELETE",
          headers: authHeaders(),
        });
        showToast("All objective questions cleared.", "info");
        loadAdminMcqs();
      } catch (err) {
        showToast(err.message, "warning");
      } finally {
        clearBtn.disabled = false;
      }
    }
  });

  // Refresh MCQs
  qs("#btnRefreshMcqList")?.addEventListener("click", () => {
    loadAdminMcqs();
    showToast("Refreshed question bank.", "info", 1500);
  });

  // Publish Coaching Exam Modal Handlers
  const publishModal = qs("#publishExamModal");
  const openPubBtns = document.querySelectorAll("#btnOpenPublishModal, #btnQuickPublishExam, [data-open-publish-modal]");
  const closePubBtn = qs("#closePublishModal");
  const publishForm = qs("#publishExamForm");
  const successView = qs("#publishSuccessView");
  const shareableInput = qs("#pubShareableLink");
  const copyBtn = qs("#btnCopyPubLink");
  const whatsappBtn = qs("#pubWhatsappShareBtn");
  const previewBtn = qs("#pubOpenStudentPreview");
  const modeNormalBtn = qs("#pubModeNormalBtn");
  const modeStrictBtn = qs("#pubModeStrictBtn");
  const pubStrictChk = qs("#pubStrictSeb");
  const pubMobileChk = qs("#pubBlockMobile");
  const pubStartsAtInput = qs("#pubStartsAt");
  const pubEndsAtInput = qs("#pubEndsAt");
  const pubDurationInput = qs("#pubDuration");

  function syncPubWindowDuration() {
    if (!pubStartsAtInput?.value || !pubEndsAtInput?.value || !pubDurationInput) return;
    const s = new Date(pubStartsAtInput.value);
    const e = new Date(pubEndsAtInput.value);
    if (!Number.isNaN(s.getTime()) && !Number.isNaN(e.getTime()) && e > s) {
      const mins = Math.round((e.getTime() - s.getTime()) / 60000);
      if (mins >= 5 && mins <= 360) {
        pubDurationInput.value = String(mins);
      }
    }
  }
  pubStartsAtInput?.addEventListener("change", syncPubWindowDuration);
  pubEndsAtInput?.addEventListener("change", syncPubWindowDuration);

  function syncPubModeButtons() {
    const isStrict = Boolean(pubStrictChk?.checked && pubMobileChk?.checked);
    const isPartialStrict = Boolean(pubStrictChk?.checked || pubMobileChk?.checked);
    if (modeNormalBtn) {
      modeNormalBtn.style.border = !isPartialStrict ? "2px solid #00e676" : "1px solid rgba(148,163,184,0.35)";
      modeNormalBtn.style.background = !isPartialStrict ? "rgba(0,230,118,0.14)" : "rgba(15,23,42,0.7)";
    }
    if (modeStrictBtn) {
      modeStrictBtn.style.border = isStrict ? "2px solid #fbbf24" : "1px solid rgba(251,191,36,0.4)";
      modeStrictBtn.style.background = isStrict ? "rgba(251,191,36,0.18)" : "rgba(15,23,42,0.7)";
    }
  }

  modeNormalBtn?.addEventListener("click", () => {
    if (pubStrictChk) pubStrictChk.checked = false;
    if (pubMobileChk) pubMobileChk.checked = false;
    syncPubModeButtons();
  });
  modeStrictBtn?.addEventListener("click", () => {
    if (pubStrictChk) pubStrictChk.checked = true;
    if (pubMobileChk) pubMobileChk.checked = true;
    syncPubModeButtons();
  });
  pubStrictChk?.addEventListener("change", syncPubModeButtons);
  pubMobileChk?.addEventListener("change", syncPubModeButtons);

  openPubBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      if (publishModal) publishModal.style.display = "flex";
      if (successView) successView.style.display = "none";
      syncPubModeButtons();
    });
  });

  closePubBtn?.addEventListener("click", () => {
    if (publishModal) publishModal.style.display = "none";
  });

  publishForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const coachingName = qs("#pubCoachingName")?.value.trim() || "Institute";
    const examTitle = qs("#pubExamTitle")?.value.trim() || "Online Exam";
    const duration = Number(qs("#pubDuration")?.value || 60);

    const strictSafeBrowser = Boolean(qs("#pubStrictSeb")?.checked);
    const blockMobile = Boolean(qs("#pubBlockMobile")?.checked);
    const rawMaxAttempt = qs("#pubMaxAttemptQuestions")?.value?.trim();
    const maxAttemptQuestions = rawMaxAttempt && Number(rawMaxAttempt) > 0 ? Number(rawMaxAttempt) : null;

    const rawStartsAt = pubStartsAtInput?.value?.trim() || "";
    const rawEndsAt = pubEndsAtInput?.value?.trim() || "";
    let startsAtIso = null;
    let endsAtIso = null;
    if (rawStartsAt) {
      const sDate = new Date(rawStartsAt);
      if (Number.isNaN(sDate.getTime())) {
        showToast("Please select a valid Start Date & Time.", "warning");
        return;
      }
      startsAtIso = sDate.toISOString();
    }
    if (rawEndsAt) {
      const eDate = new Date(rawEndsAt);
      if (Number.isNaN(eDate.getTime())) {
        showToast("Please select a valid Last / End Date & Time.", "warning");
        return;
      }
      endsAtIso = eDate.toISOString();
    }
    if (startsAtIso && endsAtIso && new Date(endsAtIso) <= new Date(startsAtIso)) {
      showToast("⚠️ Last / End Time must be strictly after Start Time.", "warning");
      return;
    }

    const payload = {
      coaching_name: coachingName,
      exam_title: examTitle,
      duration_minutes: duration,
      max_attempt_questions: maxAttemptQuestions,
      strict_safe_browser: strictSafeBrowser,
      block_mobile: blockMobile,
      starts_at: startsAtIso,
      ends_at: endsAtIso,
    };

    try {
      showToast("Publishing exam...", "info", 1500);
      let shareUrl = "";
      let waUrl = "";

      const base = window.location.origin;
      const qParams = new URLSearchParams({
        coaching: coachingName,
        exam: examTitle,
        duration: String(duration),
      });
      if (startsAtIso) qParams.set("starts_at", startsAtIso);
      if (endsAtIso) qParams.set("ends_at", endsAtIso);
      if (maxAttemptQuestions) {
        qParams.set("max_attempt", String(maxAttemptQuestions));
      }
      if (strictSafeBrowser && blockMobile) {
        qParams.set("strict_mode", "1");
      } else {
        if (strictSafeBrowser) qParams.set("strict_seb", "1");
        if (blockMobile) qParams.set("block_mobile", "1");
      }

      try {
        const res = await postJson("/exam/admin/publish-coaching-exam", payload);
        if (res.slug) qParams.set("exam_id", res.slug);
        if (res.exam_id) {
          const sel = qs("#coachingSubmissionExamFilter");
          if (sel) sel.value = String(res.exam_id);
        }
        loadCoachingSubmissions();
      } catch (backendErr) {
        console.warn("Backend publish fallback to direct client link:", backendErr);
      }

      shareUrl = `${base}/src/pages/mcq-exam.html?${qParams.toString()}`;
      let deviceLine = "📱 *Device:* 100% Mobile & PC Friendly";
      let instructionsLine = "⚠️ *Instructions:* Open link, enter your Name & Roll Number to start. Screen lockdown and dynamic identity watermark are active.";
      if (strictSafeBrowser || blockMobile) {
        const parts = [];
        if (strictSafeBrowser) parts.push("ExamGuard Browser Compulsory");
        if (blockMobile) parts.push("Laptop/PC Only (Mobile Blocked)");
        deviceLine = `🔒 *Security Mode:* Strict Mode Exam (${parts.join(" + ")})`;
        instructionsLine = blockMobile
          ? "⚠️ *Instructions:* Open on a Windows Laptop or Desktop inside ExamGuard Browser (Mobile & normal browsers are blocked)."
          : "⚠️ *Instructions:* Open inside ExamGuard Browser, enter your Name & Roll Number to start.";
      }
      const windowLine = (startsAtIso || endsAtIso)
        ? `\n🗓️ *Exam Window:* ${startsAtIso ? new Date(startsAtIso).toLocaleString() : "Now"} → ${endsAtIso ? new Date(endsAtIso).toLocaleString() : "Open"}`
        : "";
      const waMsg = `📝 *Online Proctored Exam Announcement*\n🏛️ *Institute:* ${coachingName}\n📚 *Exam:* ${examTitle}\n⏱️ *Duration:* ${duration} Minutes${windowLine}\n${deviceLine}\n\n👉 *Start Exam Here:* ${shareUrl}\n\n${instructionsLine}`;
      waUrl = `https://api.whatsapp.com/send?text=${encodeURIComponent(waMsg)}`;

      if (shareableInput) shareableInput.value = shareUrl;
      if (whatsappBtn) whatsappBtn.href = waUrl;
      if (previewBtn) previewBtn.href = shareUrl;
      if (successView) successView.style.display = "block";

      showToast("🚀 Exam published! Copy link or share on WhatsApp.", "success", 4000);
    } catch (err) {
      showToast(err.message, "warning");
    }
  });

  copyBtn?.addEventListener("click", async () => {
    if (shareableInput) {
      try {
        await navigator.clipboard.writeText(shareableInput.value);
        showToast("📋 Shareable exam link copied to clipboard!", "success");
      } catch {
        shareableInput.select();
        document.execCommand("copy");
        showToast("📋 Link copied!", "success");
      }
    }
  });
}

// ---------------------------------------------------------------------------
// DYNAMIC ANTI-LEAK SECURITY WATERMARK & CANDIDATE ONBOARDING
// ---------------------------------------------------------------------------

let watermarkInterval = null;

function initExamWatermark(studentName, rollNo, coachingName) {
  const overlay = qs("#examWatermarkOverlay");
  if (!overlay) return;

  studentName = studentName || localStorage.getItem("examguard_student_name") || "Student";
  rollNo = rollNo || localStorage.getItem("examguard_roll_no") || "ROLL-XX";
  coachingName = coachingName || localStorage.getItem("examguard_coaching_name") || "ExamGuard AI";

  function renderWatermark() {
    const timeStr = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const textLabel = `${studentName} • ${rollNo} • ${coachingName} • ${timeStr}`;

    // 1. Populate visible grid units across the viewport
    const cols = Math.ceil(window.innerWidth / 300);
    const rows = Math.ceil(window.innerHeight / 180);
    const totalChips = Math.min(cols * rows, 36);

    let html = "";
    for (let i = 0; i < totalChips; i++) {
      html += `<div class="watermark-unit">${escapeHtml(textLabel)}</div>`;
    }
    overlay.innerHTML = html;

    // 2. High-Resolution Canvas Pattern for tamper-proof background
    try {
      const canvas = document.createElement("canvas");
      canvas.width = 380;
      canvas.height = 200;
      const ctx = canvas.getContext("2d");
      if (ctx) {
        ctx.rotate((-22 * Math.PI) / 180);
        ctx.font = "bold 13px 'JetBrains Mono', monospace";
        ctx.fillStyle = "rgba(255, 255, 255, 0.11)";
        ctx.fillText(`${studentName} • ${rollNo}`, 20, 110);
        ctx.fillText(`${coachingName} • ${timeStr}`, 20, 135);
        overlay.style.backgroundImage = `url(${canvas.toDataURL()})`;
        overlay.style.backgroundRepeat = "repeat";
      }
    } catch { }
  }

  renderWatermark();
  if (watermarkInterval) clearInterval(watermarkInterval);
  watermarkInterval = setInterval(renderWatermark, 60000); // Live timestamp refresh
  window.addEventListener("resize", renderWatermark);
}

function wireCoachingStudentGate() {
  const urlParams = new URLSearchParams(window.location.search);
  const coachingParam = urlParams.get("coaching");
  const examParam = urlParams.get("exam");
  const gate = qs("#coachingStudentGate");

  if (!coachingParam && !examParam) {
    // If not a coaching exam URL, but student details are saved, init watermark with defaults
    const savedName = localStorage.getItem("examguard_student_name");
    const savedRoll = localStorage.getItem("examguard_roll_no");
    if (savedName && savedRoll) {
      initExamWatermark(savedName, savedRoll, "ExamGuard AI");
    }
    return;
  }

  const coachingName = coachingParam || "Institute";
  const examTitle = examParam || "Proctored Examination";

  localStorage.setItem("examguard_coaching_name", coachingName);
  document.title = `${examTitle} | ${coachingName} - ExamGuard AI`;

  // Update topbar header brand with coaching name
  const brandEl = qs(".brand");
  if (brandEl) {
    brandEl.textContent = `${coachingName} • ${examTitle}`;
  }

  const savedName = localStorage.getItem("examguard_student_name");
  const savedRoll = localStorage.getItem("examguard_roll_no");

  if (savedName && savedRoll && getToken()) {
    // Already registered & authenticated
    if (gate) gate.style.display = "none";
    initExamWatermark(savedName, savedRoll, coachingName);
    loadQuestions();
    return;
  }

  // Show Candidate Self-Registration Gate
  if (gate) {
    gate.style.display = "flex";
    const badge = qs("#gateCoachingBadge");
    const title = qs("#gateExamTitle");
    if (badge) badge.textContent = `🏛️ ${coachingName}`;
    if (title) title.textContent = examTitle;

    const form = qs("#coachingCandidateForm");
    form?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = qs("#coachingStudentName")?.value.trim();
      const roll = qs("#coachingStudentRoll")?.value.trim();
      const contact = qs("#coachingStudentContact")?.value.trim() || "";

      if (!name || !roll) {
        alert("Please enter both your Full Name and Roll Number.");
        return;
      }

      try {
        const res = await postJson("/auth/coaching-candidate-onboard", {
          name,
          roll_no: roll,
          contact,
          coaching_name: coachingName,
          exam_id: urlParams.get("exam_id") || "",
        });

        localStorage.setItem("examguard_token", res.access_token);
        localStorage.setItem("token", res.access_token);
        localStorage.setItem("examguard_student_name", name);
        localStorage.setItem("examguard_roll_no", roll);
        localStorage.setItem("examguard_session_id", String(res.session_id));

        gate.style.display = "none";
        initExamWatermark(name, roll, coachingName);
        showToast(`Welcome, ${name}! Assessment initialized.`, "success", 3000);
        loadQuestions();
      } catch (err) {
        // Fallback local onboarding if server is sleeping
        localStorage.setItem("examguard_token", `offline_token_${roll}`);
        localStorage.setItem("examguard_student_name", name);
        localStorage.setItem("examguard_roll_no", roll);
        gate.style.display = "none";
        initExamWatermark(name, roll, coachingName);
        loadQuestions();
      }
    });
  }
}


async function initializeAdminDashboard() {
  if (!qs("#adminLoginForm") && !qs("#adminDashboardContent")) return;
  const loginCard = qs("#adminLoginCard");
  const content = qs("#adminDashboardContent");

  // Enforce session login: Every time the browser is newly opened, require login
  const hasActiveSession = sessionStorage.getItem("examguard_admin_session") === "true";
  if (!hasActiveSession) {
    localStorage.removeItem("examguard_admin_token");
    localStorage.removeItem("adminToken");
    localStorage.removeItem("examguard_token");
    localStorage.removeItem("token");
  }

  const token = getToken();

  // Wire admin login form directly inside admin dashboard initialization
  const adminLoginForm = qs("#adminLoginForm");
  if (adminLoginForm && !adminLoginForm.dataset.wired) {
    adminLoginForm.dataset.wired = "true";
    adminLoginForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      await handleAdminLogin(e);
    });
  }

  if (!token || !hasActiveSession) {
    if (adminLoginForm) {
      const u = adminLoginForm.querySelector('[name="username"]');
      const p = adminLoginForm.querySelector('[name="password"]');
      if (u) u.value = "";
      if (p) p.value = "";
    }
    if (loginCard) loginCard.style.display = "block";
    if (content) content.style.display = "none";
    return;
  }

  // Fetch current admin profile to determine if Super Admin or Coaching Admin
  let profile = null;
  try {
    profile = await getJson("/admin/current-profile");
    if (profile) {
      localStorage.setItem('examguard_is_super_admin', profile.is_super_admin ? 'true' : 'false');
      if (profile.institute_name) {
        localStorage.setItem('examguard_institute_name', profile.institute_name);
      } else {
        localStorage.removeItem('examguard_institute_name');
      }
    }
  } catch (err) {
    console.warn("Could not fetch current admin profile:", err);
  }

  const isSuperAdmin = profile ? profile.is_super_admin : (localStorage.getItem("examguard_is_super_admin") === "true");
  const instituteName = profile?.institute_name || localStorage.getItem("examguard_institute_name");

  // Update topbar badges & portal state
  const userPill = qs("[data-admin-user-pill]");
  const instPill = qs("#instituteBadgePill");
  const instPillText = qs("#instituteBadgeText");
  const welcomeBanner = qs("#coachingWelcomeBanner");
  const bannerCoachingName = qs("#bannerCoachingName");

  if (isSuperAdmin) {
    if (userPill) userPill.textContent = "Admin: Super Admin (Master)";
    if (instPill) instPill.style.display = "none";
    if (welcomeBanner) welcomeBanner.style.display = "none";
    const tabInstitutesBtn = qs("#tabBtnInstitutes");
    if (tabInstitutesBtn) tabInstitutesBtn.style.display = "inline-flex";

    const pubCoachingInput = qs("#pubCoachingName");
    if (pubCoachingInput) {
      pubCoachingInput.readOnly = false;
      pubCoachingInput.style.background = "";
      pubCoachingInput.style.borderColor = "";
      pubCoachingInput.title = "";
    }
  } else if (instituteName) {
    if (userPill) userPill.textContent = `Coaching: ${instituteName}`;
    if (instPill) {
      instPill.style.display = "inline-flex";
      if (instPillText) instPillText.textContent = `🏛️ ${instituteName}`;
    }
    if (welcomeBanner) {
      welcomeBanner.style.display = "block";
      if (bannerCoachingName) bannerCoachingName.textContent = instituteName;
    }
    const tabInstitutesBtn = qs("#tabBtnInstitutes");
    if (tabInstitutesBtn) tabInstitutesBtn.style.display = "none";

    // Auto-lock Coaching field in publish exam modal
    const pubCoachingInput = qs("#pubCoachingName");
    if (pubCoachingInput) {
      pubCoachingInput.value = instituteName;
      pubCoachingInput.readOnly = true;
      pubCoachingInput.style.background = "rgba(16, 185, 129, 0.1)";
      pubCoachingInput.style.borderColor = "rgba(16, 185, 129, 0.4)";
      pubCoachingInput.title = `Locked to your registered coaching: ${instituteName}`;
    }
  }

  if (loginCard) loginCard.style.display = "none";
  if (content) content.style.display = "block";

  qs("#createMcqForm")?.addEventListener("submit", handleCreateMcq);
  wireMcqStudio();
  wireInstituteManagement();

  const loadTasks = [
    loadStudentsList(),
    loadContestSchedule(),
    loadCodingProblem(),
    loadExamHistory(),
    loadAdminMcqs(),
    loadCoachingSubmissions(),
  ];

  if (isSuperAdmin) {
    loadTasks.push(loadInstitutesList());
  }

  await Promise.all(loadTasks);

  // Periodic auto-refresh for live candidate submissions
  if (!window._coachingSubmissionsPoller) {
    window._coachingSubmissionsPoller = setInterval(() => {
      loadCoachingSubmissions();
      loadStudentsList();
      if (localStorage.getItem("examguard_is_super_admin") === "true") {
        loadInstitutesList();
      }
    }, 20000);
  }
}


async function initializeStudentAccess() {
  const isQuestionExamPage = Boolean(qs("[data-question-list]"));
  const isCodingExamPage = Boolean(qs("[data-coding-contest]"));
  const isExamPage = isQuestionExamPage || isCodingExamPage;
  const inviteToken = getInviteTokenFromUrl();

  if (isExamPage && window.ExamGuardTracking?.blockMobileExam?.("initialize_student_access")) {
    setStatus("Mobile and tablet devices are blocked for this exam.", "warning");
    return;
  }

  if (inviteToken) {
    if (!isExamPage) return;
    if (window.ExamGuardExamEnvironmentReady === false) {
      setExamStatus("Open this link in ExamGuard Browser to start your exam.", "warning");
      return;
    }
    await startInviteExam();
    return;
  }

  wireCoachingStudentGate();

  if (isQuestionExamPage) {
    await loadQuestions();
  } else if (isCodingExamPage && getToken()) {
    notifyStudentReady();
  }
}

window.ExamGuardInviteGate = {
  isActive: () => Boolean(getInviteTokenFromUrl() && qs("[data-invite-pin-gate]")) && !getToken(),
};

function wireSectionSwitcher() {
  const btnMcq = qs('[data-switch-section="mcq"]');
  const btnCoding = qs('[data-switch-section="coding"]');
  const mcqWs = qs("[data-mcq-workspace]");
  const codingWs = qs("[data-workspace]");

  btnMcq?.addEventListener("click", () => {
    btnMcq.classList.add("active");
    btnCoding?.classList.remove("active");
    if (mcqWs) mcqWs.hidden = false;
    if (codingWs) codingWs.hidden = true;
  });

  btnCoding?.addEventListener("click", () => {
    btnCoding?.classList.add("active");
    btnMcq?.classList.remove("active");
    if (mcqWs) mcqWs.hidden = true;
    if (codingWs) {
      codingWs.hidden = false;
      window.dispatchEvent(new Event("resize"));
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  wireSectionSwitcher();
  const isAdminPage = window.location.pathname.includes('admin.html');
  const isExamPage = window.location.pathname.includes('exam.html');
  const isLoginPage = window.location.pathname.includes('login.html');

  // Wake up the Render backend on login/admin pages
  if (isLoginPage || isAdminPage) {
    fetch(`${API_BASE}/ping`).catch(() => { });
  }

  if (isExamPage && !getToken() && !isLoginPage) {
    const inviteToken = getInviteTokenFromUrl();
    if (!inviteToken) {
      setExamStatus("Use the email exam link to begin. Student login is not required for this flow.", "warning");
      return;
    }
  }

  // Tab switching on login page
  if (isLoginPage) {
    const tabButtons = document.querySelectorAll(".tab-btn");
    const tabPanels = document.querySelectorAll("[data-tab-panel]");
    tabButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        tabButtons.forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
        tabPanels.forEach((panel) => {
          panel.classList.toggle("active", panel.dataset.tabPanel === tab);
        });
      });
    });

    const stuModeBtns = document.querySelectorAll(".stu-mode-btn");
    const stuModePanels = document.querySelectorAll("[data-stu-panel]");
    stuModeBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.stuMode;
        stuModeBtns.forEach((b) => b.classList.toggle("active", b.dataset.stuMode === mode));
        stuModePanels.forEach((p) => {
          p.style.display = p.dataset.stuPanel === mode ? "block" : "none";
        });
      });
    });

    populateCoachingStudentEmailPickers();
  }

  qs("#student-pw-login-form")?.addEventListener("submit", handleStudentPasswordLogin);
  qs("#student-pw-register-form")?.addEventListener("submit", handleStudentPasswordRegister);
  qs("#student-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await handleStudentLogin(e);
  });
  qs("#admin-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await handleAdminLogin(e);
  });
  qs("#adminLoginForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await handleAdminLogin(e);
  });
  qs("#adminLogoutBtn")?.addEventListener("click", handleAdminLogout);
  qs("#csvUploadForm")?.addEventListener("submit", async (event) => {
    try {
      await uploadCsv(event);
    } catch (error) {
      setStatus(error.message, "warning");
    }
  });
  qs("[data-generate-pins]")?.addEventListener("click", generatePins);
  qs("[data-send-invites]")?.addEventListener("click", sendInvites);
  qs("[data-send-test-email]")?.addEventListener("click", sendTestEmail);
  qs("[data-download-report]")?.addEventListener("click", () => downloadReport());
  qs("#btnDownloadCandidateResults")?.addEventListener("click", () => downloadCandidateResults());
  qs("[data-refresh-exam-history]")?.addEventListener("click", loadExamHistory);
  qs("#btnRefreshCoachingSubmissions")?.addEventListener("click", () => {
    loadCoachingSubmissions();
    showToast("Submissions refreshed!", "info", 1500);
  });

  qs("#coachingSubmissionExamFilter")?.addEventListener("change", () => {
    loadCoachingSubmissions();
  });
  qs("[data-exam-history]")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-download-exam-report]");
    if (!button) return;
    downloadReport(button.dataset.downloadExamReport, button.dataset.reportFilename);
  });
  qs("#contestScheduleForm")?.addEventListener("submit", async (event) => {
    try {
      await saveContestSchedule(event);
    } catch (error) {
      setStatus(error.message, "warning");
    }
  });
  qs("#enablePython")?.addEventListener("change", syncStarterVisibility);
  qs("#enableCpp")?.addEventListener("change", syncStarterVisibility);
  qs("#enableJava")?.addEventListener("change", syncStarterVisibility);
  qs("#enableC")?.addEventListener("change", syncStarterVisibility);
  qs("#enableJavascript")?.addEventListener("change", syncStarterVisibility);
  qs("#aiQuestionForm")?.addEventListener("submit", generateAiQuestions);
  qs("[data-add-all-ai-questions]")?.addEventListener("click", addAllAiQuestions);
  qs("[data-ai-question-results]")?.addEventListener("click", (event) => {
    const useButton = event.target.closest("[data-use-ai-question]");
    if (useButton) {
      useAiQuestion(Number(useButton.dataset.useAiQuestion));
      return;
    }
    const addButton = event.target.closest("[data-add-ai-question]");
    if (addButton) {
      addAiQuestion(Number(addButton.dataset.addAiQuestion));
    }
  });
  qs("[data-add-problem]")?.addEventListener("click", () => addProblemDraft());
  qs("[data-remove-problem]")?.addEventListener("click", removeActiveProblemDraft);
  qs("[data-problem-bank]")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-select-problem]");
    if (!button) return;
    setActiveProblemDraft(Number(button.dataset.selectProblem));
  });
  qs("#codingProblemForm")?.addEventListener("input", () => {
    syncActiveProblemDraft();
    renderProblemBank();
    renderProblemSummary(adminProblemDrafts);
  });
  qs("#codingProblemForm")?.addEventListener("submit", async (event) => {
    try {
      await saveCodingProblem(event);
    } catch (error) {
      setStatus(error.message, "warning");
    }
  });
  // Student table event delegations (Resend individual invite & Copy Link)
  qs("#studentsTableBody")?.addEventListener("click", async (event) => {
    const resendBtn = event.target.closest("[data-resend-student]");
    if (resendBtn) {
      const studentId = Number(resendBtn.dataset.resendStudent);
      resendBtn.disabled = true;
      resendBtn.textContent = "Sending...";
      await resendStudentInvite(studentId);
      resendBtn.disabled = false;
      resendBtn.textContent = "✉️ Resend";
      return;
    }

    const copyBtn = event.target.closest("[data-copy-link]");
    if (copyBtn) {
      const studentId = copyBtn.dataset.copyLink;
      const student = adminStudentsList.find((s) => String(s.id) === String(studentId));
      if (student) {
        // Construct standard invite link or prompt
        const baseUrl = window.location.origin;
        const link = `${baseUrl}/exam?student_id=${student.id}&roll=${encodeURIComponent(student.roll_no || "")}`;
        try {
          await navigator.clipboard.writeText(link);
          showToast(`Exam link for ${student.name} copied to clipboard!`, "success");
        } catch {
          prompt("Copy candidate exam link:", link);
        }
      }
    }
  });

  // Search input filter for students
  qs("#studentSearchInput")?.addEventListener("input", (e) => {
    studentSearchQuery = e.target.value.trim();
    renderStudentsTable();
  });

  // Filter chips (All, Sent, Pending, Failed)
  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-filter]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentStudentFilter = btn.dataset.filter;
      renderStudentsTable();
    });
  });

  // Refresh students button
  qs("#btnRefreshStudents")?.addEventListener("click", async () => {
    showToast("Refreshing student list...", "info", 1500);
    await loadStudentsList();
  });

  // Resend all invites button
  qs("#resendAllInvitesBtn")?.addEventListener("click", resendAllInvites);

  initializeAdminDashboard().catch(() => { });
  initializeStudentAccess();
});


window.addEventListener("pagehide", () => {
  if (!localStorage.getItem("examguard_session_id")) return;
  window.ExamGuardTracking?.sendEvent?.(
    "EXAM_END",
    "Student exam page hidden or closed.",
    { trigger: "pagehide" },
    { keepalive: true }
  );
});
