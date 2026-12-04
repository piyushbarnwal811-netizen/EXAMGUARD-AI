# ExamGuard AI — Backend API to Feature Mapping

## Auth & Security (`backend/app/api/auth.py`)
- `POST /api/auth/admin-login` — Unified Staff/Institute/Super Admin/Parent login with lockout, MFA check, maintenance check, and role `redirect_url`.
- `POST /api/auth/student-login`, `POST /api/auth/verify-pin`, `POST /api/auth/verify-invite`, `POST /api/auth/coaching-candidate-onboard` — Student exam & portal authentication.
- `GET /api/auth/me`, `POST /api/auth/logout`, `POST /api/auth/forgot-password`, `POST /api/auth/reset-password`, `POST /api/auth/change-password`, `POST /api/auth/change-pin`, `POST /api/auth/mfa/setup`, `POST /api/auth/mfa/toggle`.

## Super Admin (`backend/app/api/super_admin.py`)
- `GET /api/super-admin/dashboard`
- `GET/POST /api/super-admin/institutes`, `GET/PATCH /api/super-admin/institutes/{id}`, `POST /api/super-admin/institutes/{id}/status`, `POST /api/super-admin/institutes/{id}/reset-admin-access`
- `GET/POST/PATCH /api/super-admin/plans`, `POST /api/super-admin/institutes/{id}/subscription`
- `GET /api/super-admin/billing/summary`, `POST /api/super-admin/billing/razorpay/order`, `POST /api/super-admin/billing/razorpay/verify`
- `GET/POST /api/super-admin/announcements`, `GET/PATCH /api/super-admin/support-tickets`, `GET/PATCH /api/super-admin/platform-settings`, `GET /api/super-admin/security-health`, `GET /api/super-admin/users`.

## Institute Admin (`backend/app/api/admin.py` & `backend/app/api/admin_portal.py`)
- `GET /api/admin/dashboard`
- `GET/POST /api/admin/students`, `GET/PATCH /api/admin/students/{id}`, `POST /api/admin/students/{id}/reset-pin`, `POST /api/admin/import-students`, `POST /api/admin/upload-csv`, `POST /api/admin/generate-pins`, `POST /api/admin/send-invites`, `GET /api/admin/export`
- `GET/POST /api/admin/staff`, `PATCH/GET /api/admin/staff/{user_id}`, `GET/POST/DELETE /api/admin/teacher-assignments`
- `GET/POST /api/admin/courses`, `GET/POST /api/admin/subjects`, `GET/POST /api/admin/batches`
- `GET/POST /api/admin/parent-links`
- `GET/POST /api/admin/exams`, `PUT/PATCH /api/admin/exams/{id}`, `POST /api/admin/exams/{id}/assign`, `GET /api/admin/exams/{id}/analytics`, `GET /api/admin/exams/{id}/report-card`
- `GET/PUT /api/admin/settings`, `GET/POST /api/admin/support-tickets`, `GET /api/admin/subscription`, `GET /api/admin/audit-logs`.

## Teacher (`backend/app/api/teacher.py`)
- `GET /api/teacher/dashboard`, `GET /api/teacher/my-classes`
- `GET/POST/PUT/DELETE /api/teacher/questions`
- `GET/POST /api/teacher/exams`, `PATCH /api/teacher/exams/{id}/publish-results`
- `GET /api/teacher/submissions`, `POST /api/teacher/submissions/{id}/evaluate`, `GET /api/teacher/analytics`, `GET /api/teacher/analytics/export`.

## Student (`backend/app/api/exam.py`)
- `GET /api/exam/student/portal-summary`, `POST /api/exam/student/exams/{id}/start`, `GET /api/exam/student/results`, `GET /api/exam/student/performance`.

## Invigilator (`backend/app/api/invigilator.py` & `backend/app/api/invigilator_ws.py`)
- `GET /api/invigilator/dashboard`, `GET /api/invigilator/exams`, `GET /api/invigilator/exams/{id}/live-sessions`, `GET /api/invigilator/violations`, `POST /api/invigilator/violations/{id}/action`, `POST /api/invigilator/sessions/{id}/control`, `GET /api/invigilator/reports`.
- `POST /api/v1/invigilator/ws-ticket`, `WS /api/ws/invigilator/{exam_id}`.

## Parent & Notifications (`backend/app/api/parent.py` & `backend/app/api/notifications.py`)
- `GET /api/parent/dashboard`, `GET /api/parent/children/{student_id}/progress`
- `GET /api/notifications`, `PATCH /api/notifications/{id}/read`, `POST /api/notifications/read-all`.
