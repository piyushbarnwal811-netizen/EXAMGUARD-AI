import {
  FaceLandmarker,
  FilesetResolver,
  ObjectDetector,
} from "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.22/vision_bundle.mjs";

const PROCTOR_MODEL_URL =
  "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task";
const PROCTOR_WASM_URL =
  "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.22/wasm";
const PHONE_DETECTOR_MODEL_URL =
  "https://storage.googleapis.com/mediapipe-models/object_detector/efficientdet_lite0/float32/1/efficientdet_lite0.tflite";

const AI_CHEAT_EVENTS = {
  faceMissing: "FACE_MISSING",
  lookingAway: "LOOKING_AWAY",
  multipleFaces: "MULTIPLE_FACES",
  mobilePhone: "MOBILE_PHONE_DETECTED",
};

const proctorState = {
  vision: null,
  faceLandmarker: null,
  objectDetector: null,
  running: false,
  lastFrameAt: 0,
  objectDetectionFrames: 0,
  neutral: null,
  neutralSamples: [],
  violationKey: "",
  violationFrames: 0,
  cooldowns: new Map(),
  phonePresenceFrames: 0,
  phoneAbsentFrames: 0,
  phoneDetectionActive: false,
};

const LANDMARKS = {
  noseTip: 1,
  leftEyeOuter: 33,
  leftEyeInner: 133,
  rightEyeInner: 362,
  rightEyeOuter: 263,
  leftEyeTop: 159,
  leftEyeBottom: 145,
  rightEyeTop: 386,
  rightEyeBottom: 374,
  leftIris: [468, 469, 470, 471, 472],
  rightIris: [473, 474, 475, 476, 477],
};

function average(points) {
  return {
    x: points.reduce((sum, point) => sum + point.x, 0) / points.length,
    y: points.reduce((sum, point) => sum + point.y, 0) / points.length,
  };
}

function faceBounds(landmarks) {
  const xs = landmarks.map((point) => point.x);
  const ys = landmarks.map((point) => point.y);
  return {
    width: Math.max(...xs) - Math.min(...xs),
    height: Math.max(...ys) - Math.min(...ys),
  };
}

function irisCenter(landmarks, indices) {
  if (landmarks.length <= Math.max(...indices)) return null;
  return average(indices.map((index) => landmarks[index]));
}

function faceMeasurements(landmarks) {
  const nose = landmarks[LANDMARKS.noseTip];
  const bounds = faceBounds(landmarks);
  const eyeCenter = average([
    landmarks[LANDMARKS.leftEyeOuter],
    landmarks[LANDMARKS.rightEyeOuter],
  ]);
  const yaw = (nose.x - eyeCenter.x) / bounds.width;
  const pitch = (nose.y - eyeCenter.y) / bounds.height;
  const leftIris = irisCenter(landmarks, LANDMARKS.leftIris);
  const rightIris = irisCenter(landmarks, LANDMARKS.rightIris);

  if (!leftIris || !rightIris) {
    return { yaw, pitch, gazeX: 0, gazeY: 0, hasIris: false };
  }

  const leftEyeCenter = average([
    landmarks[LANDMARKS.leftEyeOuter],
    landmarks[LANDMARKS.leftEyeInner],
  ]);
  const rightEyeCenter = average([
    landmarks[LANDMARKS.rightEyeInner],
    landmarks[LANDMARKS.rightEyeOuter],
  ]);
  const leftEyeWidth = Math.abs(
    landmarks[LANDMARKS.leftEyeInner].x - landmarks[LANDMARKS.leftEyeOuter].x
  );
  const rightEyeWidth = Math.abs(
    landmarks[LANDMARKS.rightEyeOuter].x - landmarks[LANDMARKS.rightEyeInner].x
  );
  const leftEyeHeight = Math.abs(
    landmarks[LANDMARKS.leftEyeTop].y - landmarks[LANDMARKS.leftEyeBottom].y
  );
  const rightEyeHeight = Math.abs(
    landmarks[LANDMARKS.rightEyeTop].y - landmarks[LANDMARKS.rightEyeBottom].y
  );

  return {
    yaw,
    pitch,
    gazeX:
      ((leftIris.x - leftEyeCenter.x) / leftEyeWidth +
        (rightIris.x - rightEyeCenter.x) / rightEyeWidth) /
      2,
    gazeY:
      ((leftIris.y - leftEyeCenter.y) / leftEyeHeight +
        (rightIris.y - rightEyeCenter.y) / rightEyeHeight) /
      2,
    hasIris: true,
  };
}

