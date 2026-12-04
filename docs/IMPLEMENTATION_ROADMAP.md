# ExamGuard AI — Phased Implementation Roadmap

> **Principle:** Preserve all existing working exams, proctoring, and institute logins at every step. Fix critical security and tenant-isolation gaps *before* adding new commercial SaaS modules.

---

## Phase 0: Existing Codebase Audit *(Current Phase — Completed)*
- Full repo audit, route/DB/security inspection, baseline test execution, and 10 architecture/audit documents in `docs/`.
- **Exit Gate:** User approval of Phase 0 findings & roadmap.

## Phase 1: Multi-Tenant SaaS Foundation & Critical Security Remediation
- Fix `main.py` asset paths (`BACKEND_DIR / "assets"`), unify `vercel.json` rewrites, fix `exam.py` Gemini SDK import (`google-generativeai`), and clean up/quarantine dead mock React/Next.js files cleanly.
- Close critical security gaps: authenticate `/v1/proctor/violation-log`, `/v1/proctor/events/stream/{exam_id}`, and candidate WebSocket (`role=candidate`); add single-use WS ticket endpoint; remove raw host `subprocess` code fallback in prod; enforce `SECRET_KEY` & CORS hardening.
- Set up **Alembic** migrations and add `institute_id` + proper foreign keys across `students`, `questions`, `exams` (persisting `published_coaching_exams` into DB!), `exam_sessions`, `exam_logs`, `responses`, `coding_contests`, `code_submissions` with safe backfill migration.
- Enforce backend tenant scoping on every admin/exam/proctor endpoint + optional PostgreSQL RLS policies.

## Phase 2: Authentication, RBAC & Multi-User Accounts
- Introduce `users`, `roles`, `permissions`, `institute_memberships`, and `audit_logs`.
- Migrate single `Institute` credential seamlessly into `INSTITUTE_ADMIN` user membership while preserving existing login compatibility.
- Add Login Rate Limiting, Refresh/Session Expiry, Password Reset (email token), Optional 2FA/MFA for Super Admin & Directors, and Audited Time-Limited Support Impersonation.

## Phase 3: Portal Shell & Institute / Academic / People Management
- Build unified SaaS UI shell (Left Sidebar + Top Navbar + Light/Dark mode + White-label branding variables) using shared modular components without breaking `mcq-exam.html` or `exam.html`.
- Implement **Super Admin Portal** (KPIs, Institute Lifecycle, Limits, Audit Logs, System Health).
- Implement **Institute Admin Portal**: Courses, Subjects, Batches, Teacher & Invigilator Management, enhanced Student Management (individual CRUD, batch assignment/transfer, PIN reset, profile/history).
- Build scoped **Teacher Portal** (assigned courses/batches/students only).

## Phase 4: Complete Examination Management & Advanced Question Bank
- Upgrade Question Bank: taxonomy (Course/Subject/Chapter/Topic/Difficulty/Language), Negative Marking, 10+ Question Types, Versioning, Approval Workflow, Duplicate Check.
- Upgrade Exam Engine: persisted multi-exam management, section timers, randomized question pools, attempt limits, batch/student allowlist authorization, draft/scheduled/live lifecycle, manual vs immediate result release.
- Build **Student Portal** (Dashboard, Assigned/Upcoming/Completed Exams, Practice Tests, Results).

## Phase 5: Coding Assessment Isolation & Enhancements
- Deploy containerized isolated code execution (self-hosted Piston/Judge0/Docker worker) with strict CPU, RAM, disk, and output caps; remove unsandboxed host execution in prod.
- Add per-exam AI Debugger toggle (disable during graded tests), submission history viewer, compilation/runtime error panel, and code similarity/plagiarism signals.

## Phase 6: AI Proctoring & Live Invigilator Improvements
- Build dedicated **Invigilator Portal** wired to live WebSockets (via short-lived tickets) + Redis Pub/Sub adapter for multi-worker scaling.
- Wire real **Violation Review Dashboard** (replacing unused `AdminReviewDashboard.jsx` mock) to `/v1/proctor/sessions/{id}/report` and `/violations/{id}/review`.
- Add configurable proctoring sensitivity, Resume Session / Camera Recheck commands, consent & DPDP privacy modal, and S3/R2 evidence storage with retention auto-purge.

## Phase 7: Results, Analytics, Certificates & AI Study Insights
- Build Institute, Batch, Teacher, and Student analytics dashboards with charts, rank/percentile, weak-topic detection, and PDF / Excel / CSV exports.
- Generate verifiable PDF Certificates & branded Scorecards; add quota-controlled AI explanation & quality-checker tools.

## Phase 8: Notifications & Background Automation
- Introduce async worker queue (Celery/ARQ + Redis) for bulk emails, scheduled reminders, WhatsApp Business API / SMS adapters, templates, preferences, and delivery logs.

## Phase 9: Subscription, Billing & Razorpay Monetization
- Build SaaS plans (Free Trial, Starter, Pro, Enterprise), usage metering (students/teachers/exams/AI/storage), entitlement checks, Razorpay order creation, webhook HMAC verification, idempotent invoice generation, and graceful grace-period handling.

## Phase 10: Optional Coaching Management Modules *(Feature-Flagged per Institute)*
- Modular add-ons: Admission Enquiry CRM, Fee Management & Receipts, ID Cards, Attendance, Timetable, Study Materials, Homework/Assignments, Optional Parent Portal.

## Phase 11: Security, Load & Resilience Testing
- Penetration / cross-tenant negative security test suite, 500–2,000+ concurrent user load tests on PostgreSQL + Redis WS/SSE, failover & backup-restore drills.

## Phase 12: Production Deployment, Monitoring & Pilot Launch
- Separate dev/staging/prod configs, CI/CD pipeline, error tracking (Sentry), uptime/health dashboards, rollback runbooks, and India DPDP legal/privacy policy readiness.

---

## Immediate Recommendation: What Should vs Should NOT Be Built Now
- **Build First (Phases 1–4):** Database tenant anchoring (`institute_id` + persisted `exams`), Proctoring/WS security fixes, RBAC `users` + `Teacher`/`Student`/`Invigilator` portals, Courses/Batches, and isolated Coding sandbox.
- **Do NOT Build Yet:** Optional coaching ERP modules (Fees/CRM/Timetable/Online Classes), Parent Portal, or Complex Natural Language Analytics until core multi-tenant exam security, isolation, and billing are rock-solid.
- **Cleanup Candidates (With Approval):** Remove/archive dead Next.js `route.ts`, unused `prisma/schema.prisma`, hardcoded mock React components (`AdminReviewDashboard.jsx`, `LiveInvigilatorCockpit.jsx`), and stray `.db`/`.log` artifacts in repo root/backend.
