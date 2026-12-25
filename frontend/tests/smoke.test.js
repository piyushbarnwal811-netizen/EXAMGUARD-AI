import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");

function read(relativePath) {
  return readFileSync(join(root, relativePath), "utf8");
}

test("exam page wires webcam controls and scripts", () => {
  const html = read("src/pages/exam.html");

  assert.match(html, /data-camera-panel/);
  assert.match(html, /id="cameraPreview"/);
  assert.match(html, /data-camera-start/);
  assert.match(html, /data-camera-stop/);
  assert.match(html, /src="\.\.\/js\/camera\.js"/);
  assert.match(html, /src="\.\.\/js\/tracking\.js"/);
  assert.match(html, /\.\.\/js\/proctor_ai\.js/);
  assert.match(html, /src="\.\.\/js\/precheck\.js"/);
  assert.match(html, /data-precheck-panel/);
  assert.match(html, /data-location-status/);
});

test("standalone MCQ exam starts camera AI monitoring with the exam", () => {
  const html = read("src/pages/mcq-exam.html");

  assert.match(html, /src="\.\.\/js\/proctor_ai\.js"/);
  assert.match(html, /examguard:student-ready/);
});

test("admin page exposes coding question management", () => {
  const html = read("src/pages/admin.html");
  const main = read("src/js/main.js");

  assert.match(html, /id="aiQuestionForm"/);
  assert.match(html, /id="aiTopic"/);
  assert.match(html, /id="aiDifficulty"/);
  assert.match(html, /data-ai-question-results/);
  assert.match(html, /id="codingProblemForm"/);
  assert.match(html, /data-test-cases/);
  assert.match(html, /id="starterPython"/);
  assert.match(main, /\/questions\/generate/);
  assert.match(main, /generatedQuestionToProblem/);
  assert.match(main, /\/contest\/problems-admin/);
  assert.match(main, /Exactly 2 test cases must be marked visible/);
});

test("camera script requests webcam and logs lifecycle events", () => {
  const camera = read("src/js/camera.js");

  assert.match(camera, /navigator\.mediaDevices\.getUserMedia/);
  assert.match(camera, /CAMERA_PERMISSION_REQUESTED/);
  assert.match(camera, /CAMERA_STARTED/);
  assert.match(camera, /CAMERA_STOPPED/);
  assert.match(camera, /CAMERA_PERMISSION_DENIED/);
  assert.match(camera, /ExamGuardTracking\.sendEvent/);
});

test("tracking script records mobile device usage time", () => {
  const tracking = read("src/js/tracking.js");
  const main = read("src/js/main.js");

  assert.match(tracking, /detectMobileDevice/);
  assert.match(tracking, /reportMobileDeviceUse/);
  assert.match(tracking, /MOBILE_DEVICE_DETECTED/);
  assert.match(tracking, /MOBILE_DEVICE_BLOCKED/);
  assert.match(tracking, /detected_at/);
  assert.match(tracking, /client_timezone/);
  assert.match(main, /blockMobileExam/);
});

test("camera AI proctor sends suspicious behavior events without frames", () => {
  const ai = read("src/js/proctor_ai.js");

  assert.match(ai, /FaceLandmarker/);
  assert.match(ai, /ObjectDetector/);
  assert.match(ai, /detectForVideo/);
  assert.match(ai, /FACE_MISSING/);
  assert.match(ai, /LOOKING_AWAY/);
  assert.match(ai, /MULTIPLE_FACES/);
  assert.match(ai, /MOBILE_PHONE_DETECTED/);
  assert.match(ai, /phonePresenceFrames >= 2/);
  assert.match(ai, /ExamGuardTracking\?\.sendEvent/);
});

