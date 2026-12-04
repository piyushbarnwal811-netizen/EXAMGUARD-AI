# ExamGuard AI — Security Audit Report (Phase 0)

> **Methodology:** Line-by-line review of authentication, authorization, database queries, WebSocket/SSE streams, code execution, frontend lockouts, and environment configuration. Secrets are never exposed.

---

## 1. Verified Security Controls Already Working

1. **Admin & Student RBAC on Core Admin Endpoints (`security.py`, `admin.py`, `exam.py`, `contest.py`):**
   - `require_admin` blocks anonymous (`401`) and student (`403`) access on `/admin/*`, `/contest/schedule`, `/contest/problems-admin`, `/v1/proctor/sessions/*/report`, `/v1/proctor/violations/*/review`, `/v1/invigilator/*`.
   - `require_super_admin` blocks `coaching_admin` (`403`) from `/admin/institutes*`.
2. **Post-Submission & Timer Tampering Protection (`exam.py`):**
   - `/exam/answers` verifies `session.student_id == student_id`, rejects edits once `session.end_time` is set (`403`), and enforces server-side elapsed deadline + grace (`403`).
3. **Single-Use Invite & PIN Claims (`auth.py`):**
   - `/verify-pin` uses `SELECT ... FOR UPDATE`; `/verify-invite` uses atomic conditional `UPDATE ... WHERE invite_accepted_at IS NULL` + SHA-256 hashed invite tokens.
4. **Hidden Answer Key & Hidden Test Case Protection (`question_shuffler.py`, `contest.py`):**
   - MCQ payloads strip `correct_option`; Coding payloads conceal hidden test case inputs, expected outputs, and hidden error logs.
5. **Password Hashing:**
   - Student PINs and `Institute.password_hash` use `bcrypt` via `passlib`.

---

## 2. Vulnerabilities & Security Risks Discovered (Prioritized)

### CRITICAL Severity

1. **[SEC-01] Unauthenticated Proctoring Violation Ingestion & Arbitrary Student Framing**
   - **Location:** `backend/app/api/proctor.py` lines 149 & 184 (`Depends(get_optional_subject)`, `student_id = student.id if student else 1`).
   - **Impact:** Anyone on the internet without a token can POST fake `MULTIPLE_FACES` / `FULLSCREEN_EXIT` events with `candidateId: "1"` (or any roll number/email), driving another student's server trust score below 30% and **auto-terminating their live exam** (`session.end_time = now`).
   - **Fix:** Require `Depends(require_student)` on `/v1/proctor/violation-log`, derive `student_id` & `session_id` strictly from JWT claims, and validate `institute_id`/`exam_id` ownership.

2. **[SEC-02] Unauthenticated Real-Time Examiner SSE Stream (Data & Webcam Snapshot Leak)**
   - **Location:** `backend/app/api/proctor.py` line 432 (`stream_proctor_events`).
   - **Impact:** Any anonymous user can connect to `/api/v1/proctor/events/stream/{exam_id}` and receive live candidate violation metadata and base64 camera snapshots in real time.
   - **Fix:** Require short-lived authenticated examiner ticket or `require_admin` / `require_invigilator` scoped to the authorized `institute_id` and `exam_id`.

3. **[SEC-03] Cross-Tenant Data Access Across Coaching Institutes**
   - **Location:** `backend/app/api/admin.py`, `exam.py`, `contest.py`, `proctor.py`.
   - **Impact:** A logged-in `coaching_admin` from Institute A can read/export/modify/delete Institute B's students (`/admin/students`, `/admin/export`), global MCQ questions (`/exam/admin/questions*`), coding contests (`/contest/*`), and proctor reports (`/v1/proctor/sessions/{id}/report`) via IDOR because tables and endpoints lack `institute_id` scoping.
   - **Fix:** Add `institute_id` FK to all domain tables and enforce tenant scoping in every query/mutation + object-level ownership checks.

