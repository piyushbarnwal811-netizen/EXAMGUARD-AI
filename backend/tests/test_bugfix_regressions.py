import asyncio
import io
from datetime import datetime, timedelta, timezone

import openpyxl

from app.core.security import create_access_token
from app.db.models import Exam, ExamSession, Institute, Question, Response, Student
from app.db.session import AsyncSessionLocal
from app.services.question_shuffler import generate_student_paper


def _super_admin_headers(client) -> dict[str, str]:
    res = client.post(
        "/api/auth/admin-login",
        json={"username": "piyushbarnwal811@gmail.com", "password": "piyush@123"},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_question_shuffler_handles_empty_orm_options():
    class DummyQuestion:
        id = 1
        question_text = "Sample?"
        option_a = "Alpha"
        option_b = "Beta"
        option_c = "0"
        option_d = ""

    paper = generate_student_paper([DummyQuestion()], student_seed=42)
    assert len(paper) == 1
    assert len(paper[0]["options"]) == 4
    assert "0" in paper[0]["options"]
    assert "" in paper[0]["options"]


def test_100_questions_scoping_60_solved_score_and_excel_export(client):
    import asyncio

    sa_hdr = _super_admin_headers(client)

    # Create a dedicated institute with test credits
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={
            "name": "Target Topper Regression",
            "username": "ttreg100",
            "password": "Password123",
        },
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]

    # Give institute 50 credits so student can start
    cred_res = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    assert cred_res.status_code == 200, cred_res.text

    inst_login = client.post(
        "/api/auth/admin-login",
        json={"username": "ttreg100", "password": "Password123"},
    )
    assert inst_login.status_code == 200, inst_login.text
    inst_hdr = {"Authorization": f"Bearer {inst_login.json()['access_token']}"}

    # Export when 0 submissions must still return a valid workbook
    empty_xlsx = client.get("/api/exam/admin/export-coaching-results", headers=inst_hdr)
    assert empty_xlsx.status_code == 200
    wb_empty = openpyxl.load_workbook(io.BytesIO(empty_xlsx.content))
    assert "Candidate Results" in wb_empty.sheetnames

    async def seed_questions_and_submission():
        async with AsyncSessionLocal() as db:
            # Seed 44 global (unscoped) questions + 100 institute-scoped questions
            for idx in range(44):
                db.add(
                    Question(
                        institute_id=None,
                        question_text=f"Global Q{idx + 1}",
                        option_a="GA",
                        option_b="GB",
                        option_c="GC",
                        option_d="GD",
                        correct_option="A",
                    )
                )
            inst_q_ids = []
            for idx in range(100):
                q = Question(
                    institute_id=inst_id,
                    question_text=f"Private Q{idx + 1}",
                    option_a="PA",
                    option_b="PB",
                    option_c="PC",
                    option_d="PD",
                    correct_option="B",
                )
                db.add(q)
                await db.flush()
                inst_q_ids.append(q.id)

            stu = Student(
                institute_id=inst_id,
                roll_no="TT-REG-01",
                name="Amit Sharma",
                email="amit.reg@example.com",
            )
            db.add(stu)
            await db.flush()

            sess = ExamSession(
                institute_id=inst_id,
                student_id=stu.id,
                ip_address="127.0.0.1",
                location="Target Topper Regression",
                start_time=datetime.now(timezone.utc),
                end_time=datetime.now(timezone.utc),
                status="COMPLETED",
                trust_score=100.0,
            )
            db.add(sess)
            await db.flush()

            # Student solves only 60 out of 100 (all 60 correct)
            for qid in inst_q_ids[:60]:
                db.add(
                    Response(
                        institute_id=inst_id,
                        session_id=sess.id,
                        student_id=stu.id,
                        question_id=qid,
                        selected_option="B",
                    )
                )
            await db.commit()
            return stu.id, sess.id

    stu_id, sess_id = asyncio.run(seed_questions_and_submission())

    # Student fetches questions: must get 100 private questions, never 144
    stu_token = create_access_token(
        {
            "sub": "TT-REG-01",
            "role": "student",
            "student_id": stu_id,
            "session_id": sess_id,
            "institute_id": inst_id,
            "roll_no": "TT-REG-01",
            "candidate_name": "Amit Sharma",
        }
    )
    q_res = client.get(
        "/api/exam/questions",
        headers={"Authorization": f"Bearer {stu_token}"},
    )
    assert q_res.status_code == 200
    qs = q_res.json()
    assert len(qs) == 100
    assert all(len(item["options"]) == 4 for item in qs)

    # Coaching submissions: must report total_questions=100 (NOT 144), answered=60, score_percentage=60.0 (NOT 100.0)
    subs_res = client.get("/api/exam/admin/coaching-submissions", headers=inst_hdr)
    assert subs_res.status_code == 200, subs_res.text
    rows = subs_res.json()
    assert len(rows) == 1
    assert rows[0]["total_questions"] == 100
    assert rows[0]["answered_count"] == 60
    assert rows[0]["correct_count"] == 60
    assert rows[0]["score_percentage"] == 60.0

    # Excel export downloads valid XLSX with accurate row values
    xlsx_res = client.get("/api/exam/admin/export-coaching-results", headers=inst_hdr)
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    ws = wb["Candidate Results"]
    headers = [cell.value for cell in ws[1]]
    first_row = [cell.value for cell in ws[2]]
    row_dict = dict(zip(headers, first_row))
    assert row_dict["Total Questions"] == 100
    assert row_dict["Questions Answered"] == 60
    assert row_dict["Correct Answers (Score)"] == 60
    assert row_dict["Score Percentage (%)"] == 60.0

    admin_xlsx = client.get("/api/admin/export", headers=inst_hdr)
    assert admin_xlsx.status_code == 200
    wb_admin = openpyxl.load_workbook(io.BytesIO(admin_xlsx.content))
    assert len(wb_admin.sheetnames) >= 1


