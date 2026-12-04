# ExamGuard AI — Feature Inventory & Verification Classification (Phase 0)

Every existing feature observed in the repository is classified strictly using the required taxonomy:
- **EXISTING AND VERIFIED**: Code exists, end-to-end flow inspected, and covered by passing automated tests (or directly verified runtime logic).
- **EXISTING BUT NEEDS TESTING**: Code exists in repository, but lacks automated verification, relies on external APIs/hardware not run in this audit, or has fragile edge cases.
- **PARTIALLY IMPLEMENTED**: Scaffolded or works only for single-tenant/demo cases; missing persistence, tenant isolation, or full workflow completion.
- **MISSING**: Requested SaaS capability does not exist in the codebase.
- **NOT RECOMMENDED**: Present in repo but architectural anti-pattern or dead/legacy code that should not be shipped as-is.

---

## 1. Authentication, Accounts & Multi-Tenancy

| Feature | Location | Classification | Audit Notes |
| :--- | :--- | :--- | :--- |
| Student Roll No + 6-digit PIN Login (`/auth/student-login`, `/verify-pin`) | `backend/app/api/auth.py` | **EXISTING AND VERIFIED** | Verified with bcrypt hash + `with_for_update()` single-use PIN consumption (`test_api.py`). |
| One-Time Email Invite Token Verification (`/auth/verify-invite`) | `backend/app/api/auth.py`, `invite_service.py` | **EXISTING AND VERIFIED** | Atomic SQL `UPDATE ... WHERE invite_accepted_at IS NULL` prevents race reuse (`test_api.py`, `test_audit_remediation.py`). |
| Super Admin & Institute Admin Login (`/auth/admin-login`) | `backend/app/api/auth.py` | **EXISTING AND VERIFIED** | Supports email or username; bcrypt + constant-time fallback (`test_multitenant_institutes.py`). |
| Super Admin Institute CRUD (`/admin/institutes*`) | `backend/app/api/admin.py`, `models.py` | **EXISTING AND VERIFIED** | Create, list, toggle active, reset password, delete tested (`6/6` tests passing). |
| Coaching Candidate Self-Onboarding (`/coaching-candidate-onboard`) | `backend/app/api/auth.py`, `mcq-exam.html` | **PARTIALLY IMPLEMENTED** | Handles duplicate roll_no race + duplicate submission lock, **but** no `institute_id` linkage, no enrollment validation, and `duration` URL param is not stored/enforced in JWT. |
| Session-Enforced Frontend Admin Login (`sessionStorage`) | `frontend/index.html`, `login.html`, `admin.html`, `main.js` | **EXISTING BUT NEEDS TESTING** | Recently updated; built cleanly (`vite build`), needs live E2E browser verification. |
| Multi-Tenant Data Isolation (`institute_id` scoping) | `backend/app/api/*.py`, `models.py` | **PARTIALLY IMPLEMENTED** | Only `coaching-submissions` and `export-coaching-results` filter by `ExamSession.location` substring. Students, MCQs, Contests, Proctor Reports, and CSV Imports have **zero** tenant isolation. |
| Teacher / Invigilator / Parent Accounts & Multi-User Institute Memberships | — | **MISSING** | Only a single `Institute` login credential exists per coaching; no `users` or `memberships` table in active SQLAlchemy schema. |
| Password Reset / Account Recovery / Login Rate Limiting / MFA | — | **MISSING** | No forgot-password endpoint, no brute-force rate limiter, no token revocation/refresh, no MFA. |

---

## 2. Student Management & Email Invitations

| Feature | Location | Classification | Audit Notes |
| :--- | :--- | :--- | :--- |
| Excel/CSV Bulk Student Import (`/admin/import-students`, `/upload-csv`) | `backend/app/api/admin.py`, `student_import_service.py` | **EXISTING AND VERIFIED** | Flexible column aliasing (CSV/XLSX/XLS/XLSM), duplicate check, upsert (`test_api.py`). Lacks `institute_id` scoping. |
| Secure PIN Generation (`/admin/generate-pins`) | `backend/app/api/admin.py` | **EXISTING AND VERIFIED** | Generates 6-char alphanumeric PINs and stores bcrypt hashes. Global across all students (not tenant-scoped). |
| Bulk & Individual SMTP Invite Dispatch (`/send-invites`, `/resend-invite`, `/email-test`) | `backend/app/api/admin.py`, `email_service.py` | **EXISTING BUT NEEDS TESTING** | Includes SSL/STARTTLS retry fallback and `send_smtp_batch`; live SMTP delivery depends on Gmail App Password/rate limits and runs synchronously inside request (`Semaphore(2)`). |
| Student Directory Search, Filter & Status View | `frontend/src/pages/admin.html`, `main.js` | **EXISTING BUT NEEDS TESTING** | Renders global students without institute filtering or pagination. |
| Individual Add/Edit Student, Batch Transfer, Deactivate Student, Student Portal Profile | — | **MISSING** | Cannot add single student via UI, assign batches, or view student-side dashboard. |

---

## 3. MCQ Examination & Question Bank