function calibrateNeutral(measurements) {
  if (proctorState.neutral) return true;

  proctorState.neutralSamples.push(measurements);
  if (proctorState.neutralSamples.length < 8) return false;

  const samples = proctorState.neutralSamples;
  proctorState.neutral = {
    yaw: samples.reduce((sum, item) => sum + item.yaw, 0) / samples.length,
    pitch: samples.reduce((sum, item) => sum + item.pitch, 0) / samples.length,
    gazeX: samples.reduce((sum, item) => sum + item.gazeX, 0) / samples.length,
    gazeY: samples.reduce((sum, item) => sum + item.gazeY, 0) / samples.length,
  };
  return true;
}

function lookingAwayDirection(landmarks) {
  const measurements = faceMeasurements(landmarks);
  if (!calibrateNeutral(measurements)) return null;

  const neutral = proctorState.neutral;
  const yawDelta = measurements.yaw - neutral.yaw;
  const pitchDelta = measurements.pitch - neutral.pitch;
  const gazeDeltaX = measurements.hasIris ? measurements.gazeX - neutral.gazeX : yawDelta;
  const gazeDeltaY = measurements.hasIris ? measurements.gazeY - neutral.gazeY : pitchDelta;

  // Catch BOTH head turn (even if initial calibration was off) AND eye gaze shift
  const absYawTooWide = Math.abs(measurements.yaw) > 0.14;
  const headHorizontal = Math.abs(yawDelta) > 0.065 || absYawTooWide;
  const headVertical = Math.abs(pitchDelta) > 0.065;
  const eyeHorizontal = measurements.hasIris && Math.abs(gazeDeltaX) > 0.10;
  const eyeVertical = measurements.hasIris && Math.abs(gazeDeltaY) > 0.15;

  if (headHorizontal || eyeHorizontal) {
    const refDx = Math.abs(yawDelta) > 0.04 ? yawDelta : (absYawTooWide ? measurements.yaw : gazeDeltaX);
    return {
      direction: refDx > 0 ? "RIGHT" : "LEFT",
      confidence: Math.min(0.99, Math.max(Math.abs(yawDelta) / 0.08, Math.abs(gazeDeltaX) / 0.12, 0.72)),
    };
  }
  if (headVertical || eyeVertical) {
    const refDy = Math.abs(pitchDelta) > 0.04 ? pitchDelta : gazeDeltaY;
    return {
      direction: refDy > 0 ? "DOWN" : "UP",
      confidence: Math.min(0.99, Math.max(Math.abs(pitchDelta) / 0.08, Math.abs(gazeDeltaY) / 0.16, 0.72)),
    };
  }
  return null;
}

function showProctorWarningToast(message) {
  let toast = document.getElementById("egAiProctorToast");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "egAiProctorToast";
    toast.style.cssText = `
      position: fixed; top: 68px; left: 50%; transform: translateX(-50%);
      z-index: 999950; background: rgba(185, 28, 28, 0.94); color: #fff;
      border: 1px solid rgba(254, 202, 202, 0.6); border-radius: 12px;
      padding: 10px 18px; font-size: 0.86rem; font-weight: 700;
      box-shadow: 0 12px 30px rgba(0,0,0,0.45); text-align: center;
      max-width: 92vw; pointer-events: none; transition: opacity 0.25s ease;
    `;
    document.body.appendChild(toast);
  }
  toast.textContent = message;
  toast.style.opacity = "1";
  toast.style.display = "block";
  clearTimeout(toast._hideTimer);
  toast._hideTimer = setTimeout(() => {
    toast.style.opacity = "0";
    setTimeout(() => {
      if (toast.style.opacity === "0") toast.style.display = "none";
    }, 250);
  }, 3500);
}

