# ExamGuard AI — Backend RBAC Permission Matrix

All permissions are enforced server-side in FastAPI dependencies (`backend/app/core/security.py`) and tenant ownership checks — never relying solely on frontend visibility.

| Dependency / Guard | Allowed Roles | Tenant Isolation Enforcement |
| :--- | :--- | :--- |
| `require_super_admin` | `is_super_admin_subject(subject) == True` (`role="admin"` + super-admin institute/user) | Cross-platform aggregate visibility; profile views logged to `AuditLog` |
| `require_admin` | `admin`, `coaching_admin`, `institute_admin` | `require_tenant_institute_id()` restricts all queries/writes to caller `institute_id` |
| `require_teacher` | `admin`, `coaching_admin`, `institute_admin`, `teacher` | Institute isolation + for `teacher`, strictly scoped to `TeacherAssignment` (`course_id`, `subject_id`, `batch_id`) and own/assigned exams |
| `require_invigilator` | `admin`, `coaching_admin`, `institute_admin`, `invigilator` | Institute isolation + for `invigilator`, strictly scoped to `ExamAssignment.invigilator_user_id` |
| `require_student` | `student` | Strictly scoped to `subject["student_id"]` and `subject["institute_id"]`; verifies `ExamAssignment` if `enrollment_mode="ASSIGNED_ONLY"` |
| `require_parent` | `parent` | Verifies `InstituteSettings.enable_parent_portal == True` AND `ParentStudentLink(parent_user_id, student_id, is_verified=True)` |
| `get_current_subject` | Any authenticated JWT role | Notifications & `/auth/me` filter strictly to authenticated user/student/role claims |