| Feature | Location | Classification | Audit Notes |
| :--- | :--- | :--- | :--- |
| Individual & Bulk MCQ CRUD (`/exam/admin/questions*`, Excel/CSV upload & sample template) | `backend/app/api/exam.py` | **EXISTING AND VERIFIED** | Supports `.xlsx/.xls/.csv`, smart answer parsing (`A-D`, `1-4`, option text match), template download (`test_api.py`). Not tenant-scoped or exam-scoped. |
| Deterministic Question & Option Shuffling (`question_shuffler.py`) | `backend/app/services/question_shuffler.py`, `exam.py` | **EXISTING AND VERIFIED** | Mulberry32 PRNG strips `correct_option` from `/exam/questions`. |
| Server-Side Exam Timer & Session Lock (`/exam/session-status`, `/timestamp`) | `backend/app/api/exam.py` | **EXISTING AND VERIFIED** | Rejects answers after `end_time` or timer expiry + grace (`test_audit_remediation.py`). |
| Answer Autosave & Refresh Recovery (`/exam/answers`, `/exam/my-answers`) | `backend/app/api/exam.py`, `mcq-exam.html` | **EXISTING AND VERIFIED** | `UniqueConstraint(student_id, question_id)` prevents duplicates; `localStorage` + DB recovery works (`test_audit_remediation.py`). |
| AI MCQ Generator (`/exam/admin/questions/generate-ai-mcqs`) | `backend/app/api/exam.py` | **PARTIALLY IMPLEMENTED** | Uses `from google import genai` (not in `requirements.txt` which only installs `google-generativeai`), silently falls back to hardcoded generic IT templates on failure without telling the admin it used fallback templates! |
| Coaching Exam Link Publishing (`/admin/publish-coaching-exam`, `/coaching-exam/{slug}`) | `backend/app/api/exam.py` | **PARTIALLY IMPLEMENTED** | Generates URL & WhatsApp share text, **but stores exam metadata in an in-memory `dict` (`published_coaching_exams`)** which vanishes on restart. |
| Student Exam Exit Button (`#btnExitExamBrowser`) | `frontend/src/pages/mcq-exam.html` | **EXISTING BUT NEEDS TESTING** | Releases fullscreen, `onbeforeunload`, mobile lockdown, tries `seb://quit` & `window.close()`, falls back to `../../index.html`. Built cleanly; needs browser E2E check. |
| Negative Marking, Section Timers, Multiple Question Types, Question Taxonomy (Course/Subject/Chapter/Topic), Approval Workflow | — | **MISSING** | Only 4-option single-correct MCQ (`option_a`–`option_d`) exists globally. |

---

## 4. Coding Assessment Engine

| Feature | Location | Classification | Audit Notes |
| :--- | :--- | :--- | :--- |
| Contest Schedule Gate (`/contest/status`, `/contest/schedule`) | `backend/app/api/contest.py` | **EXISTING AND VERIFIED** | `LOCKED` / `ACTIVE` / `ENDED` server-time gating (`test_api.py`). Global single contest model (not multi-tenant). |
| Multi-Problem Coding Management (`/contest/problems-admin`, `coding.js`) | `backend/app/api/contest.py` | **EXISTING AND VERIFIED** | Python, C++, Java starter code + 10 test cases (2 visible, 8 hidden enforced on submit). |
| Code Draft Autosave & Emergency Auto-Submit (`/contest/draft`, `/auto-submit-draft`) | `backend/app/api/contest.py`, `coding.js` | **EXISTING AND VERIFIED** | Upsert draft with `with_for_update()` locking. |
| Visible Sample Run & Full Hidden Case Submission (`/run-samples`, `/submit`) | `backend/app/api/contest.py`, `coding_executor.py` | **EXISTING AND VERIFIED** | Hides hidden test inputs/outputs/error logs from student payload (`test_api.py`). |
| AI Coding Question Generator (`/api/questions/generate`) | `backend/app/api/questions.py` | **EXISTING BUT NEEDS TESTING** | Uses `google.generativeai` with strict JSON validation (10 test cases, 2 visible) + deterministic local fallback. |
| AI Code Debugger (`/contest/debug`) | `backend/app/api/contest.py` | **EXISTING BUT NEEDS TESTING** | Calls Gemini for tutor hints during coding exam; lacks admin per-exam disable toggle! |
| Remote Piston + Local Subprocess Execution (`coding_executor.py`) | `backend/app/services/coding_executor.py` | **PARTIALLY IMPLEMENTED** | **Security concern:** `LOCAL_CODE_EXECUTION_FALLBACK=True` runs untrusted student code directly on the backend host OS via `asyncio.create_subprocess_exec` with no memory limit (`ulimit` / cgroups / Docker), and executes on Windows/Linux host directly! |
| Coding Plagiarism / Similarity Detection | — | **MISSING** | Not implemented. |

---

## 5. AI Proctoring, Lockdown & Live Invigilator Cockpit