function markViolation(eventType, details = {}) {
  const key = `${eventType}:${details.direction || ""}`;
  if (proctorState.violationKey === key) {
    proctorState.violationFrames += 1;
  } else {
    proctorState.violationKey = key;
    proctorState.violationFrames = 1;
  }

  if (proctorState.violationFrames < 2) return;

  const now = Date.now();
  const lastSentAt = proctorState.cooldowns.get(key) || 0;
  if (now - lastSentAt < 4000) return;

  proctorState.cooldowns.set(key, now);
  if (eventType === AI_CHEAT_EVENTS.multipleFaces) {
    showProctorWarningToast("⚠️ Multiple people detected in camera! Stay alone during exam.");
  } else if (eventType === AI_CHEAT_EVENTS.lookingAway) {
    showProctorWarningToast(`⚠️ Looking away (${details.direction || "OFF-SCREEN"}) detected & logged!`);
  } else if (eventType === AI_CHEAT_EVENTS.faceMissing) {
    showProctorWarningToast("⚠️ Face not visible in camera! Keep your face centered.");
  }

  window.ExamGuardInvigilatorClient?.setViolation?.(eventType, details);
  window.ExamGuardTracking?.sendEvent?.(
    eventType,
    "Camera AI detected suspicious exam behavior.",
    {
      detected_at: new Date().toISOString(),
      detector: "MEDIAPIPE_FACE_LANDMARKER",
      ...details,
    },
    { keepalive: true }
  );
}

let lastPhoneAlertModalAt = 0;
function showStudentPhoneAlertPopup() {
  const now = Date.now();
  if (now - lastPhoneAlertModalAt < 15000) return; // 15s cooldown to avoid spam
  lastPhoneAlertModalAt = now;

  // Haptic vibration feedback on phones
  if (typeof navigator !== "undefined" && navigator.vibrate) {
    try {
      navigator.vibrate([300, 150, 300, 150, 450]);
    } catch (_) {}
  }

  let modal = document.getElementById("examguardPhoneAlertModal");
  if (!modal) {
    modal = document.createElement("div");
    modal.id = "examguardPhoneAlertModal";
    modal.style.cssText = `
      position: fixed; inset: 0; z-index: 999999;
      background: rgba(3, 7, 18, 0.88); backdrop-filter: blur(8px);
      display: flex; align-items: center; justify-content: center;
      padding: 20px; font-family: 'Plus Jakarta Sans', system-ui, sans-serif;
    `;
    modal.innerHTML = `
      <div style="background:#0f172a;border:2px solid #ef4444;border-radius:18px;max-width:440px;width:100%;padding:28px 22px;box-shadow:0 0 50px rgba(239,68,68,0.4);text-align:center;color:#fff;">
        <div style="font-size:48px;line-height:1;margin-bottom:12px;">🚨</div>
        <div style="font-size:12px;font-weight:800;letter-spacing:1px;color:#f87171;text-transform:uppercase;margin-bottom:6px;">PROCTOR SECURITY ALERT</div>
        <h2 style="font-size:1.35rem;font-weight:800;margin:0 0 10px;color:#fff;">Secondary Mobile Phone Detected!</h2>
        <div style="background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.3);border-radius:10px;padding:12px;margin-bottom:18px;font-size:0.85rem;line-height:1.5;color:#fecaca;text-align:left;">
          <strong>दूसरा मोबाइल फोन / डिवाइस का प्रयोग वर्जित है!</strong><br>
          Camera AI has detected an unauthorized smartphone in your exam workspace. This violation along with your live webcam snapshot has been flagged to your invigilator.
        </div>
        <p style="font-size:0.8rem;color:#94a3b8;margin:0 0 20px;">
          Put away all unauthorized devices immediately to avoid automatic disqualification.
        </p>
        <button type="button" id="btnDismissPhoneAlert" style="background:#ef4444;color:#fff;border:none;padding:14px 24px;border-radius:10px;font-weight:700;font-size:0.95rem;width:100%;cursor:pointer;box-shadow:0 4px 15px rgba(239,68,68,0.4);">
          I Understand &amp; Removed Device (हटा दिया)
        </button>
      </div>
    `;
    document.body.appendChild(modal);
    modal.querySelector("#btnDismissPhoneAlert")?.addEventListener("click", () => {
      modal.style.display = "none";
    });
  } else {
    modal.style.display = "flex";
  }

  // Dispatch custom DOM event for exam UI hooks
  document.dispatchEvent(new CustomEvent("examguard:secondary-phone-detected", {
    detail: { detected_at: new Date().toISOString() }
  }));
}

