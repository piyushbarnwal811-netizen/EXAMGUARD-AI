# ExamGuard AI — Frontend Route & Portal Map

All entries are registered in `frontend/vite.config.js` (`rollupOptions.input`) and `vercel.json` (`rewrites`).

| URL Rewrite / Route | HTML Entrypoint | JS Controllers | Target Role / Access |
| :--- | :--- | :--- | :--- |
| `/` | `index.html` | `main.js` | Public SaaS landing & portal router |
| `/login` | `src/pages/login.html` | `portal_shell.js`, `main.js` | Unified Login (Student PIN + Staff/Admin/Teacher/Invigilator/Parent + Forgot/Reset Password + MFA) |
| `/super-admin` | `src/pages/super-admin.html` | `portal_shell.js`, `super_admin.js` | Super Admin Portal (`is_super_admin=true`) |
| `/admin` | `src/pages/admin.html` | `portal_shell.js`, `main.js`, `admin_institute_ext.js` | Institute Admin Portal (`coaching_admin` / `institute_admin`) |
| `/teacher` | `src/pages/teacher.html` | `portal_shell.js`, `teacher.js` | Teacher Portal (`teacher`) |
| `/invigilator` | `src/pages/invigilator.html` | `portal_shell.js`, `invigilator_portal.js` | Invigilator Portal (`invigilator`) |
| `/admin-live` | `src/pages/admin-live.html` | `main.js` / inline cockpit WS | Live 1:50 Proctoring Cockpit (Admin / Invigilator) |
| `/student-dashboard` | `src/pages/student-dashboard.html` | `portal_shell.js`, `student_portal.js` | Student Portal (`student`) |
| `/parent` | `src/pages/parent.html` | `portal_shell.js`, `parent.js` | Parent Portal (`parent`, when `enable_parent_portal=true`) |
| `/mcq-exam` / `/mcq` | `src/pages/mcq-exam.html` | `tracking.js`, `proctor_ai.js`, `main.js` | AI-Proctored MCQ Assessment Runner |
| `/exam` | `src/pages/student-exam.html` -> `exam.html` | `camera.js`, `precheck.js`, `lockdown.js`, `proctor_ai.js`, `coding.js` | Invite Landing / Coding Contest Proctored Runner |