def test_institute_registrations_and_live_cockpit_trust_score_drops(client):
    import asyncio

    # 1. Public self-registration must be BLOCKED; only Super Admin can create institutes
    anon_pub = client.post(
        "/api/auth/register-institute",
        json={
            "name": "Unauthorized Public Academy",
            "username": "unauthpub1",
            "password": "Password123",
        },
    )
    assert anon_pub.status_code in (401, 403), anon_pub.text

    sa_hdr = _super_admin_headers(client)
    pub = client.post(
        "/api/auth/register-institute",
        headers=sa_hdr,
        json={
            "name": "Bright Future Academy",
            "username": "brightfuture",
            "password": "Password123",
            "contact_person": "Rakesh Verma",
        },
    )
    assert pub.status_code == 201, pub.text
    assert pub.json()["test_limit"] == 0

    login_pub = client.post(
        "/api/auth/admin-login",
        json={"username": "brightfuture", "password": "Password123"},
    )
    assert login_pub.status_code == 200, login_pub.text
    inst_id = login_pub.json()["institute_id"]
    inst_hdr = {"Authorization": f"Bearer {login_pub.json()['access_token']}"}

    # Regular coaching admin cannot create new institutes either
    non_sa = client.post(
        "/api/auth/register-institute",
        headers=inst_hdr,
        json={"name": "Rogue Sub Academy", "username": "roguesub", "password": "Password123"},
    )
    assert non_sa.status_code == 403, non_sa.text

    # 2. Super Admin creation with special chars / similar slug must not collide
    a1 = client.post(
        "/api/admin/institutes",
        headers=sa_hdr,
        json={"name": "Bright!!", "username": "bright_bang1", "password": "Password123"},
    )
    a2 = client.post(
        "/api/admin/institutes",
        headers=sa_hdr,
        json={"name": "Bright??", "username": "bright_bang2", "password": "Password123"},
    )
    assert a1.status_code == 201, a1.text
    assert a2.status_code == 201, a2.text
    assert a1.json()["code"] != a2.json()["code"]

    # 3. Live violations (phone, looking away, multiple faces, screenshot) drop DB & cockpit trustScore below 100
    async def seed_live_student():
        async with AsyncSessionLocal() as db:
            stu = Student(
                institute_id=inst_id,
                roll_no="LIVE-01",
                name="Priya Singh",
                email="priya.live@example.com",
            )
            db.add(stu)
            await db.flush()
            sess = ExamSession(
                institute_id=inst_id,
                student_id=stu.id,
                ip_address="127.0.0.1",
                start_time=datetime.now(timezone.utc),
                status="IN_PROGRESS",
                trust_score=100.0,
            )
            db.add(sess)
            await db.commit()
            return stu.id, sess.id

    stu_id, sess_id = asyncio.run(seed_live_student())
    stu_token = create_access_token(
        {
            "sub": "LIVE-01",
            "role": "student",
            "student_id": stu_id,
            "session_id": sess_id,
            "institute_id": inst_id,
            "roll_no": "LIVE-01",
            "candidate_name": "Priya Singh",
        }
    )
    stu_hdr = {"Authorization": f"Bearer {stu_token}"}

    for evt in ("LOOKING_AWAY", "MULTIPLE_FACES", "MOBILE_PHONE_DETECTED", "SCREENSHOT_ATTEMPT"):
        tr = client.post(
            "/api/tracking/events",
            headers=stu_hdr,
            json={"event_type": evt, "message": f"Detected {evt}"},
        )
        assert tr.status_code == 200, f"{evt}: {tr.text}"
        assert tr.json()["trust_score"] < 100.0

        vr = client.post(
            "/api/v1/proctor/violation-log",
            headers=stu_hdr,
            json={
                "candidateId": "LIVE-01",
                "examId": "ALL",
                "sessionId": str(sess_id),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "violationType": evt,
                "confidence": 0.95,
            },
        )
        assert vr.status_code in (200, 201), f"proctor {evt}: {vr.text}"
        assert vr.json()["verifiedTrustScore"] < 100.0

    matrix_res = client.get("/api/v1/invigilator/ALL/matrix", headers=inst_hdr)
    assert matrix_res.status_code == 200
    candidates = matrix_res.json()["candidates"]
    matching = [c for c in candidates if str(c["sessionId"]) == str(sess_id)]
    assert len(matching) == 1
    assert matching[0]["trustScore"] < 100.0
    assert matching[0]["latestViolation"] == "SCREENSHOT_ATTEMPT"


def test_max_attempt_questions_50_of_100_enforcement_and_scoring(client):
    import asyncio

    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Choice Limit Academy", "username": "choicelimit1", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    inst_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "choicelimit1", "password": "Password123"},
    ).json()["access_token"]
    inst_hdr = {"Authorization": f"Bearer {inst_tok}"}

    pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=inst_hdr,
        json={
            "coaching_name": "Choice Limit Academy",
            "exam_title": "Any 50 Out Of 100",
            "duration_minutes": 60,
            "max_attempt_questions": 50,
        },
    )
    assert pub.status_code == 200, pub.text
    assert "max_attempt=50" in pub.json()["shareable_url"]

    async def seed_bank_and_student():
        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            ex = (await db.execute(select(Exam).where(Exam.slug == pub.json()["slug"]))).scalar_one()
            q_ids = []
            for idx in range(100):
                q = Question(
                    institute_id=inst_id,
                    exam_id=ex.id,
                    question_text=f"Choice Q{idx + 1}",
                    option_a="A1",
                    option_b="B1",
                    option_c="C1",
                    option_d="D1",
                    correct_option="A",
                )
                db.add(q)
                await db.flush()
                q_ids.append(q.id)
            stu = Student(
                institute_id=inst_id,
                roll_no="CHOICE-01",
                name="Neha Gupta",
                email="neha.choice@example.com",
            )
            db.add(stu)
            await db.flush()
            sess = ExamSession(
                institute_id=inst_id,
                exam_id=ex.id,
                student_id=stu.id,
                ip_address="127.0.0.1",
                location="Choice Limit Academy",
                start_time=datetime.now(timezone.utc),
                status="IN_PROGRESS",
                trust_score=100.0,
            )
            db.add(sess)
            await db.commit()
            return ex.id, stu.id, sess.id, q_ids

    ex_id, stu_id, sess_id, q_ids = asyncio.run(seed_bank_and_student())
    stu_tok = create_access_token(
        {
            "sub": "CHOICE-01",
            "role": "student",
            "student_id": stu_id,
            "session_id": sess_id,
            "exam_id": ex_id,
            "institute_id": inst_id,
            "roll_no": "CHOICE-01",
            "candidate_name": "Neha Gupta",
            "duration_minutes": 60,
        }
    )
    stu_hdr = {"Authorization": f"Bearer {stu_tok}"}

    # Session status exposes max_attempt_questions = 50 while 100 questions are served
    st_res = client.get("/api/exam/session-status", headers=stu_hdr)
    assert st_res.status_code == 200
    assert st_res.json()["max_attempt_questions"] == 50
    assert len(client.get("/api/exam/questions", headers=stu_hdr).json()) == 100

    # Student answers 50 questions (all correct)
    for qid in q_ids[:50]:
        ans = client.post("/api/exam/answers", headers=stu_hdr, json={"question_id": qid, "selected_option": "A"})
        assert ans.status_code == 200, ans.text

    # 51st distinct question must be rejected
    ans51 = client.post("/api/exam/answers", headers=stu_hdr, json={"question_id": q_ids[50], "selected_option": "A"})
    assert ans51.status_code == 400
    assert "50" in ans51.json()["detail"]

    # Clearing one answer allows answering a different question instead
    clr = client.delete(f"/api/exam/answers/{q_ids[0]}", headers=stu_hdr)
    assert clr.status_code == 200
    ans_swap = client.post("/api/exam/answers", headers=stu_hdr, json={"question_id": q_ids[50], "selected_option": "A"})
    assert ans_swap.status_code == 200

    # Result analysis scores out of 50 (50/50 = 100.0%, NOT 50/100 = 50.0%)
    subs = client.get("/api/exam/admin/coaching-submissions", headers=inst_hdr).json()
    assert len(subs) == 1
    assert subs[0]["total_questions"] == 50
    assert subs[0]["answered_count"] == 50
    assert subs[0]["correct_count"] == 50
    assert subs[0]["score_percentage"] == 100.0


