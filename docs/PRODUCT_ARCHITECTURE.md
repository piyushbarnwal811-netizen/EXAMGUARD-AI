# ExamGuard AI — Product Architecture (Phase 0 Audit)

> **Audit Scope & Status:** Based on direct repository inspection completed in Phase 0. No source code was modified during this audit. All secrets/credentials are redacted.

## 1. Executive Architectural Overview

ExamGuard AI is currently structured as a **decoupled web application** with a **FastAPI (Python 3 async) backend** and a **Vite multi-page static HTML/Vanilla JS frontend** (plus unused/reference Next.js + React + Prisma artifacts left in the repository).

### Current Deployment Topology (Observed)
- **Frontend Host:** Vercel (`vercel.json`, `frontend/vercel.json`) serving compiled Vite MPA HTML/JS bundles from `frontend/dist`.
- **Backend API & WebSocket Server:** Render (`https://examguard-ai-317p.onrender.com/api`, configured as fallback in `frontend/src/js/main.js`, `frontend/src/js/invigilator_client.js`, and `frontend/src/pages/admin-live.html`). FastAPI also mounts `/frontend` locally when run directly (`backend/app/main.py`).
- **Database:** PostgreSQL (Neon Serverless Pooler configured via `DATABASE_URL` in `backend/.env` with `asyncpg` + SSL `require`) with automatic SQLite (`aiosqlite`) fallback for local/test environments (`backend/app/db/session.py`).
- **External Integrations (Observed):**
  - **AI Vision Proctoring (Client-Side):** MediaPipe Tasks Vision CDN (`@mediapipe/tasks-vision@0.10.22`) — `FaceLandmarker` + `EfficientDet-Lite0` object detector running in browser WebAssembly/WebGL.
  - **Code Execution:** Remote Piston API (`https://emkc.org/api/v2/piston/execute`) with local `subprocess` fallback (`LOCAL_CODE_EXECUTION_FALLBACK=True` in `backend/app/config.py`).
  - **Generative AI:** Google Gemini (`GEMINI_API_KEY`) used for coding question generation (`backend/app/api/questions.py`), live student code debugging (`backend/app/api/contest.py`), and MCQ generation (`backend/app/api/exam.py`).
  - **Email Delivery:** SMTP (`smtplib`) supporting Gmail SSL/STARTTLS (`backend/app/services/email_service.py`).
  - **Desktop Lockdown Wrapper:** Safe Exam Browser (SEB) `.seb` configuration & Windows installer files stored in `backend/assets/` (note: download routes in `backend/app/main.py` currently point to `PROJECT_DIR / "assets"` instead of `BACKEND_DIR / "assets"`).

---

## 2. Repository Structure & Technology Stack Verification

| Layer | Active Implementation (Verified) | Secondary / Legacy / Unwired Artifacts Observed |
| :--- | :--- | :--- |
| **Backend Framework** | FastAPI + Uvicorn (`backend/app/main.py`) | `frontend/src/app/api/v1/proctor/violation-log/route.ts` (standalone Next.js App Router mock/handler, not served by Vite) |
| **ORM & Database** | SQLAlchemy 2.0 Async + `asyncpg` / `aiosqlite` (`backend/app/db/models.py`, `session.py`) | `prisma/schema.prisma` (enterprise PostgreSQL schema blueprint, unused by FastAPI) |
| **Frontend UI** | Vite MPA HTML + CSS + Vanilla JS (`frontend/index.html`, `frontend/src/pages/*.html`, `frontend/src/js/*.js`) | `frontend/src/components/AdminReviewDashboard.jsx`, `LiveInvigilatorCockpit.jsx`, `frontend/src/hooks/useProctoringEngine.js` (React/JSX components with `@vitejs/plugin-react` installed in `package.json`, but **not imported or mounted** in any HTML entrypoint) |
| **Real-Time Transport** | FastAPI WebSocket Hub (`backend/app/api/invigilator_ws.py`) + SSE Stream (`backend/app/api/proctor.py`) | Both use **in-memory Python dictionaries** (`hub`, `EXAMINER_EVENT_QUEUES`), limiting horizontal scaling to 1 worker process |
| **Authentication** | Stateless JWT (`HS256`, `python-jose`) + `bcrypt` (`passlib`) | `sessionStorage` + `localStorage` client enforcement (`frontend/src/js/main.js`) |

---

## 3. Core Architectural Strengths (To Preserve)