| Feature | Location | Classification | Audit Notes |
| :--- | :--- | :--- | :--- |
| MediaPipe FaceLandmarker + Phone Object Detector (`proctor_ai.js`) | `frontend/src/js/proctor_ai.js` | **EXISTING BUT NEEDS TESTING** | Detects `FACE_MISSING`, `LOOKING_AWAY`, `MULTIPLE_FACES`, `MOBILE_PHONE_DETECTED` in browser; loads models from external CDNs. Also duplicate React hook exists (`useProctoringEngine.js`). |
| Desktop Fullscreen Lockdown & SEB Integration (`lockdown.js`, `student-exam.html`, `exam.html`) | `frontend/src/js/lockdown.js`, `backend/app/main.py` | **PARTIALLY IMPLEMENTED** | Fullscreen/visibility/clipboard/key monitoring work in JS (`smoke.test.js`), **but** `/api/download/safe-browser` and `/api/download/seb-config` fail to locate files because `main.py` resolves `PROJECT_DIR / "assets"` instead of `BACKEND_DIR / "assets"`. |
| Mobile Screen Lockdown (`mobile_lockdown.js`) | `frontend/src/js/mobile_lockdown.js` | **EXISTING BUT NEEDS TESTING** | Back-button trap, WakeLock API, orientation lock, visibility blur logging. |
| IP Geofencing & Geo/Device Telemetry (`tracking.py`, `tracking.js`, `geofence.py`) | `backend/app/api/tracking.py`, `core/geofence.py` | **EXISTING AND VERIFIED** | Supports CIDR IP checks + `X-Forwarded-For` (`test_geofence.py`). Note: currently logs `IP_MISMATCH` rather than blocking unauthorized IPs unless enforced per exam. |
| Violation Logging & Server-Side Trust Score (`/v1/proctor/violation-log`) | `backend/app/api/proctor.py` | **PARTIALLY IMPLEMENTED** | Server recalculates Trust Score & auto-terminates (`<=30%` or `>=3` fullscreen exits), **but uses `get_optional_subject` (allows unauthenticated POSTs!) and defaults missing students to `student_id = 1`!** |
| Proctor Session Report & False-Positive Review (`/v1/proctor/sessions/{id}/report`, `/violations/{id}/review`) | `backend/app/api/proctor.py` | **PARTIALLY IMPLEMENTED** | Backend endpoints work & are admin-protected, **but frontend React `AdminReviewDashboard.jsx` is unused/seeded with mock Alex Rivera data and not wired into `admin.html`!** |
| Real-Time Examiner SSE Stream (`/v1/proctor/events/stream/{exam_id}`) | `backend/app/api/proctor.py` | **PARTIALLY IMPLEMENTED** | In-memory queue only; **lacks authentication dependency (`require_admin`)!** |
| Live Invigilator WebSocket Cockpit (`admin-live.html`, `invigilator_ws.py`, `invigilator_client.js`) | `backend/app/api/invigilator_ws.py`, `admin-live.html` | **PARTIALLY IMPLEMENTED** | Auth added for `role=invigilator` (`test_audit_remediation.py`), **but**: (1) `role=candidate` WS is unauthenticated (`invigilator_ws.py:264`), (2) passes long-lived admin JWT in WS query string instead of short-lived ticket, (3) `allowed_exams` check rejects `examId="ALL"` for coaching admins (`[institute.name]` vs `"ALL"`), (4) in-memory hub only, (5) `admin-live.html` can bypass `sessionStorage` if `examguard_admin_token` remains in `localStorage`. |
| Unused React / Next.js Components (`AdminReviewDashboard.jsx`, `LiveInvigilatorCockpit.jsx`, `route.ts`, `prisma/schema.prisma`) | `frontend/src/components/`, `app/api/`, `prisma/` | **NOT RECOMMENDED** | Dead/duplicate implementations containing mock student names (`Alex Rivera`, `SEED_CANDIDATES`) and disconnected Next.js routes; must not be exposed as-is—either cleanly integrate into active frontend or archive/remove with approval. |

---

## 6. Results, Reports & SaaS Management Modules

| Feature | Location | Classification | Audit Notes |
| :--- | :--- | :--- | :--- |
| Excel Integrity & Result Exports (`/admin/export`, `/admin/export-coaching-results`) | `backend/app/api/admin.py`, `exam.py` | **EXISTING AND VERIFIED** | Generates `.xlsx` with violation counts, scores, timestamps (`test_excel_report.py`). `/admin/export` lacks tenant filtering. |
| Coaching Submission List (`/exam/admin/coaching-submissions`) | `backend/app/api/exam.py` | **PARTIALLY IMPLEMENTED** | Filters by substring on `ExamSession.location`; marks students `Completed` if `answered > 0` even before submit; fetches all students/responses into Python memory. |
| Analytics Charts, PDF Reports, Certificates, Weak-Topic Insights | — | **MISSING** | No PDF generation, no charts, no batch/subject/topic analytics, no certificates. |
| Courses, Subjects, Batches, Unified Notifications (In-App/WhatsApp/SMS), Subscriptions, Razorpay Billing, Invoices, Audit Logs, Legal/Privacy Consent | — | **MISSING** | Not present in current codebase (WhatsApp is only a manual `api.whatsapp.com/send` share link). |
