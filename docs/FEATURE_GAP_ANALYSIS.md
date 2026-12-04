# ExamGuard AI — Feature Gap Analysis (Current State vs Target Education SaaS)

This document maps every requirement of the target multi-tenant Indian Education SaaS against the verified reality of the current ExamGuard AI codebase.

---

## 1. Multi-Tenancy & Core Data Isolation

| Requirement | Current State | Severity | Gap Description |
| :--- | :--- | :--- | :--- |
| Strict `institute_id` isolation on all tenant records | Missing on all exam/student tables | **CRITICAL** | Only `institutes` table exists. `students`, `questions`, `responses`, `exam_sessions`, `exam_logs`, `coding_contests`, `coding_problems`, `code_submissions` lack `institute_id`. Institute A's admin sees Institute B's students and questions. |
| Persistent Exam definitions | In-memory `dict` (`published_coaching_exams`) | **CRITICAL** | Published coaching MCQ exams vanish on server restart. Coding contests support only 1 global latest contest (`_latest_contest`). |
| Unique permanent Institute IDs & Lifecycle | Partial (`Institute.id`, `code`, `is_active`) | **HIGH** | Has `id`, `code`, `is_active`, hard delete (`DELETE`). Missing `status` (`TRIAL/ACTIVE/SUSPENDED/ARCHIVED`), limits/quotas, soft delete, and controlled support impersonation with audit logs. |
| PostgreSQL Row-Level Security (RLS) | Not configured | **MEDIUM** | Application-level filtering must be paired with DB-level tenant checks / RLS policies as defense-in-depth. |

---

## 2. Role-Based Portals & Permissions

| Portal / Role | Current State | Gap Description |
| :--- | :--- | :--- |
| **Super Admin Portal** | Partial (1 tab `#tabBtnInstitutes` inside `admin.html`) | Can list/create/toggle/reset-password/delete institutes. **Missing:** dedicated portal sidebar, platform KPIs (active/suspended/MRR/ARR/live exams), user management, live platform monitoring, subscription plans, payments, usage limits, support tickets, announcements, audit logs, system health. |
| **Institute Admin Portal** | Partial (`admin.html` mixed tabs) | Has CSV student upload, PINs, emails, MCQ studio, coding contest builder, basic coaching submissions. **Missing:** Courses, Subjects, Batches, Teachers, Invigilators, Institute Branding (logo/colors), Scheduled Notifications, Billing/Subscription view, Student Profiles, Batch Transfers. |
| **Teacher / Faculty Portal** | Missing | No `teacher` role, no login, no subject/batch assignment scoping, no descriptive answer evaluation, no teacher analytics. |
| **Student Portal** | Missing (only exam-taking pages) | Students can only enter via PIN/invite/self-onboard URL straight into an exam. **Missing:** Student dashboard, assigned exams list, upcoming/completed exams, practice tests, results history, rank/leaderboard, weak topics, certificates, profile. |
| **Invigilator Portal** | Partial (`admin-live.html`) | Has live WebSocket candidate grid + Warn/Freeze/Terminate actions. **Missing:** Dedicated invigilator accounts/role creation, assigned-exam scoping, resume session button UI, escalate to admin, persistent session history, violation review workflow wired to DB (`/v1/proctor/violations/{id}/review`). |
| **Parent Portal** | Missing | Optional future module; requires parent-student verified linking. |

---

## 3. Examination, Coding & Question Bank Gaps