def test_latest_exam_excel_export_excludes_previous_test_students(client):
    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Separate Exam Scope Institute", "username": "sepscope1", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    inst_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "sepscope1", "password": "Password123"},
    ).json()["access_token"]
    inst_hdr = {"Authorization": f"Bearer {inst_tok}"}

    # Publish Test 1 and onboard Student OLD1
    pub1 = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=inst_hdr,
        json={"coaching_name": "Separate Exam Scope Institute", "exam_title": "Yesterday Test 1", "duration_minutes": 45},
    ).json()
    onb1 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Old Student", "roll_no": "SEP-OLD-1", "coaching_name": "Separate Exam Scope Institute", "exam_id": pub1["slug"]},
    )
    assert onb1.status_code == 200, onb1.text

    # Publish Test 2 (newly generated today) and onboard NEW2 (plus re-onboard SEP-OLD-1 into Test 2 cleanly!)
    pub2 = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=inst_hdr,
        json={"coaching_name": "Separate Exam Scope Institute", "exam_title": "Today Test 2", "duration_minutes": 45},
    ).json()

    # Before anyone joins Test 2, latest_only=true returns 0 candidates (NOT Old Student from Test 1!)
    empty_latest = client.get("/api/exam/admin/coaching-submissions?latest_only=true", headers=inst_hdr)
    assert empty_latest.status_code == 200
    assert empty_latest.json() == []

    onb2 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "New Student", "roll_no": "SEP-NEW-2", "coaching_name": "Separate Exam Scope Institute", "exam_id": pub2["slug"]},
    )
    assert onb2.status_code == 200, onb2.text

    # Latest exam submissions & Excel must contain ONLY SEP-NEW-2
    subs_latest = client.get("/api/exam/admin/coaching-submissions?latest_only=true", headers=inst_hdr).json()
    assert len(subs_latest) == 1
    assert subs_latest[0]["roll_no"] == "SEP-NEW-2"

    xlsx_latest = client.get(
        f"/api/exam/admin/export-coaching-results?exam_id={pub2['exam_id']}",
        headers=inst_hdr,
    )
    assert xlsx_latest.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_latest.content))
    ws = wb["Candidate Results"]
    exported_rolls = [ws.cell(row=r, column=1).value for r in range(2, ws.max_row + 1)]
    assert exported_rolls == ["SEP-NEW-2"]


def test_batch_answer_submit_50_and_duplicate_roll_no_across_institutes(client):
    import asyncio

    sa_hdr = _super_admin_headers(client)
    i1 = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Institute Alpha Roll", "username": "alpharoll1", "password": "Password123"},
    ).json()
    i2 = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Institute Beta Roll", "username": "betaroll2", "password": "Password123"},
    ).json()
    for iid in (i1["id"], i2["id"]):
        client.patch(
            f"/api/super-admin/institutes/{iid}/credits",
            headers=sa_hdr,
            json={"operation": "ADD_CREDITS", "amount": 50},
        )

    tok1 = client.post("/api/auth/admin-login", json={"username": "alpharoll1", "password": "Password123"}).json()["access_token"]
    tok2 = client.post("/api/auth/admin-login", json={"username": "betaroll2", "password": "Password123"}).json()["access_token"]
    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}

    pub1 = client.post("/api/exam/admin/publish-coaching-exam", headers=h1, json={"coaching_name": "Institute Alpha Roll", "exam_title": "Alpha Exam", "duration_minutes": 60}).json()
    pub2 = client.post("/api/exam/admin/publish-coaching-exam", headers=h2, json={"coaching_name": "Institute Beta Roll", "exam_title": "Beta Exam", "duration_minutes": 60}).json()

    # Seed 50 questions for Institute Alpha
    async def seed_50():
        async with AsyncSessionLocal() as db:
            q_ids = []
            for idx in range(50):
                q = Question(
                    institute_id=i1["id"],
                    question_text=f"Batch Q{idx + 1}",
                    option_a="A1",
                    option_b="B1",
                    option_c="C1",
                    option_d="D1",
                    correct_option="A",
                )
                db.add(q)
                await db.flush()
                q_ids.append(q.id)
            await db.commit()
            return q_ids

    q_ids = asyncio.run(seed_50())

    # Both Institute Alpha and Institute Beta onboard a student with identical roll_no "01"
    s1 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Rohan Alpha", "roll_no": "01", "coaching_name": "Institute Alpha Roll", "exam_id": pub1["slug"]},
    )
    assert s1.status_code == 200, s1.text
    s2 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Sohan Beta", "roll_no": "01", "coaching_name": "Institute Beta Roll", "exam_id": pub2["slug"]},
    )
    assert s2.status_code == 200, s2.text

    stu1_hdr = {"Authorization": f"Bearer {s1.json()['access_token']}"}
    batch_res = client.post(
        "/api/exam/answers/batch",
        headers=stu1_hdr,
        json={"answers": [{"question_id": qid, "selected_option": "A"} for qid in q_ids]},
    )
    assert batch_res.status_code == 200, batch_res.text
    assert batch_res.json()["saved_count"] == 50

    end_res = client.post("/api/exam/timestamp?event=EXAM_END", headers=stu1_hdr)
    assert end_res.status_code == 200
    end_json = end_res.json()
    assert end_json["result"] is not None
    assert end_json["result"]["results_published"] is True
    assert end_json["result"]["answered_count"] == 50
    assert end_json["result"]["correct_count"] == 50
    assert end_json["result"]["wrong_count"] == 0
    assert end_json["result"]["percentage"] == 100.0
    assert end_json["result"]["passed"] is True
    assert len(end_json["result"]["question_breakdown"]) == 50
    assert end_json["result"]["question_breakdown"][0]["status"] == "CORRECT"
    assert end_json["result"]["question_breakdown"][0]["your_option"] == "A"

    status_after = client.get("/api/exam/session-status", headers=stu1_hdr).json()
    assert status_after["is_submitted"] is True
    assert status_after["result"]["score"] == end_json["result"]["score"]

    # Re-entering same submitted exam must return 409 AND still return instant result scorecard!
    reopen = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Rohan Alpha", "roll_no": "01", "coaching_name": "Institute Alpha Roll", "exam_id": pub1["slug"]},
    )
    assert reopen.status_code == 409
    assert reopen.json()["result"]["correct_count"] == 50
    assert len(reopen.json()["result"]["question_breakdown"]) == 50

    # Both Alpha and Beta see their own "01" student submission!
    subs1 = client.get(f"/api/exam/admin/coaching-submissions?exam_id={pub1['exam_id']}", headers=h1).json()
    subs2 = client.get(f"/api/exam/admin/coaching-submissions?exam_id={pub2['exam_id']}", headers=h2).json()
    assert len(subs1) == 1
    assert subs1[0]["name"] == "Rohan Alpha"
    assert subs1[0]["answered_count"] == 50
    assert subs1[0]["correct_count"] == 50
    assert len(subs2) == 1
    assert subs2[0]["name"] == "Sohan Beta"

    # Clicking Download Excel in Exam History (synthetic contest_id = 9000 + exam.id) must return 200 XLSX for THAT exam only!
    hist_export = client.get(f"/api/admin/export?contest_id={9000 + pub1['exam_id']}", headers=h1)
    assert hist_export.status_code == 200, hist_export.text
    wb_hist = openpyxl.load_workbook(io.BytesIO(hist_export.content))
    ws_hist = wb_hist["Candidate Results"]
    assert ws_hist.cell(row=2, column=1).value == "01"
    assert ws_hist.cell(row=2, column=2).value == "Rohan Alpha"

    # Synthetic ID for non-existent contest or empty export must also return 200 cleanly (never 500)
    empty_hist = client.get("/api/admin/export?contest_id=9999", headers=h1)
    assert empty_hist.status_code == 200


