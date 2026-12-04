# ExamGuard AI — Role & Permission Matrix

## 1. Current State vs Target RBAC Model

- **Currently Implemented Roles (`backend/app/core/security.py`, `auth.py`):**
  1. `admin` (`is_super_admin=True`) — Full platform access + `/api/admin/institutes*`.
  2. `coaching_admin` (`is_super_admin=False`) — Treated identically to `admin` on all `require_admin` endpoints (currently lacks tenant scoping on students/questions/contests/proctoring).
  3. `student` — Exam taking, answer submission, code run/submit, tracking, debug.
- **Target SaaS Roles:**
  1. `SUPER_ADMIN` (Platform Owner)
  2. `INSTITUTE_ADMIN` (Coaching/College Director or Admin)
  3. `TEACHER` (Faculty scoped to assigned courses/subjects/batches)
  4. `INVIGILATOR` (Proctor/Examiner scoped to assigned exams/batches)
  5. `STUDENT` (Candidate scoped to assigned exams & own results)
  6. `PARENT` (Optional future role scoped strictly to verified linked child)

---

## 2. Role Permission Matrix

Legend: **G** = Global (All Institutes) | **T** = Tenant-Scoped (Own Institute Only) | **A** = Assigned Only (Courses/Batches/Exams) | **O** = Own Records Only | **—** = Denied (`403 Forbidden`)

| Module / Capability | Super Admin | Institute Admin | Teacher | Invigilator | Student | Parent *(Optional)* |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Platform & Institutes** | | | | | | |
| Manage Institutes (Create/Suspend/Limits/Delete) | **G** | — | — | — | — | — |
| Impersonate Institute *(Authorized + Audited + Time-limited)* | **G** | — | — | — | — | — |
| Subscription Plans & Platform Revenue | **G** | — | — | — | — | — |
| Platform Health, Security & Global Audit Logs | **G** | — | — | — | — | — |
| **Institute Settings & Users** | | | | | | |
| Institute Branding, Colors, Logo, Policies | — *(read)* | **T** | — | — | — | — |
| Manage Institute Subscription, Billing & Invoices | **G** | **T** | — | — | — | — |
| Manage Teachers & Invigilators + Permissions | — | **T** | — | — | — | — |
| Manage Students (Add/Import/PIN/Batch Transfer/Toggle) | — | **T** | **A** *(read)* | — | — | — |
| Institute Audit Logs | **G** *(read)* | **T** *(read)* | — | — | — | — |
| **Academics (Courses, Subjects, Batches)** | | | | | | |
| Create / Edit Courses & Subjects | — | **T** | **A** *(read)* | — | **A** *(read)* | — |
| Create / Manage Batches & Enrollments | — | **T** | **A** *(read)* | — | **O** *(read)* | — |
| **Question Bank & AI Generation** | | | | | | |
| Create / Edit / Tag Questions (MCQ, Coding, Subjective) | — | **T** | **A** | — | — | — |
| Bulk Import / Export Question Bank | — | **T** | **A** | — | — | — |
| AI Question / Explanation Generator *(Quota-checked)* | — | **T** | **A** | — | — | — |
| Question Review & Approval Workflow | — | **T** | **A** *(own/dept)* | — | — | — |
| **Exams & Assessments** | | | | | | |
| Create / Schedule / Publish Exams | — | **T** | **A** *(if permitted)* | — | — | — |
| Assign Exams to Batches / Specific Students | — | **T** | **A** | — | — | — |
| View Assigned Exam List & Take Exam | — | — | — | — | **O** | — |
| Submit Answers / Code / Pre-Check / Consent | — | — | — | — | **O** | — |
| **Live Proctoring & Invigilation** | | | | | | |
| View Live Platform Exam Counts *(aggregate only)* | **G** | — | — | — | — | — |
| Connect to Live Invigilator Cockpit (WebSocket/SSE) | — | **T** | **A** *(if invigilator)* | **A** | — | — |
| Trigger Warn / Camera Recheck / Freeze / Resume | — | **T** | — | **A** *(audited)* | — | — |
| Force Terminate Exam Session | — | **T** | — | **A** *(audited/configurable)* | — | — |
| Review & Confirm/Dismiss Proctoring Violations | — | **T** | — | **A** | — | — |
| **Evaluation, Results & Analytics** | | | | | | |
| Evaluate Descriptive / Subjective Submissions | — | **T** | **A** | — | — | — |
| Publish / Withhold Exam Results | — | **T** | **A** *(if permitted)* | — | — | — |
| View Institute / Batch / Teacher Analytics & Exports | — | **T** | **A** | — | — | — |
| View Own Results, Weak Topics & Certificates | — | — | — | — | **O** *(post-publish)* | **A** *(linked child)* |
| **Notifications & Support** | | | | | | |
| Send Bulk Invites / Exam Reminders / Announcements | **G** *(platform)* | **T** | **A** *(batch notice)* | — | — | — |
| Raise Support Tickets | — | **T** | **T** | **T** | **T** | — |
| Resolve Platform Support Tickets | **G** | — | — | — | — | — |

---

## 3. Mandatory Backend Enforcement Rules

1. **Zero Client-Supplied Tenant Trust:** Never read `institute_id` from request bodies/query params as proof of membership; derive `institute_id` from authenticated JWT + active `InstituteMembership` DB record.
2. **Object-Level Ownership Check:** Every single `/exams/{id}`, `/students/{id}`, `/sessions/{id}`, `/questions/{id}`, `/submissions/{id}`, `/reports/{id}` query MUST apply `.where(Model.institute_id == current_tenant_id)`.
3. **Exam Eligibility Gate (Student):** A student can only access an exam if:
   - `exam.institute_id == student.institute_id`
   - Student is assigned via batch or explicit `exam_assignments` (or verified invite/open-institute policy enabled by institute)
   - `starts_at <= now <= ends_at`
   - Attempt count `< exam.max_attempts` and prior attempt not finalized
4. **Privileged Action Auditing:** Support impersonation, manual termination, result override, password resets, and billing webhooks must write immutable `audit_logs` records.
