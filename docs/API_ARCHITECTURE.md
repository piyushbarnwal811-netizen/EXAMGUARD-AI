# ExamGuard AI — API Architecture (Phase 0 Audit & Target Design)

## 1. Current API Surface Inventory (`backend/app/main.py`)

All active routes are mounted under `/api` (plus root `/`):

| Router / File | Prefix | Endpoints | Auth & Tenant Enforcement Audit |
| :--- | :--- | :--- | :--- |
| **Health & Assets** (`main.py`) | `/` & `/api` | `GET /`, `GET /api/health`, `GET /api/ping`, `GET /api/download/safe-browser`, `GET /api/download/seb-config` | Public. **Bug:** Download endpoints read `PROJECT_DIR / "assets"` instead of `BACKEND_DIR / "assets"`. |
| **Auth** (`auth.py`) | `/api/auth` | `POST /student-login`, `/admin-login`, `/verify-pin`, `/verify-invite`, `/coaching-candidate-onboard` | Public. No rate-limiting; `coaching-candidate-onboard` does not link `institute_id` or embed `duration_minutes` in JWT. |
| **Admin** (`admin.py`) | `/api/admin` | `/email-test`, `/import-students`, `/students`, `/students/{id}/resend-invite`, `/send-invites`, `/upload-csv`, `/generate-pins`, `/exam-history`, `/export` | Uses `require_admin`. **Gap:** Zero `institute_id` filtering on all student/export routes. |
| **Super Admin Institutes** (`admin.py`) | `/api/admin` | `GET/POST /institutes`, `PATCH /institutes/{id}/toggle`, `POST .../reset-password`, `DELETE /institutes/{id}`, `GET /current-profile` | Uses `require_super_admin` (`require_admin` for profile). Works properly; missing pagination, edit, limits, and soft-delete. |
| **MCQ Exam** (`exam.py`) | `/api/exam` | Student: `GET /questions`, `/session-status`, `/my-answers`, `POST /answers`, `/timestamp`, `GET /coaching-exam/{slug}`. Admin: `GET/POST/DELETE /admin/questions*`, `POST /admin/publish-coaching-exam`, `GET /admin/coaching-submissions`, `/admin/export-coaching-results` | Student routes use `require_student`. Admin routes use `require_admin`. **Gaps:** `published_coaching_exams` is in-memory; `coaching-exam/{slug}` is public; only `coaching-submissions` & `export-coaching-results` do fuzzy `location` filtering; `/generate-ai-mcqs` imports `google.genai` not in `requirements.txt`. |
| **Coding Contest** (`contest.py`) | `/api/contest` | `GET /status`, `/schedule`, `PUT /schedule`, `GET/PUT /problem-admin`, `/problems-admin`, `PUT /draft`, `POST /auto-submit-draft`, `/run-samples`, `/debug`, `/submit` | Schedule & problem-admin use `require_admin`; student actions use `require_student`. **Gap:** Single global `CodingContest` model (not multi-tenant); `/debug` always enabled during live contests. |
| **AI Coding Questions** (`questions.py`) | `/api/questions` | `POST /generate` | Uses `require_admin`. Not quota-limited per institute. |
| **Tracking & Geofence** (`tracking.py`) | `/api/tracking` | `GET /ip`, `POST /events`, `GET /geofence/check` | `/events` uses `require_student`; `/geofence/check` optional auth; logs IP mismatch rather than gating exam start unless configured. |
| **Proctoring** (`proctor.py`) | `/api/v1/proctor` | `POST /violation-log`, `GET /sessions/{id}/report`, `POST /violations/{id}/review`, `GET /events/stream/{exam_id}` | `/sessions/*/report` & `/violations/*/review` require admin (no tenant check). **CRITICAL:** `/violation-log` allows anonymous callers (`get_optional_subject` + `student_id=1` fallback); `/events/stream/{exam_id}` has **no auth**! |
| **Invigilator RT** (`invigilator_ws.py`) | `/api/ws` & `/api/v1/invigilator` | `WS /ws/invigilator/{exam_id}`, `GET /{exam_id}/matrix`, `POST /{exam_id}/intervene` | Invigilator WS requires admin/invigilator JWT in query; REST requires `require_admin`. **Gaps:** Candidate WS (`role=candidate`) unauthenticated; JWT in URL query; `examId="ALL"` mismatches `coaching_admin` `allowed_exams=[institute.name]`. |
| **Unused Next.js Handler** (`route.ts`) | `/api/v1/proctor` | `POST /violation-log` (TypeScript) | Leftover file in `frontend/src/app/api/...`; not executed by Vite/FastAPI. |

---

## 2. Target Versioned SaaS API Architecture (`/api/v1/...`)

Preserve existing `/api/*` routes as deprecated compatibility aliases during transition while standardizing all new multi-tenant modules under `/api/v1/`:

1. **Middleware & Dependencies Layer (`backend/app/core/`):**
   - `get_current_user` (DB-backed user + token version/revocation check)
   - `get_tenant_context` (resolves `institute_id` from validated `InstituteMembership`, verifies institute is not `SUSPENDED` or expired)
   - `require_permissions(*perms)` (granular RBAC + course/batch scope validation)
   - `rate_limit(...)` (Redis/sliding-window throttling on auth, AI, email, and upload endpoints)
2. **Modular Domain Routers:**
   - `/api/v1/auth/*` (login, refresh, logout, password reset, MFA, short-lived WS tickets)
   - `/api/v1/super-admin/*` (institutes, plans, revenue, support impersonation, global health, audit logs)
   - `/api/v1/institute/*` (branding/settings, users/teachers/invigilators, courses, subjects, batches, students, billing/Razorpay)
   - `/api/v1/question-bank/*` (multi-type questions, taxonomy filters, approvals, bulk import/export, AI assistants with quota tracking)
   - `/api/v1/exams/*` (exam CRUD, scheduling, batch/student assignment, attempts, timer, autosave, submissions, grading, publishing)
   - `/api/v1/coding/*` (isolated sandbox runner queue, test cases, drafts, submissions)
   - `/api/v1/proctor/*` & `/api/v1/invigilator/*` (authenticated student violation ingest, ticketed WS/SSE, human review, audit trail)
   - `/api/v1/analytics/*` & `/api/v1/reports/*` (KPIs, charts, PDF/Excel/CSV exports)
   - `/api/v1/notifications/*` & `/api/v1/billing/*` (webhooks with signature verification, invoices, alerts)
3. **Standard Response & Error Envelope:**
   - Paginated list format: `{ "items": [...], "total": N, "page": 1, "page_size": 25 }`.
   - Error format: `{ "detail": "...", "code": "ERROR_CODE", "request_id": "..." }` (never leaking raw stack traces/SQL errors in production).
