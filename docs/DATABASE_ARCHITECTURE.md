# ExamGuard AI — Database Architecture (Phase 0 Audit & Target Multi-Tenant Schema)

## 1. Current Active Schema Audit (`backend/app/db/models.py` & `session.py`)

### Active Connection Architecture
- **Production Engine:** PostgreSQL via `postgresql+asyncpg://` (`DATABASE_URL` in `backend/.env`), Neon Serverless Pooler with `ssl="require"`, `pool_pre_ping=True`, `pool_size=20`, `max_overflow=40`, `pool_timeout=30`.
- **Dev/Test Fallback:** SQLite via `sqlite+aiosqlite:///./examguard_prod.db` with `connect_args={"check_same_thread": False}`.
- **Migration Mechanism:** Currently relies on `Base.metadata.create_all` + imperative `ALTER TABLE` helpers in `session.py` (`_ensure_student_invite_columns`, `_ensure_exam_log_session_column`, `_ensure_coding_problem_language_column`). **No Alembic versioning exists.**
- **Unused Blueprint Found:** `prisma/schema.prisma` defines a parallel UUID-based PostgreSQL schema (`users`, `exams`, `candidate_sessions`, `violation_logs`, `audit_logs`) that is **not connected** to FastAPI.

### Existing SQLAlchemy Tables (9 Tables)

| Table | Primary Key | Existing Constraints & Indexes | Multi-Tenant Readiness Gap |
| :--- | :--- | :--- | :--- |
| `institutes` | `id` (Int) | Unique `name`, `code`, `username` | Lacks `status`, `plan_id`, branding JSON, limits, `deleted_at`. |
| `students` | `id` (Int) | Unique `roll_no`, `email`, `invite_token_hash` | **No `institute_id`!** Global uniqueness of `roll_no`/`email` prevents same student/roll number existing in two different coachings! |
| `exam_sessions` | `id` (Int) | FK `student_id -> students.id` | **No `institute_id`, no `exam_id`!** Stores coaching name loosely in `location` text column! |
| `exam_logs` | `id` (Int) | FK `student_id`, `session_id`; indexes on `(student_id, event_type, timestamp)` | **No `institute_id`!** Also embeds up to 75KB Base64 snapshots inside `details` text column (bloats PostgreSQL table). |
| `questions` | `id` (Int) | PK `id` | **No `institute_id`, no `exam_id`!** Global shared pool with only 4 string options (`option_a..d`) and `correct_option`. |
| `responses` | `id` (Int) | FK `student_id`, `question_id`; `UniqueConstraint(student_id, question_id)` | **No `session_id` or `exam_id`!** A student cannot take a second MCQ exam cleanly without overwriting old responses! |
| `coding_contests` | `id` (Int) | Indexed `start_time`, `end_time` | **No `institute_id`!** System assumes 1 global latest contest (`order_by(id.desc()).limit(1)`). |
| `coding_problems` | `id` (Int) | FK `contest_id`; `UniqueConstraint(contest_id, order_index)` | Tied to global `coding_contests`; no `institute_id` or question bank link. |
| `coding_test_cases` | `id` (Int) | FK `problem_id`; `UniqueConstraint(problem_id, sort_order)` | Sound structure; needs `institute_id` inheritance via problem/exam. |
| `code_submissions` | `id` (Int) | FK `student_id`, `contest_id`, `problem_id` | Sound structure; lacks `session_id` / `institute_id`. |
| `code_drafts` | `id` (Int) | `UniqueConstraint(student_id, contest_id, problem_id)` | Sound structure. |

---

## 2. Target Relational Multi-Tenant SaaS Schema Design

### Core Design Principles
1. **Tenant Isolation Anchor:** Every domain table carries `institute_id` (indexed, FK to `institutes.id`), with composite unique constraints scoped per tenant (e.g., `UNIQUE(institute_id, roll_no)` instead of global `roll_no`).
2. **Preserve Existing Data Safely:** Additive migrations first—assign existing records to a default/migrated institute, backfill foreign keys, then tighten `NOT NULL` constraints after verification. Never drop existing tables destructively.
3. **Decouple Evidence Payloads:** Store heavy proctoring snapshot metadata (object storage key/URL, checksum, retention expiry) rather than unbounded Base64 blobs in `exam_logs`.
4. **PostgreSQL Row-Level Security (RLS):** Prepare tables with `institute_id` so Postgres RLS policies (`app.current_institute_id` session variable + bypass for Super Admin contexts) act as a second line of defense beneath FastAPI authorization dependencies.

### Target Entity Relationship Diagram (Logical Groups)

#### Group A — Tenancy, Identity & RBAC
- **`institutes`**: `id`, `uuid` (permanent public ID), `name`, `code`, `status` (`TRIAL|ACTIVE|SUSPENDED|ARCHIVED`), `is_active`, `deleted_at`, `created_at`
- **`institute_settings`**: `institute_id` (PK/FK), `logo_url`, `primary_color`, `accent_color`, `custom_domain`, `default_instructions`, `result_policy`, `email_sender_name`, `proctoring_defaults_json`, `retention_days`, `feature_flags_json`
- **`users`**: `id`, `email` (unique), `phone`, `full_name`, `password_hash`, `is_active`, `mfa_enabled`, `last_login_at`, `created_at`
- **`roles`** & **`permissions`** & **`role_permissions`**: Granular system & custom permissions (`SUPER_ADMIN`, `INSTITUTE_ADMIN`, `TEACHER`, `INVIGILATOR`, `STUDENT`, `PARENT`)
- **`institute_memberships`**: `id`, `institute_id`, `user_id`, `role_id`, `status`, `created_at` (`UNIQUE(institute_id, user_id)`)