test("lockdown script tracks fullscreen and focus violations", () => {
  const lockdown = read("src/js/lockdown.js");

  assert.match(lockdown, /visibilitychange/);
  assert.match(lockdown, /window\.addEventListener\("blur"/);
  assert.match(lockdown, /window\.addEventListener\("pagehide"/);
  assert.match(lockdown, /examActive/);
  assert.match(lockdown, /escapeLocked/);
  assert.match(lockdown, /setExamActive/);
  assert.match(lockdown, /FULLSCREEN_EXIT/);
  assert.match(lockdown, /FULLSCREEN_RESUME_FAILED/);
  assert.match(lockdown, /FOCUS_LOST/);
  assert.match(lockdown, /BLOCKED_KEY/);
  assert.match(lockdown, /ExamGuardLockdown/);
});

test("coding contest shows final marks after the exam ends", () => {
  const coding = read("src/js/coding.js");
  const css = read("src/css/style.css");

  assert.match(coding, /final_result/);
  assert.match(coding, /Final Marks/);
  assert.match(coding, /latestFinalResult/);
  assert.match(coding, /setExamActive/);
  assert.match(css, /final-score-card/);
  assert.match(css, /score-value/);
});

test("precheck gates the contest on system camera location and fullscreen", () => {
  const precheck = read("src/js/precheck.js");
  const coding = read("src/js/coding.js");

  assert.match(precheck, /checkSystemCompatibility/);
  assert.match(precheck, /ExamGuardCamera.*start/);
  assert.match(precheck, /sendLocation/);
  assert.match(precheck, /ExamGuardLockdown.*start/);
  assert.match(coding, /examguard:precheck-complete/);
  assert.match(coding, /showPrecheckRequired/);
});

test("email exam links route to the one-time student exam flow", () => {
  const vercel = read("vercel.json");
  const exam = read("src/pages/student-exam.html");
  const main = read("src/js/main.js");

  assert.match(vercel, /"source": "\/exam", "destination": "\/src\/pages\/student-exam\.html"/);
  assert.match(exam, /ExamGuardExamEnvironmentReady = isSEB\(\)/);
  assert.match(exam, /ExamGuardBrowser\/1\.0/);
  assert.match(exam, /examguard:\/\/open\?url=/);
  assert.match(exam, /https:\/\/github\.com\/piyushbarnwal811-netizen\/EXAMGUARD-AI\/releases\/download\/v1\.0\.0\/ExamGuard\.Browser\.exe/);
  assert.match(main, /postJson\("\/auth\/verify-invite", \{\s*token: inviteToken/s);
});

test("100-student deployment builds live cockpit and routes MCQ telemetry & shuffled options cleanly", () => {
  const viteConfig = read("vite.config.js");
  const mcqHtml = read("src/pages/mcq-exam.html");
  const invigilatorClient = read("src/js/invigilator_client.js");
  const adminLive = read("src/pages/admin-live.html");

  assert.match(viteConfig, /src\/pages\/admin-live\.html/);
  assert.match(mcqHtml, /window\.EXAMGUARD_API_BASE[\s\S]*src="\.\.\/js\/tracking\.js"/);
  assert.match(mcqHtml, /option_ids/);
  assert.match(invigilatorClient, /resolveWsBaseUrl/);
  assert.match(invigilatorClient, /reconnectWithIdentity/);
  assert.match(adminLive, /resolveWsBase/);
  assert.match(adminLive, /scheduleRenderMatrix/);
});

test("mcq-exam implements robust answer persistence, reload recovery, and server-side timer validation", () => {
  const mcqHtml = read("src/pages/mcq-exam.html");

  assert.match(mcqHtml, /saveLocalAnswers/);
  assert.match(mcqHtml, /restoreAndSyncAnswers/);
  assert.match(mcqHtml, /exam\/my-answers/);
  assert.match(mcqHtml, /exam\/session-status/);
  assert.match(mcqHtml, /showCompletedReceipt/);
  assert.match(mcqHtml, /checkExistingSession/);
});

test("proctor_ai triggers bilingual student alert popup and haptic feedback on secondary phone detection", () => {
  const proctorAi = read("src/js/proctor_ai.js");

  assert.match(proctorAi, /showStudentPhoneAlertPopup/);
  assert.match(proctorAi, /examguardPhoneAlertModal/);
  assert.match(proctorAi, /Secondary Mobile Phone Detected/);
  assert.match(proctorAi, /navigator\.vibrate/);
  assert.match(proctorAi, /examguard:secondary-phone-detected/);
});

test("six role-based portals and routing helpers are wired and built", () => {
  const viteConfig = read("vite.config.js");
  const main = read("src/js/main.js");
  const precheck = read("src/js/precheck.js");
  const superAdmin = read("src/pages/super-admin.html");
  const teacher = read("src/pages/teacher.html");
  const invigilator = read("src/pages/invigilator.html");
  const parent = read("src/pages/parent.html");
  const studentDash = read("src/pages/student-dashboard.html");
  const portalShell = read("src/js/portal_shell.js");

  assert.match(viteConfig, /super-admin\.html/);
  assert.match(viteConfig, /teacher\.html/);
  assert.match(viteConfig, /invigilator\.html/);
  assert.match(viteConfig, /parent\.html/);
  assert.match(main, /super-admin\.html/);
  assert.match(main, /MFA_REQUIRED/);
  assert.match(precheck, /examguard_proctor_config/);
  assert.match(superAdmin, /super_admin\.js/);
  assert.match(teacher, /teacher\.js/);
  assert.match(invigilator, /invigilator_portal\.js/);
  assert.match(parent, /parent\.js/);
  assert.match(studentDash, /student_portal\.js/);
  assert.match(portalShell, /ExamGuardPortal/);
});

test("strict safe browser and mobile block options are wired across builders and runners", () => {
  const adminHtml = read("src/pages/admin.html");
  const teacherHtml = read("src/pages/teacher.html");
  const tracking = read("src/js/tracking.js");
  const studentPortal = read("src/js/student_portal.js");
  const mcqHtml = read("src/pages/mcq-exam.html");
  const examHtml = read("src/pages/exam.html");

  assert.match(adminHtml, /strict_safe_browser/);
  assert.match(adminHtml, /block_mobile/);
  assert.match(adminHtml, /pubStrictSeb/);
  assert.match(adminHtml, /pubBlockMobile/);
  assert.match(adminHtml, /pubModeNormalBtn/);
  assert.match(adminHtml, /pubModeStrictBtn/);
  assert.match(adminHtml, /sendInvitesStrictMode/);
  assert.match(teacherHtml, /strict_safe_browser/);
  assert.match(teacherHtml, /block_mobile/);
  assert.match(teacherHtml, /tPresetStrictBtn/);
  assert.match(tracking, /cfg\.block_mobile === true/);
  assert.match(studentPortal, /strict_safe_browser/);
  assert.match(studentPortal, /block_mobile/);
  assert.match(mcqHtml, /showStrictSebBlockingOverlay/);
  assert.match(mcqHtml, /strict_mode/);
  assert.match(mcqHtml, /safeexambrowser\.org\/download_en\.html/);
  assert.match(mcqHtml, /cameraRetryBadge/);
  assert.match(examHtml, /strictSebRequired/);
  assert.match(examHtml, /gateLaunchOfficialSeb/);
  const studentExamHtml = read("src/pages/student-exam.html");
  assert.match(studentExamHtml, /strictModeRequired/);
  assert.match(studentExamHtml, /launchOfficialSEB/);
  assert.match(studentExamHtml, /data-question-list/);
  assert.match(studentPortal, /ExamConfig|safeexambrowser\.org/);
});

test("platform rating prompt for owners/teachers and public ratings view are wired", () => {
  const portalShell = read("src/js/portal_shell.js");
  const mainJs = read("src/js/main.js");
  const loginHtml = read("src/pages/login.html");
  const indexHtml = read("index.html");

  assert.match(portalShell, /\/ratings\/public/);
  assert.match(portalShell, /\/ratings\/me/);
  assert.match(portalShell, /egRatePlatformModal/);
  assert.match(portalShell, /egPublicReviewsModal/);
  assert.match(mainJs, /checkAndPromptRating/);
  assert.match(loginHtml, /publicRatingsShowcase/);
  assert.match(indexHtml, /publicRatingsShowcase/);
});

test("manual test credit management UIs are wired for super admin and coaching admin", () => {
  const superAdminHtml = read("src/pages/super-admin.html");
  const superAdminJs = read("src/js/super_admin.js");
  const adminHtml = read("src/pages/admin.html");
  const adminExtJs = read("src/js/admin_institute_ext.js");

  assert.match(superAdminHtml, /sec-credits/);
  assert.match(superAdminHtml, /saManageCreditsModal/);
  assert.match(superAdminHtml, /data-quick-add-credits="100"/);
  assert.match(superAdminHtml, /data-quick-add-credits="350"/);
  assert.match(superAdminHtml, /data-quick-add-credits="750"/);
  assert.match(superAdminJs, /\/super-admin\/coaching-usage/);
  assert.match(superAdminJs, /\/credits/);
  assert.match(adminHtml, /instCreditUsageBannerCard/);
  assert.match(adminExtJs, /\/admin\/usage/);
  assert.match(adminExtJs, /renderCreditUsageWidget/);
});

test("anti-screenshot guard, AI proctor CPU fallback, blob download delay, and institute registration are wired", () => {
  const screenshotGuard = read("src/js/screenshot_guard.js");
  const proctorAi = read("src/js/proctor_ai.js");
  const invigilatorClient = read("src/js/invigilator_client.js");
  const mobileLockdown = read("src/js/mobile_lockdown.js");
  const mainJs = read("src/js/main.js");
  const loginHtml = read("src/pages/login.html");
  const superAdminJs = read("src/js/super_admin.js");
  const mcqHtml = read("src/pages/mcq-exam.html");
  const examHtml = read("src/pages/exam.html");
  const adminLive = read("src/pages/admin-live.html");

  assert.match(screenshotGuard, /egPrivacyVeil/);
  assert.match(screenshotGuard, /SCREENSHOT_ATTEMPT/);
  assert.match(screenshotGuard, /getDisplayMedia/);
  assert.match(screenshotGuard, /touches\.length >= 3/);
  assert.match(mcqHtml, /screenshot_guard\.js/);
  assert.match(examHtml, /screenshot_guard\.js/);
  assert.match(proctorAi, /for \(const delegate of \["GPU", "CPU"\]\)/);
  assert.match(proctorAi, /Promise\.allSettled/);
  assert.match(invigilatorClient, /SCREENSHOT_ATTEMPT/);
  assert.match(invigilatorClient, /sendHeartbeat\(\)/);
  assert.match(mobileLockdown, /ExamGuardInvigilatorClient/);
  assert.match(mainJs, /setTimeout\([\s\S]*URL\.revokeObjectURL/);
  assert.doesNotMatch(loginHtml, /id="register-institute-form"/);
  assert.match(read("src/pages/super-admin.html"), /id="saCreateInstForm"/);
  assert.match(superAdminJs, /P\.showToast\(err\.message/);
  assert.match(adminLive, /\/v1\/invigilator\/\$\{encodeURIComponent\(examId\)\}\/matrix/);
  assert.match(mcqHtml, /maxAttemptQuestions/);
  assert.match(mcqHtml, /clearSingleAnswer/);
  assert.match(mcqHtml, /\/exam\/answers\/batch/);
  assert.match(mcqHtml, /examguard_completed_/);
  assert.match(mcqHtml, /Instant Exam Result/);
  assert.match(mcqHtml, /endData\.result/);
  assert.match(mcqHtml, /btnToggleResultBreakdown/);
  assert.match(mcqHtml, /question_breakdown/);
  assert.match(mcqHtml, /btnPrintResultCard/);
  assert.match(mcqHtml, /examguard_token_exam_id/);
  assert.match(mcqHtml, /data\.exam_slug/);
  assert.match(mcqHtml, /examScheduleGateBanner/);
  assert.match(mcqHtml, /syncExamScheduleGate/);
  const adminHtml = read("src/pages/admin.html");
  assert.match(adminHtml, /pubStartsAt/);
  assert.match(adminHtml, /pubEndsAt/);
  assert.match(mainJs, /starts_at:\s*startsAtIso/);
  assert.match(mainJs, /coachingSubmissionExamFilter/);
  assert.match(invigilatorClient, /AUTO_WARNING_MESSAGES/);
  assert.match(invigilatorClient, /triggerAutoWarning/);
  assert.match(adminLive, /btnAutoWarnToggle/);
  assert.match(adminLive, /maybeAutoWarnCandidate/);
  const styleCss = read("src/css/style.css");
  assert.match(styleCss, /\.mobile-lock-fullscreen-guard\[hidden\]/);
});

test("shared coaching student email login, self-set password, and unified student dashboard are wired", () => {
  const loginHtml = read("src/pages/login.html");
  const mainJs = read("src/js/main.js");
  const studentDash = read("src/pages/student-dashboard.html");
  const studentPortal = read("src/js/student_portal.js");
  const adminExtJs = read("src/js/admin_institute_ext.js");

  assert.match(loginHtml, /student-pw-login-form/);
  assert.match(loginHtml, /student-pw-register-form/);
  assert.match(loginHtml, /stuLoginCoachingPicker/);
  assert.match(mainJs, /\/auth\/coaching-student-emails/);
  assert.match(mainJs, /\/auth\/student-password-login/);
  assert.match(mainJs, /\/auth\/student-register-password/);
  assert.match(studentDash, /stuResultDetailModal/);
  assert.match(studentDash, /studentOverviewResults/);
  assert.match(studentDash, /studentOverviewPast/);
  assert.match(studentPortal, /isExamTimeExpired/);
  assert.match(studentPortal, /exams_past/);
  assert.match(studentPortal, /openResultDetailModal/);
  assert.match(studentPortal, /q\.question \|\| q\.question_text/);
  assert.match(mainJs, /renderInlineMcqInstantResultCard/);
  assert.match(read("src/js/coding.js"), /Final Marks \(Instant Result\)/);
  assert.match(read("src/pages/mcq-exam.html"), /btnRetryFetchScore/);
  assert.match(read("src/pages/mcq-exam.html"), /requestSingleCameraStream/);
  assert.match(read("src/js/mobile_lockdown.js"), /ExamGuardCameraPromptActive/);
  assert.match(read("src/js/invigilator_client.js"), /\/v1\/invigilator\/heartbeat/);
  assert.match(read("src/js/invigilator_client.js"), /lockTerminatedScreen/);
  assert.match(read("src/js/invigilator_client.js"), /examguard_lock_/);
  assert.match(read("src/pages/mcq-exam.html"), /getPersistentDeviceId/);
  assert.match(read("src/pages/mcq-exam.html"), /applyPersistentExamLockOverlay/);
  assert.match(read("src/pages/admin-live.html"), /mergeCandidateState/);
  assert.match(read("src/pages/admin-live.html"), /cockpitExamChooserModal/);
  assert.match(read("src/pages/admin-live.html"), /\/v1\/invigilator\/exams/);
  assert.match(read("src/pages/admin-live.html"), /selectCockpitExam/);
  assert.match(adminExtJs, /shared_student_email/);
  assert.match(mainJs, /Q\$\{idx \+ 1\}\./);
  assert.match(read("src/pages/admin-live.html"), /isCandidateAllowedInCockpit/);
  assert.match(read("src/pages/exam.html"), /value="c"/);
  assert.match(read("src/pages/exam.html"), /value="javascript"/);
  assert.match(read("src/pages/admin.html"), /id="enableC"/);
  assert.match(read("src/pages/admin.html"), /id="enableJavascript"/);
  assert.match(mainJs, /starter_code_c/);
  assert.match(mainJs, /starter_code_javascript/);
});