4. **[SEC-04] Unsandboxed Host Code Execution Fallback**
   - **Location:** `backend/app/config.py:47` (`LOCAL_CODE_EXECUTION_FALLBACK=True`), `backend/app/services/coding_executor.py:252-291`.
   - **Impact:** When remote Piston API is unreachable or rejects a request, the backend compiles/runs untrusted student Python/C++/Java code directly on the API server via `subprocess` with **no memory limit, no filesystem jail, no network isolation, and access to host env vars**.
   - **Fix:** Disable unsandboxed host fallback in production; route execution to isolated sandboxed workers/containers (Docker/nsjail/Judge0/self-hosted Piston) with strict CPU, memory, PID, network, and output limits.

### HIGH Severity

5. **[SEC-05] Unauthenticated Candidate WebSocket Connection (`?role=candidate`)**
   - **Location:** `backend/app/api/invigilator_ws.py` lines 264-300.
   - **Impact:** While `role=invigilator` validates a token, `elif role == "candidate":` accepts anyone without authentication, letting attackers inject fake candidate cards, spoof trust scores, or overwrite an existing `session_id`'s `candidate_socket`!
   - **Fix:** Enforce student JWT/ticket validation for `role=candidate` and verify `session_id` + `exam_id` match token claims.

6. **[SEC-06] Long-Lived Admin JWT Exposed in WebSocket URL Query String**
   - **Location:** `frontend/src/pages/admin-live.html:938`, `backend/app/api/invigilator_ws.py:149`.
   - **Impact:** Passes full 120-minute admin bearer token in `?token=...` query string (visible in proxy/server access logs and browser history).
   - **Fix:** Implement `POST /api/v1/invigilator/ws-ticket` issuing a 30-second, single-use, exam-scoped WS ticket stored in memory/Redis.

7. **[SEC-07] Open Coaching Exam Self-Onboarding & Duration Bypass**
   - **Location:** `backend/app/api/auth.py:306`, `frontend/src/pages/mcq-exam.html`.
   - **Impact:** Unenrolled strangers knowing a coaching name can self-register (`coaching-candidate-onboard`), collide on `roll_no` across institutes, and launch exams. Also client-side `?duration=` isn't stored in JWT (`exam.py` defaults to 60 mins).
   - **Fix:** Tie exams to persisted `Exam` records with institute-controlled enrollment policy (`OPEN_WITH_CODE | INVITE_ONLY | BATCH_ASSIGNED`) and read authoritative duration from the `Exam` DB record.

8. **[SEC-08] Plaintext Secrets Risk & Verbose Global Error Leakage**
   - **Location:** `backend/app/main.py:40-49`, `backend/app/config.py:12,26`.
   - **Impact:** Global exception handler returns raw `str(exc)` in HTTP 500 JSON; `config.py` has fallback default password/secret strings if `.env` is missing; `allow_origins=["*"]` with `allow_credentials=True` violates strict CORS best practices.
   - **Fix:** Restrict `CORS_ORIGINS` explicitly, return generic error IDs in 500 responses (logging full trace server-side), enforce strong `SECRET_KEY` on startup in prod, and remove hardcoded fallback passwords.

### MEDIUM Severity

9. **[SEC-09] Missing Rate Limiting & Brute-Force Protection**
   - `/auth/admin-login`, `/auth/student-login`, `/auth/coaching-candidate-onboard`, and `/admin/email-test` lack IP/account rate limiting or lockout backoff.
10. **[SEC-10] Missing Security Headers & File Size Limits**
    - No `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options`, `Strict-Transport-Security`. File uploads (`import-students`, `upload-sheet`) read entire file into memory with no max byte-size cap.
11. **[SEC-11] Client-Side Token Persistence Mismatch (`admin-live.html` vs `main.js`)**
    - `admin-live.html:582` allows access if `localStorage.getItem("examguard_admin_token")` exists even when `sessionStorage` was cleared, inconsistent with the forced re-login rule on `admin.html`.
12. **[SEC-12] Browser Lockdown Limitation Acknowledgment**
    - Browser JS (`lockdown.js`, `mobile_lockdown.js`) cannot prevent OS-level screen recording, virtual machines, hardware HDMI capture, or system hotkeys (`Alt+Tab` / OS notifications) outside Safe Exam Browser (SEB). UI/docs must clearly state this and enforce SEB + server checks for high-stakes exams.
