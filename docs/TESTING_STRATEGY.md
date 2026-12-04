# ExamGuard AI — Testing Strategy & Baseline Verification Report (Phase 0)

## 1. Phase 0 Observed Baseline Test Results (Executed Today)

No source code was altered; existing test suites were run as-is to verify real current behavior:

### A. Frontend Tests (`npm test --prefix frontend`)
- **Command:** `npm test --prefix frontend` (`node --test tests/*.test.js`)
- **Result:** **13 / 13 PASSED** (`duration_ms 239.5673`)
- **Nature of Tests:** HTML/JS string-assertion & script-wiring smoke tests verifying DOM hooks, lockdown triggers, webcam scripts, and bilingual alert setup.

### B. Backend Tests (`python -m pytest backend/tests -p no:cacheprovider`)
- **Command:** `python -m pytest backend/tests -p no:cacheprovider`
- **Result:** **40 PASSED, 1 FAILED** (out of 41 collected items, in `138.40s`)
- **Per-File Breakdown:**
  - `backend/tests/test_audit_remediation.py`: **7 / 7 PASSED**
  - `backend/tests/test_excel_report.py`: **2 / 2 PASSED**
  - `backend/tests/test_geofence.py`: **4 / 4 PASSED**
  - `backend/tests/test_multitenant_institutes.py`: **6 / 6 PASSED**
  - `backend/tests/test_api.py`: **21 / 22 PASSED, 1 FAILED**
- **Observed Failure:**
  - `test_coaching_mcq_shuffled_options_grade_accurately_and_export` failed at `backend/tests/test_api.py:834` (`AssertionError: assert 3 == 1`) because `init_db()` pre-seeds 2 default questions (`id=1, 2`) before the test adds 1 question (`id=3`), returning 3 questions instead of 1.

### C. Current Testing Blind Spots (Unverified in Automated Suite)
- **Zero negative cross-tenant isolation tests** across students, questions, coding contests, and proctor reports (because isolation does not exist yet on those tables).
- **Zero security tests** for `/v1/proctor/violation-log` (anonymous spoofing), `/v1/proctor/events/stream/{exam_id}` (unauthenticated SSE), or `role=candidate` WebSocket spoofing.
- **Zero headless browser E2E tests** (Playwright) validating real Chrome login flows (`index.html -> login.html -> admin.html`), MediaPipe webcam, fullscreen exit, or `#btnExitExamBrowser`.
- **Zero CI-integrated PostgreSQL load tests** against real PgBouncer/Neon connection limits or Redis WebSocket fan-out.

---

## 2. Target Multi-Tier Testing Strategy

### 1. Security & Multi-Tenancy Negative Test Matrix (Mandatory in Phase 1–2)
- **Tenant Isolation:** Institute A admin token attempting `GET/POST/PUT/DELETE` on Institute B's students, exams, questions, submissions, proctor reports, or exports **MUST receive `403` or `404`**.
- **Privilege Escalation:** Student, Teacher, Invigilator, and Institute Admin tokens checked against unauthorized portals and Super Admin endpoints (`403`).
- **Pre-Check & Exam Assignment Gate:** Student from Batch A attempting to start Exam assigned only to Batch B (`403`); self-onboarding blocked on invite-only exams.
- **Proctoring & WebSocket Auth:** Anonymous violation POST (`401`), anonymous SSE (`401`), candidate WS without valid student session token (`1008`), cross-tenant WS subscription (`1008`).

### 2. Exam Integrity & Concurrency Tests (Phase 4–5)
- Concurrent `coaching-candidate-onboard` with identical `(institute_id, roll_no)` -> single session reused, zero 500s.
- Autosave + network drop + page reload recovery across both MCQ & Coding drafts.
- Server timer expiration rejecting late `/answers` & `/submit` (`403`/`409`), idempotent double-submit protection.
- Coding sandbox safety tests: infinite loop (`while True`), fork bomb / memory exhaustion, stdout flood, and ensuring hidden test case inputs/outputs never appear in student API JSON.

### 3. Billing, Webhooks & Notifications Tests (Phase 8–9)
- Razorpay HMAC signature verification (valid vs tampered webhook payload).
- Idempotent replay of identical `payment.captured` webhooks (subscription activated once, single invoice created).
- Plan limit enforcement (e.g., max students/exams) without disrupting mid-flight active exams.

### 4. Browser E2E & Load Testing (Phase 11)
- **Playwright E2E:** Desktop (`1440x900`), Tablet (`768x1024`), and Mobile (`390x844`) matrices covering Login, Exam Start, Empty/Loading/Error states, Proctor Review, and Exit Exam Browser.
- **Load Testing (k6 / Locust against real PostgreSQL + Redis):** Target 100 -> 500 -> 1,000+ concurrent exam sessions measuring p50/p95/p99 latency (<300ms for autosave), <0.1% 5xx errors, WebSocket broadcast stability, and zero lost/duplicate answers.