def test_automatic_violation_warning_dispatch(client):
    sa_hdr = _super_admin_headers(client)
    inst = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "AutoWarn Institute", "username": "autowarn1", "password": "Password123"},
    ).json()
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 20},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "autowarn1", "password": "Password123"},
    ).json()["access_token"]
    pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers={"Authorization": f"Bearer {adm_tok}"},
        json={"coaching_name": "AutoWarn Institute", "exam_title": "AutoWarn Test", "duration_minutes": 30},
    ).json()

    stu = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Warn Student", "roll_no": "AW01", "coaching_name": "AutoWarn Institute", "exam_id": pub["slug"]},
    )
    assert stu.status_code == 200, stu.text
    stu_data = stu.json()
    stu_hdr = {"Authorization": f"Bearer {stu_data['access_token']}"}

    # Proctor violation-log triggers automatic warning payload
    v_res = client.post(
        "/api/v1/proctor/violation-log",
        headers=stu_hdr,
        json={
            "candidateId": str(stu_data.get("student_id") or "1"),
            "examId": str(pub["exam_id"]),
            "timestamp": "2026-12-10T10:00:00Z",
            "violationType": "MOBILE_PHONE_DETECTED",
        },
    )
    assert v_res.status_code == 201, v_res.text
    v_json = v_res.json()
    assert v_json["autoWarningSent"] is True
    assert "mobile phone" in (v_json["autoWarningMessage"] or "").lower()

    # Tracking penalty event triggers automatic warning; non-penalty event does not
    t_warn = client.post(
        "/api/tracking/events",
        headers=stu_hdr,
        json={"event_type": "TAB_SWITCH"},
    )
    assert t_warn.status_code == 200, t_warn.text
    t_warn_json = t_warn.json()
    assert t_warn_json["autoWarningSent"] is True
    assert "tab switching" in (t_warn_json["autoWarningMessage"] or "").lower()

    t_ok = client.post(
        "/api/tracking/events",
        headers=stu_hdr,
        json={"event_type": "CAMERA_STARTED"},
    )
    assert t_ok.status_code == 200, t_ok.text
    assert t_ok.json()["autoWarningSent"] is False
    assert t_ok.json()["autoWarningMessage"] is None


def test_scheduled_exam_window_enforcement(client):
    sa_hdr = _super_admin_headers(client)
    inst = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Schedule Enforce Inst", "username": "schedinst1", "password": "Password123"},
    ).json()
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 20},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "schedinst1", "password": "Password123"},
    ).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}
    now = datetime.now(timezone.utc)

    # 1. Invalid bounds (ends_at <= starts_at) must fail cleanly with 400
    bad_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Schedule Enforce Inst",
            "exam_title": "Bad Window Test",
            "duration_minutes": 60,
            "starts_at": (now + timedelta(hours=2)).isoformat(),
            "ends_at": (now + timedelta(hours=1)).isoformat(),
        },
    )
    assert bad_pub.status_code == 400

    # 2. Future exam (starts in +2h, ends in +3h20m) cannot be started early!
    future_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Schedule Enforce Inst",
            "exam_title": "Morning 8AM Test",
            "duration_minutes": 80,
            "starts_at": (now + timedelta(hours=2)).isoformat(),
            "ends_at": (now + timedelta(hours=3, minutes=20)).isoformat(),
        },
    ).json()
    meta_future = client.get(f"/api/exam/coaching-exam/{future_pub['slug']}").json()
    assert meta_future["status"] == "SCHEDULED"
    assert meta_future["schedule_state"]["allowed"] is False
    assert meta_future["schedule_state"]["state"] == "NOT_STARTED"

    early_try = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Early Student", "roll_no": "SC01", "coaching_name": "Schedule Enforce Inst", "exam_id": future_pub["slug"]},
    )
    assert early_try.status_code == 403
    assert "EXAM_NOT_STARTED" in early_try.json()["detail"]

    # 3. Past/ended exam cannot be started late!
    ended_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Schedule Enforce Inst",
            "exam_title": "Closed 920AM Test",
            "duration_minutes": 80,
            "starts_at": (now - timedelta(hours=3)).isoformat(),
            "ends_at": (now - timedelta(minutes=10)).isoformat(),
        },
    ).json()
    meta_ended = client.get(f"/api/exam/coaching-exam/{ended_pub['slug']}").json()
    assert meta_ended["schedule_state"]["allowed"] is False
    assert meta_ended["schedule_state"]["state"] == "ENDED"

    late_try = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Late Student", "roll_no": "SC02", "coaching_name": "Schedule Enforce Inst", "exam_id": ended_pub["slug"]},
    )
    assert late_try.status_code == 403
    assert "EXAM_ENDED" in late_try.json()["detail"]

    # 4. Currently open window (started 10m ago, ends in 10m) opens cleanly AND caps remaining_seconds by ends_at
    open_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Schedule Enforce Inst",
            "exam_title": "Live Window Test",
            "duration_minutes": 80,
            "starts_at": (now - timedelta(minutes=10)).isoformat(),
            "ends_at": (now + timedelta(minutes=10)).isoformat(),
        },
    ).json()
    ok_try = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "OnTime Student", "roll_no": "SC03", "coaching_name": "Schedule Enforce Inst", "exam_id": open_pub["slug"]},
    )
    assert ok_try.status_code == 200, ok_try.text
    st_hdr = {"Authorization": f"Bearer {ok_try.json()['access_token']}"}
    sess_status = client.get("/api/exam/session-status", headers=st_hdr).json()
    assert 0 < sess_status["remaining_seconds"] <= 605
    assert sess_status["exam_slug"] == open_pub["slug"]

    # 5. Two different candidates in the SAME institute entering the SAME roll_no must NOT overwrite each other's name/result!
    s_anurag = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Anurag Tiwari", "roll_no": "10", "coaching_name": "Schedule Enforce Inst", "exam_id": open_pub["slug"]},
    )
    assert s_anurag.status_code == 200, s_anurag.text
    s_ravi = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Ravi Kumar", "roll_no": "10", "coaching_name": "Schedule Enforce Inst", "exam_id": open_pub["slug"]},
    )
    assert s_ravi.status_code == 200, s_ravi.text
    subs = client.get(f"/api/exam/admin/coaching-submissions?exam_id={open_pub['exam_id']}", headers=adm_hdr).json()
    names = [row["name"] for row in subs]
    assert "Anurag Tiwari" in names
    assert "Ravi Kumar" in names


