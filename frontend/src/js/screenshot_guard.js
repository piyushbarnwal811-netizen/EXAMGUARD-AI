/**
 * ExamGuard AI - Anti-Screenshot & Screen-Privacy Shield
 *
 * Provides fast blackout protection on PrintScreen, Snipping shortcuts,
 * print preview, tab/window blur, context-menu/copy attempts, and logs
 * SCREENSHOT_ATTEMPT violations to both Live Cockpit & DB audit logs.
 */
(function () {
  "use strict";

  let shieldActive = false;
  let veilHideTimer = null;
  let lastLoggedAt = 0;

  function ensureStyles() {
    if (document.getElementById("egScreenshotGuardStyles")) return;
    const style = document.createElement("style");
    style.id = "egScreenshotGuardStyles";
    style.textContent = `
      @media print {
        html, body {
          display: none !important;
          visibility: hidden !important;
        }
      }
      body.eg-screen-protected,
      body.eg-screen-protected .question-card,
      body.eg-screen-protected .option-choice-card,
      body.eg-screen-protected .mcq-question-card {
        -webkit-user-select: none !important;
        user-select: none !important;
        -webkit-touch-callout: none !important;
        -webkit-user-drag: none !important;
      }
      #egPrivacyVeil {
        position: fixed;
        inset: 0;
        z-index: 2147483640;
        background: #020617;
        color: #f8fafc;
        display: none;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        text-align: center;
        padding: 24px;
        font-family: 'Plus Jakarta Sans', system-ui, sans-serif;
      }
      #egPrivacyVeil.visible {
        display: flex !important;
      }
    `;
    document.head.appendChild(style);
  }

  function ensureVeil() {
    ensureStyles();
    let veil = document.getElementById("egPrivacyVeil");
    if (!veil) {
      veil = document.createElement("div");
      veil.id = "egPrivacyVeil";
      veil.innerHTML = `
        <div style="max-width:440px;width:100%;background:#0f172a;border:2px solid #ef4444;border-radius:18px;padding:28px 22px;box-shadow:0 0 40px rgba(239,68,68,0.35);">
          <div style="font-size:44px;margin-bottom:10px;">🛡️🔒</div>
          <h2 style="margin:0 0 8px;color:#fff;font-size:1.25rem;">Screen Protected — Capture Blocked</h2>
          <p style="margin:0 0 12px;color:#cbd5e1;font-size:0.9rem;line-height:1.5;">
            Screenshots, printing, copy/paste, and switching windows are strictly prohibited during the exam.
          </p>
          <p style="margin:0;color:#fca5a5;font-size:0.8rem;font-weight:700;">
            This security event has been logged to the Invigilator Cockpit.
          </p>
        </div>
      `;
      document.body.appendChild(veil);
    }
    return veil;
  }

  function isExamRunning() {
    if (shieldActive) return true;
    const activeMcq = document.getElementById("activeExamSection");
    if (activeMcq && activeMcq.style.display !== "none") return true;
    const workspaces = document.querySelectorAll("[data-mcq-workspace], [data-workspace]");
    for (const el of workspaces) {
      if (!el.hidden) return true;
    }
    return Boolean(window.ExamGuardLockdown?.hasStarted?.());
  }

  function triggerPrivacyBlackout(reason = "SCREENSHOT_ATTEMPT", durationMs = 2600, logViolation = true) {
    if (!isExamRunning()) return;
    const veil = ensureVeil();
    veil.classList.add("visible");
    clearTimeout(veilHideTimer);
    veilHideTimer = setTimeout(() => {
      if (document.visibilityState === "visible" && document.hasFocus()) {
        veil.classList.remove("visible");
      }
    }, durationMs);

    // Overwrite clipboard safely if permitted
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText("ExamGuard AI: Screen capture & copying disabled.").catch(() => {});
    }

    if (!logViolation) return;
    const now = Date.now();
    if (now - lastLoggedAt < 1800) return;
    lastLoggedAt = now;

    const details = {
      reason,
      detected_at: new Date().toISOString(),
      confidence: 0.99,
    };
    window.ExamGuardInvigilatorClient?.setViolation?.(reason, details);
    window.ExamGuardTracking?.sendEvent?.(
      reason,
      `Security blackout triggered: ${reason}`,
      details,
      { keepalive: true }
    );
  }

  function isScreenshotKeyCombo(e) {
    const k = String(e.key || "").toLowerCase();
    const code = String(e.code || "").toLowerCase();
    if (k === "printscreen" || code === "printscreen" || k === "snapshot" || e.keyCode === 44) return true;
    if (e.metaKey && e.shiftKey && ["s", "3", "4", "5"].includes(k)) return true; // Win+Shift+S / Cmd+Shift+3/4/5
    if ((e.ctrlKey || e.metaKey) && k === "p") return true; // Print / Save as PDF
    if (e.ctrlKey && e.shiftKey && ["s", "i", "j", "c"].includes(k)) return true; // DevTools / Web Capture
    if (k === "f12") return true;
    return false;
  }

  function attachGuards() {
    ensureStyles();

    const handleKey = (e) => {
      if (!isExamRunning()) return;
      if (isScreenshotKeyCombo(e)) {
        e.preventDefault();
        e.stopPropagation();
        triggerPrivacyBlackout("SCREENSHOT_ATTEMPT", 3000, true);
      }
    };

    window.addEventListener("keydown", handleKey, true);
    window.addEventListener("keyup", handleKey, true);

    window.addEventListener("beforeprint", (e) => {
      if (!isExamRunning()) return;
      e.preventDefault();
      triggerPrivacyBlackout("SCREENSHOT_ATTEMPT", 3500, true);
    });

    document.addEventListener("copy", (e) => {
      if (!isExamRunning()) return;
      e.preventDefault();
      triggerPrivacyBlackout("COPY_PASTE", 1400, true);
    }, true);

    document.addEventListener("cut", (e) => {
      if (!isExamRunning()) return;
      e.preventDefault();
    }, true);

    document.addEventListener("contextmenu", (e) => {
      if (!isExamRunning()) return;
      e.preventDefault();
    }, true);

    document.addEventListener("dragstart", (e) => {
      if (!isExamRunning()) return;
      e.preventDefault();
    }, true);

    // Hide questions immediately whenever window loses focus or hides (prevents background screenshot / app-switcher leak)
    let lastBlurAt = 0;
    window.addEventListener("blur", () => {
      if (!isExamRunning()) return;
      lastBlurAt = Date.now();
      ensureVeil().classList.add("visible");
    });

    window.addEventListener("focus", () => {
      const veil = document.getElementById("egPrivacyVeil");
      const elapsed = lastBlurAt ? Date.now() - lastBlurAt : 0;
      if (lastBlurAt && elapsed > 0 && elapsed < 2500 && isExamRunning()) {
        // Brief focus steal (<2.5s) is characteristic of Snipping Tool / OS screenshot overlay
        triggerPrivacyBlackout("SCREENSHOT_ATTEMPT", 2200, true);
      }
      if (veil && veil.classList.contains("visible")) {
        clearTimeout(veilHideTimer);
        veilHideTimer = setTimeout(() => {
          veil.classList.remove("visible");
        }, 1200);
      }
    });

    // Block Android 3-finger swipe screenshot gesture during active exam
    const handleMultiTouch = (e) => {
      if (!isExamRunning()) return;
      if (e.touches && e.touches.length >= 3) {
        e.preventDefault?.();
        triggerPrivacyBlackout("SCREENSHOT_ATTEMPT", 3000, true);
      }
    };
    document.addEventListener("touchstart", handleMultiTouch, { passive: false, capture: true });
    document.addEventListener("touchmove", handleMultiTouch, { passive: false, capture: true });

    // Prevent web screen-recording / getDisplayMedia capture during exam
    if (navigator.mediaDevices && typeof navigator.mediaDevices.getDisplayMedia === "function") {
      const origGetDisplayMedia = navigator.mediaDevices.getDisplayMedia.bind(navigator.mediaDevices);
      navigator.mediaDevices.getDisplayMedia = function () {
        if (isExamRunning()) {
          triggerPrivacyBlackout("SCREENSHOT_ATTEMPT", 3000, true);
          return Promise.reject(new DOMException("Screen capture is disabled during proctored exam.", "NotAllowedError"));
        }
        return origGetDisplayMedia.apply(navigator.mediaDevices, arguments);
      };
    }

    document.addEventListener("visibilitychange", () => {
      if (!isExamRunning()) return;
      const veil = ensureVeil();
      if (document.hidden) {
        veil.classList.add("visible");
      } else {
        clearTimeout(veilHideTimer);
        veilHideTimer = setTimeout(() => {
          veil.classList.remove("visible");
        }, 900);
      }
    });
  }

  function activate() {
    shieldActive = true;
    document.body?.classList?.add("eg-screen-protected");
    ensureVeil();
  }

  function deactivate() {
    shieldActive = false;
    document.body?.classList?.remove("eg-screen-protected");
    const veil = document.getElementById("egPrivacyVeil");
    if (veil) veil.classList.remove("visible");
  }

  document.addEventListener("DOMContentLoaded", attachGuards);
  document.addEventListener("examguard:student-ready", activate);
  window.addEventListener("examguard:exam-submitted", deactivate);

  window.ExamGuardScreenshotGuard = {
    activate,
    deactivate,
    triggerPrivacyBlackout,
  };
})();
