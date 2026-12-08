from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.security import hash_secret
from app.db.models import AuditLog, CodingContest, CodingProblem, CodingTestCase, Institute, Student
from app.db.session import AsyncSessionLocal
from app.services.credit_service import CREDIT_BLOCK_MESSAGE, consume_institute_credit_atomic
from app.services.invite_service import hash_invite_token


def _login_admin(client: TestClient, username: str, password: str) -> dict:
    res = client.post("/api/auth/admin-login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return res.json()


def _create_institute(client: TestClient, sa_h: dict, name: str, username: str, password: str = "instpass123") -> dict:
    res = client.post(
        "/api/super-admin/institutes",
        headers=sa_h,
        json={"name": name, "username": username, "password": password, "email": f"{username}@example.com"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _create_student_and_login(client: TestClient, ia_h: dict, roll_no: str, email: str) -> tuple[dict, dict]:
    s = client.post(
        "/api/admin/students",
        headers=ia_h,
        json={"roll_no": roll_no, "name": f"Student {roll_no}", "email": email},
    )
    assert s.status_code == 201, s.text
    stu = s.json()
    tok = client.post("/api/auth/student-login", json={"roll_no": roll_no, "pin": stu["generated_pin"]})
    assert tok.status_code == 200, tok.text
    data = tok.json()
    return stu, {"Authorization": f"Bearer {data['access_token']}"}


def test_full_credit_lifecycle_super_admin_and_coaching_isolation(client: TestClient):
    sa_h = {"Authorization": f"Bearer {_login_admin(client, 'piyushbarnwal811@gmail.com', 'piyush@123')['access_token']}"}
    inst = _create_institute(client, sa_h, "Credit Coaching One", "creditone")
    inst_b = _create_institute(client, sa_h, "Credit Coaching Two", "credittwo")
    inst_id = inst["id"]

    ia_h = {"Authorization": f"Bearer {_login_admin(client, 'creditone', 'instpass123')['access_token']}"}
    ib_h = {"Authorization": f"Bearer {_login_admin(client, 'credittwo', 'instpass123')['access_token']}"}

    # New coaching defaults to 0 testLimit and 0 testsUsed (Limit Reached)
    usage_init = client.get("/api/admin/usage", headers=ia_h).json()
    assert usage_init["testLimit"] == 0
    assert usage_init["testsUsed"] == 0
    assert usage_init["remainingCredits"] == 0
    assert usage_init["status"] == "Limit Reached"

    # Case 1: Super Admin allocates 100 credits
    add100 = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "ADD_CREDITS", "amount": 100},
    )
    assert add100.status_code == 200
    assert add100.json()["institute"]["testLimit"] == 100
    assert add100.json()["institute"]["remainingCredits"] == 100
    assert add100.json()["institute"]["status"] == "Active"

    # Create MCQ Exam + Student
    ex = client.post(
        "/api/admin/exams",
        headers=ia_h,
        json={"title": "Credit MCQ Test", "exam_mode": "MCQ", "status": "LIVE"},
    ).json()
    _, stu1_h = _create_student_and_login(client, ia_h, "CR101", "cr101@example.com")

    # Dashboard/login alone MUST NOT consume credits
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == 0

    # Case 2 & 3: Student starts MCQ test -> credit decreases by 1
    start1 = client.post(f"/api/exam/student/exams/{ex['id']}/start", headers=stu1_h)
    assert start1.status_code == 200, start1.text
    sess_id_1 = start1.json()["session_id"]

    u1 = client.get("/api/admin/usage", headers=ia_h).json()
    assert u1["testsUsed"] == 1
    assert u1["remainingCredits"] == 99

    # Case 4 & 5: Refresh / reopen active test does NOT consume credit again
    start1_refresh = client.post(f"/api/exam/student/exams/{ex['id']}/start", headers=stu1_h)
    assert start1_refresh.status_code == 200
    assert start1_refresh.json()["session_id"] == sess_id_1
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == 1

    # Also test open-link coaching onboard reuse (1 credit on create, 0 on refresh)
    pub = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=ia_h,
        json={"coaching_name": "Credit Coaching One", "exam_title": "Open Link Exam", "duration_minutes": 30},
    ).json()
    onb1 = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Open Stu", "roll_no": "OPENCR1", "coaching_name": "Credit Coaching One", "exam_id": pub["slug"]},
    )
    assert onb1.status_code == 200
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == 2
    onb1_refresh = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Open Stu", "roll_no": "OPENCR1", "coaching_name": "Credit Coaching One", "exam_id": pub["slug"]},
    )
    assert onb1_refresh.status_code == 200
    assert onb1_refresh.json()["session_id"] == onb1.json()["session_id"]
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == 2

    # Case 6 & 7: Credits reach zero -> subsequent new test blocked with exact 403 message
    client.put(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "SET_LIMIT", "test_limit": 2},
    )
    u_zero = client.get("/api/admin/usage", headers=ia_h).json()
    assert u_zero["remainingCredits"] == 0
    assert u_zero["status"] == "Limit Reached"
    assert u_zero["warningLevel"] == "EXHAUSTED"

    _, stu2_h = _create_student_and_login(client, ia_h, "CR102", "cr102@example.com")
    blocked_zero = client.post(f"/api/exam/student/exams/{ex['id']}/start", headers=stu2_h)
    assert blocked_zero.status_code == 403
    assert blocked_zero.json()["detail"] == CREDIT_BLOCK_MESSAGE

    blocked_open = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={"name": "Open Two", "roll_no": "OPENCR2", "coaching_name": "Credit Coaching One", "exam_id": pub["slug"]},
    )
    assert blocked_open.status_code == 403
    assert blocked_open.json()["detail"] == CREDIT_BLOCK_MESSAGE

    # Case 8: Add credits (active limit > used), set past expiry -> blocked as Expired
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "SET_LIMIT", "test_limit": 500},
    )
    past_date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    exp_res = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "UPDATE_EXPIRY", "plan_expiry": past_date},
    )
    assert exp_res.status_code == 200
    assert exp_res.json()["institute"]["status"] == "Expired"

    blocked_exp = client.post(f"/api/exam/student/exams/{ex['id']}/start", headers=stu2_h)
    assert blocked_exp.status_code == 403
    assert blocked_exp.json()["detail"] == CREDIT_BLOCK_MESSAGE

    # Restore future expiry
    future_date = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%d")
    client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "UPDATE_EXPIRY", "plan_expiry": future_date},
    )

    # Case 9: Super Admin adds 750 credits to 500 -> 1250
    add750 = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "ADD_CREDITS", "amount": 750},
    )
    assert add750.status_code == 200
    assert add750.json()["institute"]["testLimit"] == 1250

    # Case 10: Super Admin sets exact limit = 2000; negative rejected
    set2000 = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "SET_LIMIT", "testLimit": 2000},
    )
    assert set2000.status_code == 200
    assert set2000.json()["institute"]["testLimit"] == 2000

    neg = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "SET_LIMIT", "test_limit": -5},
    )
    assert neg.status_code == 422

    # Low-credit <=15% warning check (e.g. set limit 100 -> used=2? no, reset first or test usage on inst_b)
    client.patch(f"/api/super-admin/institutes/{inst_b['id']}/credits", headers=sa_h, json={"operation": "SET_LIMIT", "test_limit": 20})
    ex_b = client.post("/api/admin/exams", headers=ib_h, json={"title": "B Exam", "exam_mode": "MCQ", "status": "LIVE"}).json()
    _, sb_h = _create_student_and_login(client, ib_h, "BR01", "br01@example.com")
    assert client.post(f"/api/exam/student/exams/{ex_b['id']}/start", headers=sb_h).status_code == 200
    client.patch(f"/api/super-admin/institutes/{inst_b['id']}/credits", headers=sa_h, json={"operation": "SET_LIMIT", "test_limit": 1})
    client.patch(f"/api/super-admin/institutes/{inst_b['id']}/credits", headers=sa_h, json={"operation": "SET_LIMIT", "test_limit": 100})
    # Check 10 used / 10 limit vs 9 remaining out of 10 -> simulate low <=15% using SET_LIMIT
    # Advance inst_b used to 9 via reset/usage or test directly with SET_LIMIT=1:
    # Let's check with 10 total and 9 used directly in DB or multiple exams:
    async def _set_low_usage():
        async with AsyncSessionLocal() as db:
            row = await db.get(Institute, inst_b["id"])
            row.test_limit = 100
            row.tests_used = 88
            await db.commit()
    asyncio.run(_set_low_usage())
    low_u = client.get("/api/admin/usage", headers=ib_h).json()
    assert low_u["remainingCredits"] == 12
    assert low_u["warningLevel"] == "LOW"
    assert "running low" in low_u["warningMessage"]

    # Case 11: Super Admin resets usage (requires confirm=true, preserves testLimit)
    no_confirm = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "RESET_USAGE", "confirm": False},
    )
    assert no_confirm.status_code == 400

    rst = client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=sa_h,
        json={"operation": "RESET_USAGE", "confirm": True},
    )
    assert rst.status_code == 200
    assert rst.json()["institute"]["testsUsed"] == 0
    assert rst.json()["institute"]["testLimit"] == 2000

    # Case 12: Coaching Admin only sees own usage (cannot see inst_b or other institutes)
    assert client.get("/api/admin/usage", headers=ib_h).json()["coachingId"] == inst_b["id"]

    # Case 13 & 14: Coaching Admin & unauthorized users CANNOT access/modify Super Admin endpoints
    assert client.get("/api/super-admin/coaching-usage", headers=ia_h).status_code == 403
    assert client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=ia_h,
        json={"operation": "ADD_CREDITS", "amount": 500},
    ).status_code == 403
    assert client.get("/api/super-admin/coaching-usage", headers=stu1_h).status_code == 403
    assert client.patch(
        f"/api/super-admin/institutes/{inst_id}/credits",
        headers=stu1_h,
        json={"operation": "SET_LIMIT", "test_limit": 999},
    ).status_code == 403
    assert client.get("/api/admin/usage", headers=stu1_h).status_code == 403
    assert client.get("/api/super-admin/coaching-usage").status_code == 401

    # Super Admin API 1: All Coaching Usage overview includes both coachings with status & metrics
    all_usage = client.get("/api/super-admin/coaching-usage", headers=sa_h)
    assert all_usage.status_code == 200
    names = {x["coachingName"]: x for x in all_usage.json()["institutes"]}
    assert "Credit Coaching One" in names and names["Credit Coaching One"]["status"] == "Active"

    # Audit log verified
    async def _check_audit():
        async with AsyncSessionLocal() as db:
            logs = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.institute_id == inst_id,
                        AuditLog.action.like("SUPER_ADMIN_CREDIT_%"),
                    )
                )
            ).scalars().all()
            assert len(logs) >= 5
    asyncio.run(_check_audit())