def test_shared_coaching_student_email_password_login_and_unified_portal(client):
    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Target Topper Portal Test", "username": "targetportal", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "targetportal", "password": "Password123"},
    ).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

    # 1. Coaching admin usage exposes shared_student_email and public listing includes it
    usage_res = client.get("/api/admin/usage", headers=adm_hdr)
    assert usage_res.status_code == 200, usage_res.text
    shared_email = usage_res.json()["shared_student_email"]
    assert shared_email.endswith("@student.examguard.in")
    initial_used = usage_res.json()["tests_used"]

    public_list = client.get("/api/auth/coaching-student-emails").json()
    assert any(item["shared_student_email"] == shared_email for item in public_list)

    # 2. Publish a past/open exam, onboard student via open link, answer a question (even without calling /end-exam)
    now = datetime.now(timezone.utc)
    past_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Target Topper Portal Test",
            "exam_title": "Past Link History Exam",
            "duration_minutes": 45,
            "starts_at": (now - timedelta(hours=3)).isoformat(),
            "ends_at": (now - timedelta(minutes=5)).isoformat(),
        },
    ).json()
    live_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Target Topper Portal Test",
            "exam_title": "Live Scheduled Exam Now",
            "duration_minutes": 60,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=55)).isoformat(),
        },
    ).json()
    up_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Target Topper Portal Test",
            "exam_title": "Upcoming Tomorrow Exam",
            "duration_minutes": 60,
            "starts_at": (now + timedelta(hours=2)).isoformat(),
            "ends_at": (now + timedelta(hours=3)).isoformat(),
        },
    ).json()

    async def seed_past_attempt():
        async with AsyncSessionLocal() as db:
            q1 = Question(
                institute_id=inst_id,
                exam_id=past_pub["exam_id"],
                question_text="2 + 2 = ?",
                option_a="4",
                option_b="5",
                option_c="6",
                option_d="3",
                correct_option="A",
            )
            db.add(q1)
            await db.flush()
            stu = Student(
                institute_id=inst_id,
                roll_no="TT-77",
                name="Anurag Portal",
                email="anurag.link@example.com",
            )
            db.add(stu)
            await db.flush()
            sess = ExamSession(
                institute_id=inst_id,
                exam_id=past_pub["exam_id"],
                student_id=stu.id,
                ip_address="127.0.0.1",
                location="Portal Test",
                start_time=now - timedelta(hours=2),
                end_time=None,
                status="IN_PROGRESS",
                trust_score=98.0,
            )
            db.add(sess)
            await db.flush()
            db.add(
                Response(
                    student_id=stu.id,
                    session_id=sess.id,
                    question_id=q1.id,
                    selected_option="A",
                )
            )
            await db.commit()

    asyncio.run(seed_past_attempt())

    # 3. Linking existing unpassworded student works and blocks another student trying to hijack same roll number
    hijack = client.post(
        "/api/auth/student-register-password",
        json={
            "coaching_email": shared_email,
            "name": "Different Person",
            "roll_no": "TT-77",
            "password": "OtherPassword123",
        },
    )
    assert hijack.status_code == 409

    reg = client.post(
        "/api/auth/student-register-password",
        json={
            "coaching_email": shared_email,
            "name": "Anurag Portal",
            "roll_no": "TT-77",
            "password": "MySecretPassword123",
        },
    )
    assert reg.status_code == 200, reg.text
    assert reg.json()["redirect_url"] == "student-dashboard.html"

    # Login with shared coaching email + roll_no + personal password (must NOT consume credits)
    login = client.post(
        "/api/auth/student-password-login",
        json={
            "email": shared_email,
            "roll_no": "TT-77",
            "password": "MySecretPassword123",
        },
    )
    assert login.status_code == 200, login.text
    stu_tok = login.json()["access_token"]
    stu_hdr = {"Authorization": f"Bearer {stu_tok}"}

    usage_after = client.get("/api/admin/usage", headers=adm_hdr).json()
    assert usage_after["tests_used"] == initial_used

    # 4. Portal summary shows open SCHEDULED exam in exams_available, future in exams_upcoming, and historical score in completed_sessions
    summary = client.get("/api/exam/student/portal-summary", headers=stu_hdr).json()
    assert summary["shared_student_email"] == shared_email
    avail_ids = {ex["id"] for ex in summary["exams_available"]}
    up_ids = {ex["id"] for ex in summary["exams_upcoming"]}
    assert live_pub["exam_id"] in avail_ids
    assert up_pub["exam_id"] in up_ids
    assert len(summary["completed_sessions"]) == 1
    assert summary["completed_sessions"][0]["correct_count"] == 1
    assert summary["completed_sessions"][0]["percentage"] == 100.0
    assert len(summary["completed_sessions"][0]["question_breakdown"]) == 1

    # 5. Student results endpoint also includes the linked historical session
    results = client.get("/api/exam/student/results", headers=stu_hdr).json()
    assert len(results) == 1
    assert results[0]["exam_title"] == "Past Link History Exam"
    assert results[0]["correct_count"] == 1
    assert results[0]["percentage"] == 100.0

    # 6. Even if Exam.results_published was False in DB, submitting EXAM_END still returns instant student result
    async def mark_unpublished_and_seed_new():
        async with AsyncSessionLocal() as db:
            ex_live = await db.get(Exam, live_pub["exam_id"])
            ex_live.results_published = False
            q2 = Question(
                institute_id=inst_id,
                exam_id=live_pub["exam_id"],
                question_text="5 + 5 = ?",
                option_a="10",
                option_b="12",
                option_c="11",
                option_d="9",
                correct_option="A",
            )
            db.add(q2)
            await db.commit()
            return q2.id

    q2_id = asyncio.run(mark_unpublished_and_seed_new())
    start_res = client.post(f"/api/exam/student/exams/{live_pub['exam_id']}/start", headers=stu_hdr)
    assert start_res.status_code == 200, start_res.text
    run_hdr = {"Authorization": f"Bearer {start_res.json()['access_token']}"}
    assert client.post("/api/exam/answers", headers=run_hdr, json={"question_id": q2_id, "selected_option": "A"}).status_code == 200
    end_res = client.post("/api/exam/timestamp?event=EXAM_END", headers=run_hdr)
    assert end_res.status_code == 200, end_res.text
    res_obj = end_res.json()["result"]
    assert res_obj is not None
    assert res_obj["results_published"] is True
    assert res_obj["correct_count"] == 1
    assert res_obj["percentage"] == 100.0
    assert res_obj["question_breakdown"][0]["question"] == "5 + 5 = ?"
    assert res_obj["question_breakdown"][0]["your_option"] == "A"

    # 7. REST heartbeat fallback persists thumbnail & trust score to cockpit matrix even without WebSocket
    hb = client.post(
        "/api/v1/invigilator/heartbeat",
        headers=run_hdr,
        json={
            "examId": live_pub["slug"],
            "trustScore": 88.5,
            "thumbnailBase64": "data:image/webp;base64,UklGRh4AAABXRUJQVlA4",
        },
    )
    assert hb.status_code == 200, hb.text
    matrix = client.get(f"/api/v1/invigilator/{live_pub['slug']}/matrix", headers=adm_hdr)
    assert matrix.status_code == 200, matrix.text
    cands = matrix.json()["candidates"]
    assert any(c.get("thumbnailBase64") == "data:image/webp;base64,UklGRh4AAABXRUJQVlA4" for c in cands)