#### Group B — Academics & People
- **`courses`**: `id`, `institute_id`, `name`, `code`, `duration_months`, `status`
- **`subjects`**: `id`, `institute_id`, `course_id` (nullable), `name`, `code`
- **`batches`**: `id`, `institute_id`, `course_id`, `name`, `timings`, `capacity`, `status`
- **`teacher_assignments`**: `id`, `institute_id`, `membership_id`, `course_id`, `subject_id`, `batch_id`
- **`students`**: Preserve existing columns + add `institute_id`, `user_id` (nullable FK), `batch_id`, `status`, `deleted_at`; migrate `roll_no` uniqueness to `(institute_id, roll_no)`
- **`parent_links`**: `id`, `institute_id`, `parent_user_id`, `student_id`, `verified_at`

#### Group C — Centralized Question Bank
- **`question_categories`**: `id`, `institute_id`, `subject_id`, `chapter`, `topic`, `subtopic`
- **`questions`**: Preserve legacy columns for compatibility + add `institute_id`, `category_id`, `question_type` (`SINGLE_MCQ|MULTI_MCQ|TRUE_FALSE|NUMERICAL|SUBJECTIVE|CODING|PASSAGE|ASSERTION_REASON|MATCH`), `difficulty`, `marks`, `negative_marks`, `language`, `explanation`, `approval_status`, `version`, `created_by_user_id`, `is_archived`
- **`question_options`**: `id`, `question_id`, `option_key`, `option_text`, `is_correct`, `sort_order`
- **`question_test_cases`**: Unified or linked with `coding_test_cases`

#### Group D — Examination Engine, Sessions & Evaluation
- **`exams`**: Unified exam entity (`id`, `institute_id`, `slug`, `title`, `exam_mode` [`MCQ|CODING|HYBRID|SUBJECTIVE`], `course_id`, `batch_id`, `duration_minutes`, `passing_score`, `negative_marking_enabled`, `max_attempts`, `status` [`DRAFT|SCHEDULED|LIVE|ENDED|ARCHIVED`], `starts_at`, `ends_at`, `result_release_mode` [`IMMEDIATE|MANUAL|SCHEDULED`], `results_published`, `proctor_config_json`, `created_by_user_id`)
- **`exam_sections`** & **`exam_questions`**: Maps questions/problems into specific exams with section order, per-question marks, and randomized pool rules
- **`exam_assignments`**: Target batches or specific `student_id`s + allowlist mode
- **`exam_sessions`**: Add `institute_id`, `exam_id`, `status` (`REGISTERED|IN_PROGRESS|FROZEN|SUBMITTED|TERMINATED`), `consent_accepted_at`, `trust_score`, `is_frozen`, `freeze_reason`
- **`exam_answers` (`responses`)**: Add `institute_id`, `exam_id`, `session_id`, `answer_payload_json`, `marks_awarded`, `evaluated_by_user_id` (`UNIQUE(session_id, question_id)`)
- **`results`** & **`certificates`**: Computed/published scores, rank, percentile, percentage, PDF certificate verification hash

#### Group E — Proctoring, Evidence, Notifications, Billing & Governance
- **`proctoring_events` (`exam_logs`)**: Add `institute_id`, `exam_id`, `severity`, `confidence`, `review_status` (`PENDING|CONFIRMED|DISMISSED`), `reviewed_by_user_id`, `reviewed_at`
- **`evidence_metadata`**: `id`, `institute_id`, `session_id`, `event_id`, `storage_key`, `mime_type`, `size_bytes`, `expires_at`, `deleted_at`
- **`notifications`** & **`notification_logs`**: Channels (`IN_APP|EMAIL|WHATSAPP|SMS`), template key, delivery status, retry count, error detail
- **`subscription_plans`**, **`subscriptions`**, **`payments`**, **`invoices`**, **`usage_records`**: SaaS billing, Razorpay order/payment/webhook idempotency keys, monthly active student/exam/AI/storage counters
- **`support_tickets`** & **`audit_logs`**: Immutable security/admin/invigilator/support-impersonation audit trail

---

## 3. Migration, Indexing & Backup Strategy

1. **Adopt Alembic (`backend/alembic/`):** Replace startup `ALTER TABLE` scripts with versioned Alembic migrations tested against staging PostgreSQL before any production rollout.
2. **Mandatory Indexes:** Composite `(institute_id, exam_id)`, `(institute_id, roll_no)`, `(session_id, question_id)`, `(institute_id, created_at)` on logs and submissions.
3. **Automated Backups:** Scheduled daily `pg_dump` snapshots with point-in-time recovery (Neon branching/snapshots) and quarterly restore drills.
4. **Retention & Archival:** Configurable evidence retention (e.g., 30–90 days) with scheduled purge of snapshot objects/rows per DPDP data minimization.
