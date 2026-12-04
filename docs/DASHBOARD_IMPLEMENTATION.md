# ExamGuard AI — Dashboard Implementation Guide

## 1. Super Admin Portal (`frontend/src/pages/super-admin.html` + `frontend/src/js/super_admin.js`)
- **Sidebar Navigation:** Dashboard Overview, Institutes Management, Subscription Plans, Billing & Invoices, Platform Users, Announcements, Support Tickets, Security & Audit Logs, Platform Settings.
- **Privacy & Audit Control:** Dashboard analytics return aggregate tenant/revenue/attempt KPIs without exposing private student exam recordings or answer keys; viewing detailed institute profiles writes an `AuditLog` entry (`SUPER_ADMIN_VIEW_INSTITUTE_PROFILE`).
- **Razorpay Honesty Guard:** Live Razorpay checkout endpoints verify `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET`; when unset, backend returns HTTP `501` (`Configuration Required`) and the billing view displays a clear configuration badge instead of simulating payment success.

## 2. Institute Admin Portal (`frontend/src/pages/admin.html` + `frontend/src/js/main.js` + `frontend/src/js/admin_institute_ext.js`)
- **Preserved Legacy Features:** AI Coding Question Generator (`#aiQuestionForm`), Coding Problem Studio (`#codingProblemForm`), Bulk MCQ Upload & AI MCQ Studio, Bulk Student Excel/CSV Importer & PIN/Invite Generator, Results Submissions & Excel Export, Coaching Exam Publisher, and Live 1:50 Cockpit link.
- **Added Institute Admin Modules:** Institute Insights & Performance Charts (`#tab-inst-overview`), Individual Student Add + Batch/Course Academics + Staff + Teacher Assignments + Parent Portal Links (`#tab-inst-academics`), Full Exam Builder with Exam Type / Negative Marking / Randomization / Granular Proctoring Toggles / Rank List Analytics & Printable Report Card (`#tab-inst-exams`), and Plan Limits / Institute Branding & Policy Settings / Support Tickets (`#tab-inst-settings`).

## 3. Teacher Portal (`frontend/src/pages/teacher.html` + `frontend/src/js/teacher.js`)
- **Sidebar Sections:** Dashboard, My Classes & Batches, Question Bank, My Examinations, Submissions & Grading, Weak-Topic Analytics (with CSV Export), Profile & Password.
- **Backend Scoping (`TeacherAssignment`):** Non-admin teachers are strictly restricted to students, exams, and classes matching their `TeacherAssignment` (`course_id`, `subject_id`, `batch_id`). Result publication obeys `InstituteSettings.allow_teacher_result_publish`.

## 4. Student Portal (`frontend/src/pages/student-dashboard.html` + `frontend/src/js/student_portal.js`)
- **Sidebar Sections:** Dashboard, My Examinations (`Available Now`, `Upcoming`, `Ongoing`, `Completed` tabs), My Results, My Performance (Weak vs Strong Topics + Accuracy), Profile & 6-digit PIN update.
- **Verified Exam Launch:** Launching an exam calls `POST /api/exam/student/exams/{id}/start`, enforcing institute isolation, `ASSIGNED_ONLY` checks, schedule window, and `max_attempts`, storing `proctor_config` so `precheck.js` enforces only enabled checks (`webcam`, `fullscreen`).

## 5. Invigilator Portal (`frontend/src/pages/invigilator.html` + `frontend/src/js/invigilator_portal.js`)
- **Sidebar Sections:** Dashboard, Assigned Exams, Live Monitoring (Pause/Resume/Warn/Terminate), Violation Review (Verify/Dismiss/Add Notes/Escalate to Admin), Incident Reports, Profile & Password, plus direct link to Fullscreen 1:50 Cockpit (`admin-live.html`).

## 6. Parent Portal (`frontend/src/pages/parent.html` + `frontend/src/js/parent.js`)
- **Optional Toggle:** Controlled by `InstituteSettings.enable_parent_portal`. Blocked (`403`) at login and on all `/api/parent/*` routes unless explicitly enabled by the institute administrator.
- **Linked Child Guard:** All requests validate `ParentStudentLink(parent_user_id, student_id, is_verified=True)` and return only published results.