def test_frozen_terminated_and_low_trust_sessions_cannot_restart_via_link(client):
    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Anti Reentry Security Inst", "username": "antireentry1", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "antireentry1", "password": "Password123"},
    ).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

    now = datetime.now(timezone.utc)
    pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Anti Reentry Security Inst",
            "exam_title": "Strict Lock Exam",
            "duration_minutes": 60,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=55)).isoformat(),
        },
    ).json()

    async def seed_q():
        async with AsyncSessionLocal() as db:
            q = Question(
                institute_id=inst_id,
                exam_id=pub["exam_id"],
                question_text="Lock check Q1",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_option="A",
            )
            db.add(q)
            await db.commit()
            return q.id

    qid = asyncio.run(seed_q())

    # 1. Student onboards with device_id
    onb1 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={
            "name": "Cheater Kumar",
            "roll_no": "CH-01",
            "coaching_name": "Anti Reentry Security Inst",
            "exam_id": pub["slug"],
            "device_id": "dev-phone-991",
        },
    )
    assert onb1.status_code == 200, onb1.text
    sid = onb1.json()["session_id"]
    stu_hdr = {"Authorization": f"Bearer {onb1.json()['access_token']}"}

    # Drop trust score via violation log (< 85) and verify device cannot switch to fake roll
    v1 = client.post(
        "/api/v1/proctor/violation-log",
        headers=stu_hdr,
        json={
            "candidateId": "CH-01",
            "examId": pub["slug"],
            "sessionId": str(sid),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "violationType": "MOBILE_PHONE_DETECTED",
            "currentScore": 75.0,
        },
    )
    assert v1.status_code == 201, v1.text
    fake_while_flagged = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={
            "name": "Fake Person",
            "roll_no": "CH-FAKE",
            "coaching_name": "Anti Reentry Security Inst",
            "exam_id": pub["slug"],
            "device_id": "dev-phone-991",
        },
    )
    assert fake_while_flagged.status_code == 403
    assert "SESSION_LOCKED" in fake_while_flagged.json()["detail"]

    # 2. Invigilator FREEZES candidate
    frz = client.post(
        f"/api/v1/invigilator/{pub['slug']}/intervene",
        headers=adm_hdr,
        json={"action": "FREEZE", "sessionId": str(sid), "reason": "Checking secondary phone"},
    )
    assert frz.status_code == 200, frz.text

    # Frozen session blocks /answers, reports is_frozen on /session-status, and blocks link re-entry
    assert client.post("/api/exam/answers", headers=stu_hdr, json={"question_id": qid, "selected_option": "A"}).status_code == 403
    assert client.get("/api/exam/session-status", headers=stu_hdr).json()["is_frozen"] is True
    for payload in [
        {"name": "Cheater Kumar", "roll_no": "CH-01", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"], "device_id": "dev-phone-991"},
        {"name": "Fake Name", "roll_no": "CH-01", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"]},
        {"name": "Another Fake", "roll_no": "CH-999", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"], "device_id": "dev-phone-991"},
    ]:
        blk = client.post("/api/auth/coaching-candidate-onboard", json=payload)
        assert blk.status_code == 403, blk.text
        assert "SESSION_FROZEN" in blk.json()["detail"]

    # 3. Invigilator UNFREEZES candidate -> same student can resume cleanly with reduced trust score
    unfrz = client.post(
        f"/api/v1/invigilator/{pub['slug']}/intervene",
        headers=adm_hdr,
        json={"action": "UNFREEZE", "sessionId": str(sid)},
    )
    assert unfrz.status_code == 200, unfrz.text
    resumed = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Cheater Kumar", "roll_no": "CH-01", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"], "device_id": "dev-phone-991"},
    )
    assert resumed.status_code == 200, resumed.text
    st_after = client.get("/api/exam/session-status", headers={"Authorization": f"Bearer {resumed.json()['access_token']}"}).json()
    assert st_after["is_frozen"] is False
    assert st_after["trust_score"] == 75.0

    # 4. Invigilator TERMINATES candidate -> permanently locked even with fake name/roll/no device_id
    term = client.post(
        f"/api/v1/invigilator/{pub['slug']}/intervene",
        headers=adm_hdr,
        json={"action": "TERMINATE", "sessionId": str(sid), "reason": "Caught cheating"},
    )
    assert term.status_code == 200, term.text
    assert client.get("/api/exam/session-status", headers=stu_hdr).json()["is_terminated"] is True
    for payload in [
        {"name": "Cheater Kumar", "roll_no": "CH-01", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"], "device_id": "dev-phone-991"},
        {"name": "Imposter", "roll_no": "CH-01", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"]},
        {"name": "New Roll Fake", "roll_no": "CH-888", "coaching_name": "Anti Reentry Security Inst", "exam_id": pub["slug"], "device_id": "dev-phone-991"},
    ]:
        blk = client.post("/api/auth/coaching-candidate-onboard", json=payload)
        assert blk.status_code == 403, blk.text
        assert "SESSION_TERMINATED" in blk.json()["detail"]


def test_student_dashboard_moves_expired_exam_to_past_and_blocks_restart(client):
    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Time Window Portal Inst", "username": "twportal1", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "twportal1", "password": "Password123"},
    ).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}
    usage = client.get("/api/admin/usage", headers=adm_hdr).json()
    shared_email = usage["shared_student_email"]

    now = datetime.now(timezone.utc)
    past_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Time Window Portal Inst",
            "exam_title": "Expired Morning Exam",
            "duration_minutes": 45,
            "starts_at": (now - timedelta(hours=3)).isoformat(),
            "ends_at": (now - timedelta(minutes=2)).isoformat(),
        },
    ).json()
    live_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Time Window Portal Inst",
            "exam_title": "Active Current Exam",
            "duration_minutes": 60,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=50)).isoformat(),
        },
    ).json()
    up_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Time Window Portal Inst",
            "exam_title": "Future Evening Exam",
            "duration_minutes": 60,
            "starts_at": (now + timedelta(hours=2)).isoformat(),
            "ends_at": (now + timedelta(hours=3)).isoformat(),
        },
    ).json()

    reg = client.post(
        "/api/auth/student-register-password",
        json={
            "coaching_email": shared_email,
            "name": "Portal Watcher",
            "roll_no": "TW-01",
            "password": "Password123",
        },
    )
    assert reg.status_code == 200, reg.text
    stu_hdr = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    summary = client.get("/api/exam/student/portal-summary", headers=stu_hdr).json()
    avail_ids = {x["id"] for x in summary["exams_available"]}
    up_ids = {x["id"] for x in summary["exams_upcoming"]}
    past_ids = {x["id"] for x in summary["exams_past"]}
    ongoing_ids = {x["id"] for x in summary["exams_ongoing"]}

    assert live_pub["exam_id"] in avail_ids
    assert up_pub["exam_id"] in up_ids
    assert past_pub["exam_id"] in past_ids
    assert past_pub["exam_id"] not in avail_ids
    assert past_pub["exam_id"] not in ongoing_ids

    past_card = next(x for x in summary["exams_past"] if x["id"] == past_pub["exam_id"])
    assert past_card["is_time_over"] is True
    assert past_card["display_status"] == "TIME_OVER"

    # Attempting to start the expired exam from student dashboard is rejected with 403 EXAM_ENDED
    try_past = client.post(f"/api/exam/student/exams/{past_pub['exam_id']}/start", headers=stu_hdr)
    assert try_past.status_code == 403, try_past.text
    assert "EXAM_ENDED" in try_past.json()["detail"]

    # Attempting to start the upcoming exam early is also rejected with 403 EXAM_NOT_STARTED
    try_up = client.post(f"/api/exam/student/exams/{up_pub['exam_id']}/start", headers=stu_hdr)
    assert try_up.status_code == 403, try_up.text
    assert "EXAM_NOT_STARTED" in try_up.json()["detail"]


def test_cockpit_selectable_exams_and_per_exam_student_isolation(client):
    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Cockpit Selector Inst", "username": "cockpitinst1", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "cockpitinst1", "password": "Password123"},
    ).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

    now = datetime.now(timezone.utc)
    math_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Cockpit Selector Inst",
            "exam_title": "Math Batch Live",
            "duration_minutes": 60,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=55)).isoformat(),
        },
    ).json()
    phys_pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Cockpit Selector Inst",
            "exam_title": "Physics Batch Live",
            "duration_minutes": 60,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=55)).isoformat(),
        },
    ).json()

    s1 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Math Student", "roll_no": "M-01", "coaching_name": "Cockpit Selector Inst", "exam_id": math_pub["slug"]},
    ).json()
    s2 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Physics Student", "roll_no": "P-01", "coaching_name": "Cockpit Selector Inst", "exam_id": phys_pub["slug"]},
    ).json()

    assert client.post(
        "/api/v1/invigilator/heartbeat",
        headers={"Authorization": f"Bearer {s1['access_token']}"},
        json={"examId": math_pub["slug"], "trustScore": 100.0},
    ).status_code == 200
    assert client.post(
        "/api/v1/invigilator/heartbeat",
        headers={"Authorization": f"Bearer {s2['access_token']}"},
        json={"examId": phys_pub["slug"], "trustScore": 95.0},
    ).status_code == 200

    exams_res = client.get("/api/v1/invigilator/exams", headers=adm_hdr)
    assert exams_res.status_code == 200, exams_res.text
    exams_map = {e["slug"]: e for e in exams_res.json()["exams"]}
    assert math_pub["slug"] in exams_map
    assert phys_pub["slug"] in exams_map
    assert exams_map[math_pub["slug"]]["live_count"] >= 1
    assert exams_map[phys_pub["slug"]]["live_count"] >= 1

    math_matrix = client.get(f"/api/v1/invigilator/{math_pub['slug']}/matrix", headers=adm_hdr).json()["candidates"]
    phys_matrix = client.get(f"/api/v1/invigilator/{phys_pub['slug']}/matrix", headers=adm_hdr).json()["candidates"]

    assert [c["rollNo"] for c in math_matrix] == ["M-01"]
    assert math_matrix[0]["examId"] == math_pub["slug"]
    assert [c["rollNo"] for c in phys_matrix] == ["P-01"]
    assert phys_matrix[0]["examId"] == phys_pub["slug"]


