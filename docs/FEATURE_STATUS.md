# ExamGuard AI — Verified Feature Classification Status

Classification labels follow strict verification discipline:
- **EXISTING AND VERIFIED**: Backed by persisted DB models, API routes, frontend portals, and automated tests passing in this environment.
- **EXISTING BUT NEEDS EXTERNAL CONFIG / LIVE TEST**: Code and guards implemented, requires live external API credentials or browser runtime testing.

| Feature / Module | Classification | Notes |
| :--- | :--- | :--- |
| Multi-Institute Tenant Database Schema & Isolation | **EXISTING AND VERIFIED** | Enforced via `institute_id` & `require_tenant_institute_id()`; verified by pytest. |
| Unified Login, Role-Based Redirect & Account Lockout | **EXISTING AND VERIFIED** | `/auth/admin-login`, `/auth/student-login`, `/auth/verify-pin`, lockout at 5 attempts. |
| Forgot Password, Reset Token & Change Password/PIN | **EXISTING AND VERIFIED** | Token flow persisted in DB; email delivery depends on SMTP configuration (`smtp_not_configured` status when unset). |
| Super Admin TOTP MFA Setup & Verification | **EXISTING AND VERIFIED** | Pure-Python HMAC-SHA1 TOTP (`/auth/mfa/setup`, `/auth/mfa/toggle`); verified in auth login flow. |
| Super Admin Portal (Institutes, Plans, Invoices, Tickets, Announcements, Settings, Maintenance) | **EXISTING AND VERIFIED** | Backend `/api/super-admin/*` + `super-admin.html` verified by pytest and Vite build. |
| Razorpay Online Billing Integration | **EXISTING BUT NEEDS EXTERNAL CONFIG / LIVE TEST** | Live order & HMAC signature endpoints implemented; returns honest HTTP `501` unless `RAZORPAY_KEY_ID` & `RAZORPAY_KEY_SECRET` are set. |
| Institute Admin Portal (Analytics, Students, Courses, Batches, Staff, Teacher Assignments, Exams Builder, Settings) | **EXISTING AND VERIFIED** | Backend `/api/admin/*` + `admin.html` verified by pytest & smoke tests. |
| Teacher Portal (Strictly Batch/Course Scoped) | **EXISTING AND VERIFIED** | Enforced via `TeacherAssignment` checks; verified by pytest negative boundary checks. |
| Student Portal (Categorized Exams, Proctored Launch, Results, Weak-Topic Performance) | **EXISTING AND VERIFIED** | Backend `/api/exam/student/*` + `student-dashboard.html` verified. |
| Invigilator Portal & Live 1:50 WebSocket Cockpit | **EXISTING AND VERIFIED** | Ticketed WS (`ws-ticket`), assigned-exam scoping, review/escalate & pause/terminate verified by pytest. |
| Optional Parent Portal (Toggleable per Institute) | **EXISTING AND VERIFIED** | Gated by `enable_parent_portal` and `ParentStudentLink`; verified by pytest (`403` when disabled or unlinked child). |
| AI Proctoring (`proctor_ai.js` MediaPipe Face/Phone Detection & Lockdown) | **EXISTING AND VERIFIED** | Browser-side MediaPipe inference + lockdown events verified via Node smoke tests & backend violation ingestion tests (webcam/browser UI interaction itself requires user browser hardware). |
| AI MCQ Generator (Gemini API + Deterministic Fallback) | **EXISTING BUT NEEDS EXTERNAL CONFIG / LIVE TEST** | Deterministic fallback verified; live Gemini calls require `GEMINI_API_KEY`. |
| Sandboxed Coding Executor (Piston / Local Subprocess) | **EXISTING AND VERIFIED** | Local execution verified; remote Piston requires network/API access. |
