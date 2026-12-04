# ExamGuard AI — UI/UX Guidelines & Portal Audit

## 1. Current Frontend Audit

### Active Pages (`frontend/src/pages/` & `frontend/index.html`)
- `index.html` — Redirects directly to `src/pages/login.html` (or `src/pages/mcq-exam.html` if `?coaching=`/`?exam_id=` query params are present).
- `login.html` — Unified Student (Roll + PIN) & Admin/Coaching Login gate with empty inputs.
- `admin.html` — Single large HTML page (`952` lines) mixing Super Admin institute management, Student CSV upload, Contest schedule, Coding problem editor, AI MCQ generator, Coaching exam publisher, and Coaching results table across 5 horizontal tabs.
- `admin-live.html` — Dark cyber-themed 1:50 Live Invigilator Cockpit with candidate video cards, trust scores, search/filters, voice/message preset warnings, freeze, and terminate modals.
- `mcq-exam.html` — Mobile- & PC-friendly MCQ exam interface with coaching self-registration gate, server-synced timer, palette drawer, AI proctoring, watermark, and Clean Exit Receipt.
- `exam.html` — Coding contest & proctored exam runner with Monaco Editor, pre-check modal, SEB gate, desktop lockdown, and camera HUD.
- `student-exam.html` — One-time email invite verification & SEB launch gate.

### Inactive / Conflicting Frontend Files
- `frontend/src/components/AdminReviewDashboard.jsx` & `LiveInvigilatorCockpit.jsx` + `hooks/useProctoringEngine.js` contain rich React UIs with hardcoded mock data (`Alex Rivera`, `SEED_CANDIDATES`) and are **never mounted** in the Vite build entrypoints (`vite.config.js`).
- `vercel.json` vs `frontend/vercel.json` define conflicting `/exam` rewrites.

---

## 2. SaaS UI/UX Design System Guidelines

### Visual Identity & Layout Architecture
1. **Left Sidebar + Top Navbar SaaS Shell:**
   - Replace horizontal tab overcrowding in `admin.html` with a persistent collapsible **Left Sidebar** tailored dynamically to each role (`Super Admin`, `Institute Admin`, `Teacher`, `Student`, `Invigilator`).
   - **Top Navbar:** Current Page Title, Global Search, Notification Bell (unread badge), Help/Support link, Institute Branding/Switcher (Super Admin only), Light/Dark Theme toggle, and Profile/Logout menu.
2. **Preserve High-Focus Exam Mode:**
   - Keep `mcq-exam.html` and `exam.html` **distraction-free** (no SaaS sidebar during an active proctored exam), retaining the dynamic identity watermark, clear timer, question palette, and bilingual Hindi/English critical alerts.
3. **Typography & Color System:**
   - Primary UI Font: `Plus Jakarta Sans` / `Inter`; Code/Roll IDs/Timers: `JetBrains Mono`.
   - Accessible WCAG AA contrast in both **Dark Mode** (command center / proctoring default) and **Light Mode** (long reading, academic admin & student analytics).
   - Semantic status pills: Clean (`#10b981`), Warning (`#f59e0b`), Critical (`#ef4444`), Info/Brand (`#0284c7` / `#00f2fe` or Institute Brand Accent).
4. **Mandatory UI State & Component Standards:**
   - **Zero Dead Links:** Every sidebar item must render a functional view or remain hidden until implemented.
   - **Zero Dummy Data in Production:** Never render `SEED_CANDIDATES` or `Alex Rivera` mock fallbacks in live environments.
   - **Standardized Table Controls:** Search, multi-column filter, pagination, empty state illustration, loading skeleton, and CSV/Excel/PDF export actions.
   - **Confirmation Modals:** Required for Delete Institute, Terminate Session, Publish Results, and Reset Passwords.
   - **Mobile-First Student Portal:** Responsive bottom/drawer navigation, >=44px touch targets, clear Hindi + English instruction support for Indian tier-2/3 coaching students.
5. **White-Label Institute Branding Support:**
   - Apply `institute_settings` (`logo_url`, `primary_color`, `institute_name`) dynamically via CSS variables (`--brand-primary`, `--brand-accent`) on login screens, student portal, exam headers, and printable result cards.