def test_clearing_question_bank_preserves_prior_exam_questions_and_scores(client):
    sa_hdr = _super_admin_headers(client)
    inst_res = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Preserve Bank History Inst", "username": "preservehist1", "password": "Password123"},
    )
    assert inst_res.status_code == 201, inst_res.text
    inst_id = inst_res.json()["id"]
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 50},
    )
    adm_tok = client.post(
        "/api/auth/admin-login",
        json={"username": "preservehist1", "password": "Password123"},
    ).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

    # 1. Upload 5 Sanskrit questions into shared bank and publish Exam 1
    sanskrit_qs = [
        {"question_text": f"Sanskrit Q{i+1}", "option_a": "A1", "option_b": "B1", "option_c": "C1", "option_d": "D1", "correct_option": "A"}
        for i in range(5)
    ]
    assert client.post("/api/exam/admin/questions/bulk", headers=adm_hdr, json=sanskrit_qs).status_code == 200
    now = datetime.now(timezone.utc)
    ex1 = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_hdr,
        json={
            "coaching_name": "Preserve Bank History Inst",
            "exam_title": "Sanskrit Exam 1",
            "duration_minutes": 45,
            "starts_at": (now - timedelta(minutes=5)).isoformat(),
            "ends_at": (now + timedelta(minutes=55)).isoformat(),
        },
    ).json()

    # Student joins Sanskrit Exam 1 and gets 4/5 right
    onb = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Sita Verma", "roll_no": "SK-01", "coaching_name": "Preserve Bank History Inst", "exam_id": ex1["slug"]},
    ).json()
    s1_hdr = {"Authorization": f"Bearer {onb['access_token']}"}
    q_list = client.get("/api/exam/questions", headers=s1_hdr).json()
    assert len(q_list) == 5
    for idx, q in enumerate(q_list):
        ans = "A" if idx < 4 else "B"
        assert client.post("/api/exam/answers", headers=s1_hdr, json={"question_id": q["id"], "selected_option": ans}).status_code == 200
    assert client.post("/api/exam/timestamp?event=EXAM_END", headers=s1_hdr).status_code == 200

    # 2. Teacher clears Question Bank and uploads 5 new Social Science questions + publishes Exam 2
    clr = client.delete("/api/exam/admin/questions/all", headers=adm_hdr)
    assert clr.status_code == 200, clr.text
    social_qs = [
        {"question_text": f"Social Q{i+1}", "option_a": "A2", "option_b": "B2", "option_c": "C2", "option_d": "D2", "correct_option": "B"}
        for i in range(5)
    ]
    assert client.post("/api/exam/admin/questions/bulk", headers=adm_hdr, json=social_qs).status_code == 200
    bank_now = client.get("/api/exam/admin/questions", headers=adm_hdr).json()
    assert len(bank_now) == 5
    assert all(q["question"].startswith("Social Q") for q in bank_now)

    # 3. Prior Sanskrit Exam 1 scores MUST still be 4/5 (80.0%), NOT 0!
    subs1 = client.get(f"/api/exam/admin/coaching-submissions?exam_id={ex1['exam_id']}", headers=adm_hdr).json()
    assert len(subs1) == 1
    assert subs1[0]["total_questions"] == 5
    assert subs1[0]["answered_count"] == 5
    assert subs1[0]["correct_count"] == 4
    assert subs1[0]["score_percentage"] == 80.0

    # Also verify student's own /exam/student/results keeps 80.0%
    stu_res = client.get("/api/exam/student/results", headers=s1_hdr).json()
    assert len(stu_res) == 1
    assert stu_res[0]["correct_count"] == 4
    assert stu_res[0]["percentage"] == 80.0


def test_strict_cockpit_isolation_and_question_deduplication_fixes(client):
    """Verify: (1) unscoped & cross-coaching candidates NEVER appear in another coaching cockpit,
    (2) cleared bank NEVER resurrects global demo questions or duplicates bulk imports, and
    (3) EXAM_END transitions session status cleanly to SUBMITTED."""
    import pytest
    from app.api.invigilator_ws import hub
    from app.core.security import create_access_token
    from app.db.models import ExamSession, Question
    from app.db.session import AsyncSessionLocal

    hub.exam_candidates.clear()
    hub.invigilator_sockets.clear()

    sa_hdr = _super_admin_headers(client)

    # Create 2 separate coaching institutes with credits
    inst_a = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Cockpit Alpha Inst", "username": "cockpit_alpha", "password": "Password123"},
    ).json()
    inst_b = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "Cockpit Beta Inst", "username": "cockpit_beta", "password": "Password123"},
    ).json()
    for iid in (inst_a["id"], inst_b["id"]):
        cr = client.patch(
            f"/api/super-admin/institutes/{iid}/credits",
            headers=sa_hdr,
            json={"operation": "ADD_CREDITS", "amount": 20},
        )
        assert cr.status_code == 200, cr.text

    adm_a_hdr = {"Authorization": f"Bearer {client.post('/api/auth/admin-login', json={'username': 'cockpit_alpha', 'password': 'Password123'}).json()['access_token']}"}
    adm_b_hdr = {"Authorization": f"Bearer {client.post('/api/auth/admin-login', json={'username': 'cockpit_beta', 'password': 'Password123'}).json()['access_token']}"}

    # Seed global demo question + upload duplicate questions for Alpha
    async def seed_global_q():
        async with AsyncSessionLocal() as db:
            db.add(Question(
                institute_id=None,
                exam_id=None,
                question_text="Legacy Unscoped Global CPU Question?",
                option_a="A", option_b="B", option_c="C", option_d="D", correct_option="A",
            ))
            await db.commit()

    asyncio.run(seed_global_q())

    dup_batch = [
        {"question_text": "Alpha Physics Q1", "option_a": "1", "option_b": "2", "option_c": "3", "option_d": "4", "correct_option": "A"},
        {"question_text": "Alpha Physics Q1", "option_a": "1", "option_b": "2", "option_c": "3", "option_d": "4", "correct_option": "A"},
        {"question_text": "Alpha Physics Q2", "option_a": "1", "option_b": "2", "option_c": "3", "option_d": "4", "correct_option": "B"},
    ]
    b1 = client.post("/api/exam/admin/questions/bulk", headers=adm_a_hdr, json=dup_batch).json()
    assert b1["imported_count"] == 2
    assert b1["skipped_count"] == 1
    b2 = client.post("/api/exam/admin/questions/bulk", headers=adm_a_hdr, json=dup_batch).json()
    assert b2["imported_count"] == 0
    assert b2["skipped_count"] == 3
    assert len(client.get("/api/exam/admin/questions", headers=adm_a_hdr).json()) == 2

    # Cleared bank for Beta -> student questions must NOT pull global unscoped CPU question
    assert len(client.get("/api/exam/admin/questions", headers=adm_b_hdr).json()) == 0

    ex_a = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_a_hdr,
        json={"coaching_name": "Cockpit Alpha Inst", "exam_title": "Alpha Live Test", "duration_minutes": 45},
    ).json()
    ex_b = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=adm_b_hdr,
        json={"coaching_name": "Cockpit Beta Inst", "exam_title": "Beta Empty Test", "duration_minutes": 45},
    ).json()

    onb_a = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Alpha Kid", "roll_no": "A-101", "coaching_name": "Cockpit Alpha Inst", "exam_id": ex_a["slug"]},
    ).json()
    onb_b = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Beta Kid", "roll_no": "B-202", "coaching_name": "Cockpit Beta Inst", "exam_id": ex_b["slug"]},
    ).json()

    # Beta student gets 0 questions (NOT legacy global CPU question!)
    assert client.get("/api/exam/questions", headers={"Authorization": f"Bearer {onb_b['access_token']}"}).json() == []

    # Inject an unscoped candidate (institute_id=None) into hub to verify it NEVER leaks to Alpha or Beta
    hub.get_or_create_candidate(
        exam_id="ALL",
        session_id="unscoped-999",
        candidate_id="999",
        roll_no="ORPHAN-999",
        name="Unscoped Ghost Student",
        institute_id=None,
    )

    # Alpha candidate sends heartbeat with generic examId="ALL" -> server pins to ex_a["slug"] & Alpha institute
    client.post(
        "/api/v1/invigilator/heartbeat",
        headers={"Authorization": f"Bearer {onb_a['access_token']}"},
        json={"examId": "ALL", "trustScore": 92.0},
    )

    # Alpha matrix shows ONLY Alpha Kid (never Beta Kid, never Unscoped Ghost)
    mat_a_all = client.get("/api/v1/invigilator/ALL/matrix", headers=adm_a_hdr).json()["candidates"]
    assert {c["rollNo"] for c in mat_a_all} == {"A-101"}

    # Beta matrix shows ONLY Beta Kid (never Alpha Kid, never Unscoped Ghost)
    mat_b_all = client.get("/api/v1/invigilator/ALL/matrix", headers=adm_b_hdr).json()["candidates"]
    assert {c["rollNo"] for c in mat_b_all} == {"B-202"}

    # Beta CANNOT read Alpha's exam matrix or intervene on Alpha's session
    assert client.get(f"/api/v1/invigilator/{ex_a['slug']}/matrix", headers=adm_b_hdr).status_code == 403
    assert client.post(
        f"/api/v1/invigilator/{ex_a['slug']}/intervene",
        headers=adm_b_hdr,
        json={"action": "FREEZE", "sessionId": str(onb_a["session_id"]), "reason": "Cross tenant"},
    ).status_code == 403

    # Also verify non-super-admin coaching token without institute_id is rejected from /ws/invigilator
    bad_inv_token = create_access_token({"sub": "rogue-teacher", "role": "teacher"})
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws/invigilator/ALL?role=invigilator&token={bad_inv_token}") as ws:
            ws.receive_text()

    # Verify Alpha student EXAM_END persists status="SUBMITTED"
    assert client.post(
        "/api/exam/timestamp?event=EXAM_END",
        headers={"Authorization": f"Bearer {onb_a['access_token']}"},
    ).status_code == 200

    async def check_status():
        async with AsyncSessionLocal() as db:
            sess = await db.get(ExamSession, int(onb_a["session_id"]))
            return sess.status, sess.end_time

    st, et = asyncio.run(check_status())
    assert st == "SUBMITTED"
    assert et is not None


