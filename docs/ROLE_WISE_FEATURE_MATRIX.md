# ExamGuard AI — Role-Wise Feature Matrix

| Capability / Module | Super Admin | Institute Admin | Teacher | Student | Invigilator | Parent (Optional) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Portal Entry Route | `super-admin.html` | `admin.html` | `teacher.html` | `student-dashboard.html` | `invigilator.html` | `parent.html` |
| Role-Based Login & Redirect | Email/Username + Password + Optional TOTP MFA | Institute Username/Email + Password | Email + Password | Roll No + 6-digit PIN / Invite Token | Email + Password | Email + Password (when enabled) |
| Forgot / Reset / Change Password | Forgot/Reset/Change + MFA toggle | Forgot/Reset/Change | Forgot/Reset/Change | Change 6-digit PIN | Forgot/Reset/Change | Forgot/Reset/Change |
| Platform Dashboard & Growth Charts | Verified (Aggregate KPIs only) | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) |
| Institute CRUD / Suspend / Reset Access | Verified | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) |
| Subscription Plans & Billing | Plans CRUD + Manual Assign + Invoices (`Razorpay` config-gated `501`) | View Own Plan & Limits & Invoices | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) |
| Courses, Subjects & Batches CRUD | Platform Support | Full Tenant CRUD | Read Assigned Only | Read Own Profile | N/A | N/A |
| Student Management & Bulk Excel/CSV/PINs | Aggregate counts only | Full CRUD + Bulk Import + PIN Reset | Read Assigned Batch Students Only | Own Profile Only | Assigned Session View | Linked Child Profile Only |
| Staff & Teacher Assignments | View Platform Directory | Create/Edit Staff + Class Assignments | Read Own Assignments | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) |
| Parent Account Linking | Blocked (`403`) | Link Parent -> Student | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) | View Linked Child Only |
| Question Bank & AI MCQ Generator | Aggregate only | Full Tenant CRUD + Filters + Safe Delete | Own Questions + Institute Bank Read + AI Gen | Blocked (`403`) | Blocked (`403`) | Blocked (`403`) |
| Exams Builder, Schedule, Negative Marking, Proctor Flags | Aggregate counts only | Full Exam Lifecycle + Assign Batches/Invigilators | Create/Edit for Assigned Batch/Subject | View & Start Accessible Exams | View Assigned Exams Only | View Child Upcoming Exams |
| Live Proctoring Cockpit & Session Control | Read Security Health | Full Institute Cockpit + Ticketed WS | Blocked from Invigilator Controls | Blocked (`403`) | Assigned Exams Only (Pause/Resume/Warn/Terminate) | Blocked (`403`) |
| Violation Review & Escalation | Audit View | Review Violations | Blocked (`403`) | Blocked (`403`) | Review, Add Notes, Escalate to Admin | Blocked (`403`) |
| Results, Evaluation & Performance Analytics | Aggregate counts only | Rank List, Toppers, Report Card HTML/Excel | Evaluate Assigned Submissions + Weak Topics | My Results + Weak/Strong Topics | Proctoring Incident Reports | Linked Child Published Results Only |
| Support Tickets & Announcements | Broadcast Announcements + Resolve Tickets | Submit & Track Institute Tickets | View Notifications & Announcements | View Notifications & Announcements | View Notifications & Announcements | View Institute Parent Announcements |