1. **Client-Heavy / Server-Light AI Vision:** MediaPipe runs directly on candidate devices (`proctor_ai.js`), keeping backend CPU/bandwidth low while streaming compact JSON telemetry + <=50KB WebP proof snapshots.
2. **Deterministic Question & Option Shuffling (`question_shuffler.py`):** Uses Mulberry32 PRNG seeded per student so `correct_option` is stripped from student API payloads while mapping responses deterministically server-side.
3. **Resilient Exam Flows:**
   - MCQ exam (`mcq-exam.html`) supports `localStorage` caching + DB `/my-answers` reload recovery + server-side session time enforcement (`session-status`).
   - Coding exam (`coding.js`, `contest.py`) supports Monaco Editor, draft autosave (`CodeDraft`), visible/hidden test case isolation, and emergency auto-submit.
4. **PostgreSQL Production Driver Normalization (`session.py`):** Properly handles Neon/Render `postgres://` URLs, strips incompatible `libpq` params (`channel_binding`), enables `ssl=require`, and configures SQLAlchemy connection pooling (`pool_size=20`, `max_overflow=40`).

---

## 4. Critical Architectural Gaps for a Multi-Tenant Indian EdTech SaaS

1. **Incomplete Multi-Tenancy (Single-Tenant Core Schema):**
   - `Institute` table exists (`models.py`), and Super Admin can CRUD institutes (`admin.py`).
   - **HOWEVER**, `Student`, `Question`, `ExamSession`, `ExamLog`, `Response`, `CodingContest`, `CodingProblem`, and `CodeSubmission` have **NO `institute_id` foreign key**.
   - Tenant isolation currently exists *only* on `coaching-submissions` / `export-coaching-results` via fuzzy substring matching against `ExamSession.location` (`my_institute in coaching_label.lower()`). All `/admin/students`, `/admin/questions`, `/admin/export`, `/contest/*`, and `/v1/proctor/*` endpoints are globally shared across every coaching institute!
2. **No Persistent Exam Entity for MCQ/Coaching Tests:**
   - `published_coaching_exams` in `backend/app/api/exam.py` is an **in-memory Python dictionary**, wiped on every Render restart/deploy.
   - All coaching institutes currently share one global `questions` table (`Question`).
3. **URL-Based Self-Onboarding Security Gap:**
   - `mcq-exam.html` allows anyone with `?coaching=...&duration=...` to self-onboard via `/auth/coaching-candidate-onboard` with no institute verification or enrollment check, and `duration_minutes` from the URL is ignored server-side (JWT lacks `duration_minutes`, defaulting to 60 min).
4. **Missing SaaS Organizational Entities:**
   - No `User` / `Membership` hierarchy (only 1 login per `Institute`, no Teachers, no Invigilators, no Student accounts with passwords/history, no Courses, Subjects, Batches, Subscriptions, Payments, or Audit Logs).
5. **In-Memory Real-Time State & Unsecured Local Code Fallback:**
   - `invigilator_ws.py` and `proctor.py` rely on single-process RAM (`hub`, `EXAMINER_EVENT_QUEUES`).
   - `coding_executor.py` runs `LOCAL_CODE_EXECUTION_FALLBACK=True` via raw `subprocess` on the API server host if Piston fails—unsafe for multi-tenant commercial execution without container/sandbox isolation.
6. **Split / Conflicting Codepaths:**
   - Unused Next.js/React/Prisma files alongside active Vite MPA HTML pages.
   - Conflicting `vercel.json` (`/exam` -> `exam.html` in root vs `student-exam.html` in `frontend/`).
   - Broken asset path in `main.py` (`PROJECT_DIR / "assets"` instead of `BACKEND_DIR / "assets"`).
   - Gemini SDK mismatch in `exam.py` (`from google import genai` vs `google-generativeai` in `requirements.txt`).

---

## 5. Recommended Target SaaS Architecture (Preservation-First Evolution)

To evolve ExamGuard AI into a commercial multi-tenant SaaS **without breaking existing working exams or rewriting the stack**:

1. **Keep the Core Stack:** FastAPI + Async SQLAlchemy + PostgreSQL + Vite Frontend (gradually introducing modular UI components/shared shell while keeping existing exam engines intact).
2. **Anchor Every Resource on `institute_id` + PostgreSQL RLS:** Introduce `users`, `institute_memberships`, `courses`, `subjects`, `batches`, `exams`, `exam_assignments`, and add `institute_id` across all exam/student/question tables with backward-compatible migrations.
3. **Unify Portal Architecture:** Separate clean, role-scoped experiences for **Super Admin**, **Institute Admin**, **Teacher**, **Student**, and **Invigilator** behind verified RBAC + tenant middleware.
4. **Harden Execution & Scaling:** Isolate code execution (containerized Judge0/Piston/nsjail worker, disabling unsandboxed host execution in prod), externalize WebSocket/SSE pub-sub to Redis when scaling beyond 1 worker, and move snapshot storage metadata cleanly with retention policies.