def test_coding_contest_supports_c_and_javascript(client):
    """Verify C and JavaScript are enabled end-to-end across schemas, executor, and contest APIs."""
    from app.services.coding_executor import LANGUAGE_RUNTIMES

    assert LANGUAGE_RUNTIMES["c"].file_name == "main.c"
    assert LANGUAGE_RUNTIMES["javascript"].file_name == "main.js"

    sa_hdr = _super_admin_headers(client)
    inst = client.post(
        "/api/super-admin/institutes",
        headers=sa_hdr,
        json={"name": "C and JS Coding Inst", "username": "cjs_inst", "password": "Password123"},
    ).json()
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_hdr,
        json={"operation": "ADD_CREDITS", "amount": 20},
    )
    adm_hdr = {
        "Authorization": f"Bearer {client.post('/api/auth/admin-login', json={'username': 'cjs_inst', 'password': 'Password123'}).json()['access_token']}"
    }

    now = datetime.now(timezone.utc)
    sched = client.put(
        "/api/contest/schedule",
        headers=adm_hdr,
        json={
            "title": "C & JS Coding Test",
            "start_time": (now - timedelta(minutes=10)).isoformat(),
            "end_time": (now + timedelta(minutes=50)).isoformat(),
            "is_published": True,
        },
    )
    assert sched.status_code == 200, sched.text

    test_cases = [
        {"input_data": "2 3", "expected_output": "5", "is_visible": True},
        {"input_data": "10 20", "expected_output": "30", "is_visible": True},
        *[
            {"input_data": f"{i} {i + 1}", "expected_output": str(2 * i + 1), "is_visible": False}
            for i in range(1, 9)
        ],
    ]
    save_res = client.put(
        "/api/contest/problems-admin",
        headers=adm_hdr,
        json={
            "problems": [
                {
                    "title": "Add Two Numbers (C & JS)",
                    "statement": "Print sum of A and B.",
                    "input_format": "Two integers",
                    "output_format": "One integer",
                    "constraints": "1 <= A,B <= 1000",
                    "enabled_languages": ["c", "javascript"],
                    "starter_code_c": "#include <stdio.h>\nint main(){return 0;}",
                    "starter_code_javascript": "const fs = require('fs');\n",
                    "test_cases": test_cases,
                }
            ]
        },
    )
    assert save_res.status_code == 200, save_res.text
    saved_prob = save_res.json()[0]
    assert saved_prob["enabled_languages"] == ["c", "javascript"]
    assert "stdio.h" in saved_prob["starter_code_c"]
    assert "require('fs')" in saved_prob["starter_code_javascript"]

    # Enroll & log in a student via /auth/student-login (with PIN created directly in institute)
    from app.core.security import hash_secret
    from app.db.models import Student
    from app.db.session import AsyncSessionLocal

    async def make_stu():
        async with AsyncSessionLocal() as db:
            db.add(Student(
                institute_id=inst["id"],
                name="JS Coder",
                roll_no="CJS-101",
                email="cjs101@example.com",
                secret_pin=hash_secret("654321"),
                is_pin_used=False,
                status="ACTIVE",
            ))
            await db.commit()

    asyncio.run(make_stu())
    stu_tok = client.post(
        "/api/auth/student-login",
        json={"roll_no": "CJS-101", "pin": "654321"},
    ).json()["access_token"]
    stu_hdr = {"Authorization": f"Bearer {stu_tok}"}

    status_res = client.get("/api/contest/status", headers=stu_hdr)
    assert status_res.status_code == 200, status_res.text
    prob = status_res.json()["problem"]
    assert prob["enabled_languages"] == ["c", "javascript"]
    assert "c" in prob["starter_code"]
    assert "javascript" in prob["starter_code"]

    # Run JavaScript against visible samples (Node.js local fallback in sandbox)
    js_code = (
        "const fs = require('fs');\n"
        "const [a, b] = fs.readFileSync(0, 'utf8').trim().split(/\\s+/).map(Number);\n"
        "console.log(a + b);\n"
    )
    run_res = client.post(
        "/api/contest/run-samples",
        headers=stu_hdr,
        json={"problem_id": prob["id"], "language": "javascript", "source_code": js_code},
    )
    assert run_res.status_code == 200, run_res.text
    body = run_res.json()
    assert body["passed_cases"] == 2
    assert body["total_cases"] == 2
    assert body["score"] == 100.0