function reportPhoneDetection(confidence) {
  const details = {
    confidence,
    detected_at: new Date().toISOString(),
    detector: "MEDIAPIPE_OBJECT_DETECTOR",
    device_label: "cell phone",
  };
  // 1. Immediately display warning popup & vibrate phone
  showStudentPhoneAlertPopup();

  // 2. Transmit to Real-Time Invigilator Cockpit
  window.ExamGuardInvigilatorClient?.setViolation?.(
    AI_CHEAT_EVENTS.mobilePhone,
    details
  );
  // 3. Log to backend audit database
  window.ExamGuardTracking?.sendEvent?.(
    AI_CHEAT_EVENTS.mobilePhone,
    "Camera AI detected a mobile phone in the exam area.",
    details,
    { keepalive: true }
  );
}

function checkForMobilePhone(video, now) {
  if (!proctorState.objectDetector) return;

  let result;
  try {
    result = proctorState.objectDetector.detectForVideo(video, now);
  } catch (err) {
    return;
  }
  const phoneCategory = (result.detections || [])
    .flatMap((detection) => detection.categories || [])
    .filter((category) =>
      ["cell phone", "mobile phone", "phone"].includes(
        (category.categoryName || "").toLowerCase()
      )
    )
    .sort((a, b) => b.score - a.score)[0];

  if (phoneCategory) {
    proctorState.phonePresenceFrames += 1;
    proctorState.phoneAbsentFrames = 0;
    if (proctorState.phonePresenceFrames >= 2 && !proctorState.phoneDetectionActive) {
      proctorState.phoneDetectionActive = true;
      reportPhoneDetection(phoneCategory.score);
    }
    return;
  }

  proctorState.phonePresenceFrames = 0;
  if (proctorState.phoneDetectionActive) {
    proctorState.phoneAbsentFrames += 1;
    if (proctorState.phoneAbsentFrames >= 8) {
      proctorState.phoneDetectionActive = false;
      proctorState.phoneAbsentFrames = 0;
    }
  }
}

async function loadFaceLandmarker() {
  if (proctorState.faceLandmarker) return proctorState.faceLandmarker;

  const vision = await loadVision();
  for (const delegate of ["GPU", "CPU"]) {
    try {
      proctorState.faceLandmarker = await FaceLandmarker.createFromOptions(vision, {
        baseOptions: {
          modelAssetPath: PROCTOR_MODEL_URL,
          delegate,
        },
        runningMode: "VIDEO",
        numFaces: 4,
        minFaceDetectionConfidence: 0.4,
        minFacePresenceConfidence: 0.4,
        minTrackingConfidence: 0.4,
        outputFaceBlendshapes: true,
        outputFacialTransformationMatrixes: true,
      });
      return proctorState.faceLandmarker;
    } catch (err) {
      console.warn(`[ExamGuard AI] FaceLandmarker ${delegate} init failed, trying fallback:`, err);
    }
  }
  return null;
}