def test_simultaneous_starts_rollback_and_coding_invite_credit_enforcement(client: TestClient, monkeypatch):
    sa_h = {"Authorization": f"Bearer {_login_admin(client, 'piyushbarnwal811@gmail.com', 'piyush@123')['access_token']}"}
    inst = _create_institute(client, sa_h, "Concurrent Institute", "concur1")
    ia_h = {"Authorization": f"Bearer {_login_admin(client, 'concur1', 'instpass123')['access_token']}"}

    # Case 15: Available credits = 1; 5 students simultaneously start tests -> max 1 succeeds!
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_h,
        json={"operation": "SET_LIMIT", "test_limit": 1},
    )
    ex = client.post("/api/admin/exams", headers=ia_h, json={"title": "Race Exam", "exam_mode": "MCQ", "status": "LIVE"}).json()

    stu_headers = [
        _create_student_and_login(client, ia_h, f"RACE{i}", f"race{i}@example.com")[1]
        for i in range(5)
    ]

    def _attempt(h):
        return client.post(f"/api/exam/student/exams/{ex['id']}/start", headers=h).status_code

    with ThreadPoolExecutor(max_workers=5) as pool:
        codes = list(pool.map(_attempt, stu_headers))

    assert codes.count(200) == 1, f"Expected exactly 1 success, got {codes}"
    assert codes.count(403) == 4, f"Expected 4 blocked with 403, got {codes}"
    u_after_race = client.get("/api/admin/usage", headers=ia_h).json()
    assert u_after_race["testsUsed"] == 1
    assert u_after_race["remainingCredits"] == 0

    # Case 16: Failed attempt creation (exception / rollback) MUST NOT consume credit
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_h,
        json={"operation": "ADD_CREDITS", "amount": 5},
    )
    used_before_fail = client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"]

    async def _simulate_failed_attempt():
        async with AsyncSessionLocal() as db:
            try:
                consumed = await consume_institute_credit_atomic(db, inst["id"])
                assert consumed is True
                raise RuntimeError("Simulated DB attempt insertion error")
            except RuntimeError:
                await db.rollback()

    asyncio.run(_simulate_failed_attempt())
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == used_before_fail

    # Failed invite when 0 credits remaining MUST NOT consume invite token
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_h,
        json={"operation": "SET_LIMIT", "test_limit": used_before_fail},
    )
    invite_tok = "credit-invite-token-001122334455"

    async def _create_invited_student():
        async with AsyncSessionLocal() as db:
            db.add(
                Student(
                    institute_id=inst["id"],
                    roll_no="INVC01",
                    name="Invited Student",
                    email="invc01@example.com",
                    invite_token_hash=hash_invite_token(invite_tok),
                    invite_token_expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
                    is_invite_used=False,
                )
            )
            await db.commit()

    asyncio.run(_create_invited_student())
    inv_blocked = client.post("/api/auth/verify-invite", json={"token": invite_tok})
    assert inv_blocked.status_code == 403
    assert inv_blocked.json()["detail"] == CREDIT_BLOCK_MESSAGE

    # Recharge 2 credits -> previously rolled-back invite STILL works and consumes 1 credit!
    client.patch(
        f"/api/super-admin/institutes/{inst['id']}/credits",
        headers=sa_h,
        json={"operation": "ADD_CREDITS", "amount": 2},
    )
    inv_ok = client.post("/api/auth/verify-invite", json={"token": invite_tok})
    assert inv_ok.status_code == 200
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == used_before_fail + 1

    # Case 17: Coding Exam & Coding Contest consume 1 credit total (no duplicate charge on status/run/submit)
    import app.api.contest as contest_mod
    from app.services.coding_executor import ExecutionCaseResult

    async def _fake_exec(source_code, language, cases):
        return [
            ExecutionCaseResult(
                case_number=c.sort_order,
                is_visible=c.is_visible,
                passed=True,
                input_data=c.input_data,
                expected_output=c.expected_output,
                actual_output=c.expected_output,
                error_logs=None,
            )
            for c in cases
        ]

    monkeypatch.setattr(contest_mod, "execute_code_against_cases", _fake_exec)

    async def _seed_inst_coding_contest():
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            c = CodingContest(
                institute_id=inst["id"],
                title="Institute Coding Contest",
                start_time=now - timedelta(minutes=5),
                end_time=now + timedelta(minutes=30),
                is_published=True,
            )
            p = CodingProblem(
                title="Double It",
                statement="Print 2*N",
                input_format="N",
                output_format="2*N",
                constraints="1..100",
                starter_code_python="print(int(input())*2)",
                starter_code_cpp="int main(){return 0;}",
                starter_code_java="class Main{}",
                enabled_languages="python",
                order_index=1,
                max_score=100,
                test_cases=[
                    CodingTestCase(
                        sort_order=i + 1,
                        input_data=str(i + 1),
                        expected_output=str((i + 1) * 2),
                        is_visible=i < 2,
                    )
                    for i in range(10)
                ],
            )
            c.problems.append(p)
            db.add(c)
            await db.commit()
            await db.refresh(p)
            return p.id

    prob_id = asyncio.run(_seed_inst_coding_contest())
    _, code_stu_h = _create_student_and_login(client, ia_h, "COD01", "cod01@example.com")

    used_before_code = client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"]
    st_res = client.get("/api/contest/status", headers=code_stu_h)
    assert st_res.status_code == 200
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == used_before_code + 1

    # Refresh /contest/status, run-samples, and submit -> must NOT consume any extra credit!
    assert client.get("/api/contest/status", headers=code_stu_h).status_code == 200
    assert client.post(
        "/api/contest/run-samples",
        headers=code_stu_h,
        json={"problem_id": prob_id, "language": "python", "source_code": "print(int(input())*2)"},
    ).status_code == 200
    assert client.post(
        "/api/contest/submit",
        headers=code_stu_h,
        json={"problem_id": prob_id, "language": "python", "source_code": "print(int(input())*2)"},
    ).status_code == 200
    assert client.get("/api/admin/usage", headers=ia_h).json()["testsUsed"] == used_before_code + 1

    # Now 0 credits remain -> another student trying to start Coding Contest is blocked with 403!
    _, code_stu2_h = _create_student_and_login(client, ia_h, "COD02", "cod02@example.com")
    code_blocked = client.get("/api/contest/status", headers=code_stu2_h)
    assert code_blocked.status_code == 403
    assert code_blocked.json()["detail"] == CREDIT_BLOCK_MESSAGE