| Area | Current State | Gap Description |
| :--- | :--- | :--- |
| **Question Bank Taxonomy & Types** | Single flat `questions` table (4-opt MCQ) | Missing Course/Subject/Chapter/Topic/Subtopic, Difficulty, Marks/Negative Marks, Language, Approval workflow, and 12 additional question types (Multiple-correct, Numerical, Passage, Assertion-Reason, Subjective, etc.). |
| **Exam Configuration** | Hardcoded 60 min default for MCQs | Missing negative marking, section timers, randomized question pools, attempt limits, draft/published states, manual vs auto result release, enrollment authorization. |
| **Coding Sandbox Safety** | Piston + raw host `subprocess` fallback | Running arbitrary student code directly on the Render/web container via `LOCAL_CODE_EXECUTION_FALLBACK=True` without cgroups/containers allows RCE/fork bombs/disk exhaustion if Piston fails. |
| **AI Controls & Hygiene** | Unprotected/inconsistent SDKs | `exam.py` uses `google.genai` (missing from `requirements.txt`) with silent dummy IT fallback; `contest.py /debug` exposes Gemini tutor to students during live contests without an institute disable toggle; no token/cost quotas per institute. |

---

## 4. Security & Privacy Gaps Discovered in Audit

| Issue | Observed Location | Risk | Gap Description |
| :--- | :--- | :--- | :--- |
| Unauthenticated Proctoring Ingestion | `proctor.py:149,184` | **CRITICAL** | `/api/v1/proctor/violation-log` uses `get_optional_subject` and falls back to `student_id = 1`, allowing anonymous callers to forge violations and auto-terminate `student_id=1`. |
| Unauthenticated Examiner SSE Stream | `proctor.py:432` | **CRITICAL** | `/api/v1/proctor/events/stream/{exam_id}` has **no auth dependency**, leaking live student violation alerts and base64 snapshots publicly. |
| Unauthenticated Candidate WebSocket | `invigilator_ws.py:264` | **HIGH** | `?role=candidate` connects without JWT verification, allowing spoofed heartbeats/session hijacking on the cockpit. |
| Invigilator JWT in WS Query String | `admin-live.html:938`, `invigilator_ws.py:149` | **MEDIUM** | Long-lived admin JWT sent in `?token=` query URL (logged in proxies/browser history) rather than a short-lived single-use WS ticket. |
| Coaching Admin WS Exam Scope Mismatch | `auth.py:168` vs `admin-live.html:584` | **MEDIUM** | `admin-live.html` defaults `examId="ALL"`, while `coaching_admin` JWT sets `allowed_exams=[institute.name]`, causing WS 1008 rejection unless exact exam matches. |
| Broken SEB / Safe Browser Download Path | `backend/app/main.py:74,95` | **HIGH** | Looks in `PROJECT_DIR / "assets"` instead of `BACKEND_DIR / "assets"`, returning 404 for `ExamGuardSafeBrowser.exe` and fallback XML for `.seb`. |
| Unrestricted CORS & Verbose Error Handler | `backend/app/main.py:29-49` | **MEDIUM** | `allow_origins=["*"]` with `allow_credentials=True` + raw exception `str(exc)` returned in HTTP 500 JSON responses. |
| Zero Enrollment Check on Self-Onboarding | `auth.py:306` | **HIGH** | Anyone with a coaching name can mint a valid `student` JWT; `duration` from URL is ignored server-side. |
| Privacy & DPDP Compliance | Entire frontend | **HIGH** | No explicit proctoring consent checkbox/privacy policy modal, no configurable evidence retention/auto-purge job, no minor safeguards. |

---

## 5. SaaS Commercialization, Analytics & DevOps Gaps

- **Subscriptions & Payments:** Zero implementation of plans, feature/usage gating, Razorpay orders/webhooks, invoices, or billing history.
- **Analytics & Reporting:** Only raw `.xlsx` export exists. No charts, rank/percentile calculation, topic weakness, PDF scorecards, or teacher performance reports.
- **Notifications:** SMTP-only invite emails blocking request threads (`asyncio.gather` with `Semaphore(2)` in request handler). No background worker queue, no In-App/WhatsApp/SMS channels, no delivery logs.
- **Scaling & DevOps:** In-memory WebSocket hub and SSE queues break under multiple Uvicorn/Gunicorn workers. No Alembic migration scripts (schema updates rely on ad-hoc `ALTER TABLE` helpers in `session.py`), no CI/CD workflows, no automated DB backup/restore scripts, and stray `.db` / `.log` files in repo root/backend.
