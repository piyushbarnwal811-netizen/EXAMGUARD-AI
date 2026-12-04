# ExamGuard AI — End-to-End User Workflows

## 1. Unified Authentication & Role Redirection
1. User visits `login.html` (`🎓 Student Portal` or `⚙️ Staff & Admin Portal`).
2. **Staff / Admin / Teacher / Invigilator / Parent** enters Email/Username + Password -> `POST /api/auth/admin-login`.
   - If MFA is enabled (`user.mfa_enabled`), API returns `401 MFA_REQUIRED` and login form reveals the 6-digit TOTP input.
   - Server issues JWT carrying `role`, `user_id`, `institute_id`, `is_super_admin`, and returns `redirect_url`.
   - Frontend `main.js` routes to `super-admin.html`, `admin.html`, `teacher.html`, `invigilator.html`, `parent.html`, or `student-dashboard.html`.
3. **Student** enters Roll No + 6-digit PIN (`POST /api/auth/verify-pin` or `/student-login`) -> redirected to `student-dashboard.html`. One-click invite URLs route to `student-exam.html` and call `POST /api/auth/verify-invite`.
4. **Password Recovery:** `Forgot Password?` -> `POST /api/auth/forgot-password` creates hashed 30-min `PasswordResetToken` -> `POST /api/auth/reset-password?reset_token=...` updates `User` (and synced `Institute` admin hash).

## 2. Exam Scheduling -> Attempt -> Proctoring -> Result Workflow
1. Institute Admin or Teacher creates Course/Batch, assigns Teacher (`TeacherAssignment`), builds Question Bank, and creates Exam (`POST /api/admin/exams` or `/api/teacher/exams`) with `proctor_config`, `passing_marks`, `negative_marking`, batch targets, and assigned Invigilator (`ExamAssignment`).
2. System creates in-app `Notification` records for targeted students and assigned invigilators.
3. Student logs into `student-dashboard.html`, sees exam in `Available Now`, and clicks **Start Exam** -> `POST /api/exam/student/exams/{id}/start` creates/resumes `ExamSession` and redirects to `mcq-exam.html` or `exam.html`.
4. Assigned Invigilator monitors `invigilator.html` or `admin-live.html` via ticketed WebSocket (`/api/v1/invigilator/ws-ticket`), reviews AI/lockdown alerts (`/api/invigilator/violations/{id}/action`), escalates critical alerts to Institute Admin, or controls candidate sessions (`PAUSE` / `RESUME` / `WARN` / `TERMINATE`).
5. Student finishes exam (or timer/invigilator ends it) -> Grade/Feedback is finalized (`/api/teacher/submissions/{session_id}/evaluate`) -> Results appear in Student `My Results` and Parent `Results & Progress` once `results_published=True`.