async function loadVision() {
  if (!proctorState.vision) {
    proctorState.vision = await FilesetResolver.forVisionTasks(PROCTOR_WASM_URL);
  }
  return proctorState.vision;
}

async function loadObjectDetector() {
  if (proctorState.objectDetector) return proctorState.objectDetector;

  const vision = await loadVision();
  for (const delegate of ["GPU", "CPU"]) {
    try {
      proctorState.objectDetector = await ObjectDetector.createFromOptions(vision, {
        baseOptions: {
          modelAssetPath: PHONE_DETECTOR_MODEL_URL,
          delegate,
        },
        runningMode: "VIDEO",
        scoreThreshold: 0.28,
        maxResults: 8,
      });
      return proctorState.objectDetector;
    } catch (err) {
      console.warn(`[ExamGuard AI] ObjectDetector ${delegate} init failed, trying fallback:`, err);
    }
  }
  return null;
}

function findActiveCameraVideo() {
  return document.querySelector("#cameraPreview") || document.querySelector("[data-webcam]");
}

function proctorLoop() {
  if (!proctorState.running) return;

  const video = findActiveCameraVideo();
  const landmarker = proctorState.faceLandmarker;
  const now = performance.now();
  const minFrameGapMs = 1000 / 8;

  if (
    video?.readyState >= 2 &&
    video.videoWidth > 0 &&
    now - proctorState.lastFrameAt >= minFrameGapMs
  ) {
    proctorState.lastFrameAt = now;
    checkForMobilePhone(video, now);
    if (landmarker) {
      let result;
      try {
        result = landmarker.detectForVideo(video, now);
      } catch (_) {
        result = null;
      }
      const faces = result?.faceLandmarks || [];

      if (!faces.length) {
        markViolation(AI_CHEAT_EVENTS.faceMissing, { confidence: 0.95 });
      } else if (faces.length > 1) {
        markViolation(AI_CHEAT_EVENTS.multipleFaces, {
          face_count: faces.length,
          confidence: 0.95,
        });
      } else {
        const away = lookingAwayDirection(faces[0]);
        if (away) {
          markViolation(AI_CHEAT_EVENTS.lookingAway, away);
        } else {
          proctorState.violationKey = "";
          proctorState.violationFrames = 0;
        }
      }
    }
  }

  requestAnimationFrame(proctorLoop);
}

let aiStartPromise = null;
async function startAiProctoring() {
  if (proctorState.running || window.ExamGuardTracking?.shouldBlockMobileExam?.()) {
    return;
  }
  if (aiStartPromise) return aiStartPromise;

  const video = findActiveCameraVideo();
  if (!video) return;

  aiStartPromise = (async () => {
    try {
      await Promise.allSettled([loadFaceLandmarker(), loadObjectDetector()]);
      if (!proctorState.faceLandmarker && !proctorState.objectDetector) {
        console.warn("[ExamGuard AI] Both vision models failed to initialize.");
        return;
      }
      proctorState.running = true;
      proctorLoop();
    } finally {
      aiStartPromise = null;
    }
  })();
  return aiStartPromise;
}

document.addEventListener("examguard:precheck-complete", startAiProctoring);
document.addEventListener("examguard:student-ready", () => {
  window.setTimeout(startAiProctoring, 500);
});
document.addEventListener("play", (e) => {
  if (e.target && (e.target.id === "cameraPreview" || e.target.hasAttribute?.("data-webcam"))) {
    startAiProctoring();
  }
}, true);
// Periodic watch in case webcam starts after page load
window.setInterval(() => {
  if (!proctorState.running) {
    const v = findActiveCameraVideo();
    if (v && v.readyState >= 2 && v.videoWidth > 0) {
      startAiProctoring();
    }
  }
}, 2500);

window.ExamGuardAIProctor = {
  start: startAiProctoring,
  isRunning: () => proctorState.running,
};
