from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def _login(client: TestClient, username: str, password: str) -> dict:
    res = client.post(
        "/api/auth/admin-login",
        json={"username": username, "password": password},
    )
    assert res.status_code == 200, res.text
    return res.json()


def test_asset_download_endpoints_resolve_backend_assets(client: TestClient):
    from app.main import _resolve_asset

    seb_res = client.get("/api/download/seb-config?token=demo-token-123")
    assert seb_res.status_code == 200
    assert "demo-token-123" in seb_res.text

    exe_path = _resolve_asset("ExamGuardSafeBrowser.exe")
    assert exe_path is not None and exe_path.exists()
    assert exe_path.stat().st_size > 0


def test_proctoring_and_websocket_critical_security_fixes(client: TestClient):
    # 1. Anonymous violation-log must be rejected (SEC-01)
    anon_viol = client.post(
        "/api/v1/proctor/violation-log",
        json={
            "candidateId": "1",
            "examId": "exam_1",
            "timestamp": "2026-12-01T10:00:00Z",
            "violationType": "MULTIPLE_FACES",
        },
    )
    assert anon_viol.status_code == 401

    # 2. Anonymous SSE stream must be rejected (SEC-02)
    anon_sse = client.get("/api/v1/proctor/events/stream/ALL")
    assert anon_sse.status_code == 401

    # 3. Unauthenticated candidate WebSocket must be closed with 1008 (SEC-05)
    try:
        with client.websocket_connect("/api/ws/invigilator/exam_1?role=candidate") as ws:
            ws.receive_text()
        assert False, "Unauthenticated candidate WebSocket should have closed"
    except WebSocketDisconnect as exc:
        assert exc.code == 1008

    # 4. Short-lived WS ticket works once and rejects replay (SEC-06)
    admin_data = _login(client, "targettopper", "topper123")
    admin_headers = {"Authorization": f"Bearer {admin_data['access_token']}"}
    ticket_res = client.post("/api/v1/invigilator/ws-ticket?exam_id=ALL", headers=admin_headers)
    assert ticket_res.status_code == 200
    ticket = ticket_res.json()["ticket"]

    with client.websocket_connect(
        f"/api/ws/invigilator/ALL?role=invigilator&ticket={ticket}"
    ) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "INITIAL_MATRIX_STATE"

    # Replaying consumed ticket must fail with 1008
    try:
        with client.websocket_connect(
            f"/api/ws/invigilator/ALL?role=invigilator&ticket={ticket}"
        ) as ws:
            ws.receive_text()
        assert False, "Replayed WS ticket should have been rejected"
    except WebSocketDisconnect as exc:
        assert exc.code == 1008


def test_cross_tenant_isolation_across_students_questions_contests_and_proctor(client: TestClient):
    super_data = _login(client, "piyushbarnwal811@gmail.com", "piyush@123")
    super_headers = {"Authorization": f"Bearer {super_data['access_token']}"}

    # Create Institute B
    inst_b_res = client.post(
        "/api/admin/institutes",
        headers=super_headers,
        json={
            "name": "Apex Test Institute",
            "username": "apextest",
            "password": "apexPassword1",
            "email": "director@apextest.in",
        },
    )
    assert inst_b_res.status_code == 201

    # Institute A (targettopper) & Institute B (apextest) tokens
    inst_a_token = _login(client, "targettopper", "topper123")["access_token"]
    inst_b_token = _login(client, "apextest", "apexPassword1")["access_token"]
    headers_a = {"Authorization": f"Bearer {inst_a_token}"}
    headers_b = {"Authorization": f"Bearer {inst_b_token}"}

    # Institute A creates a question and imports a student via CSV
    q_a = client.post(
        "/api/exam/admin/questions",
        headers=headers_a,
        json={
            "question_text": "Target Topper Private Question?",
            "option_a": "Opt1",
            "option_b": "Opt2",
            "option_c": "Opt3",
            "option_d": "Opt4",
            "correct_option": "A",
        },
    )
    assert q_a.status_code == 201
    q_a_id = q_a.json()["id"]

    csv_content = b"roll_no,name,email\nTT101,Rahul Topper,rahul.tt@example.com\n"
    up_a = client.post(
        "/api/admin/upload-csv",
        headers=headers_a,
        files={"file": ("students.csv", csv_content, "text/csv")},
    )
    assert up_a.status_code == 200

    # Generate PIN for student in Institute A & log student in
    pins_res = client.post("/api/admin/generate-pins", headers=headers_a)
    assert pins_res.status_code == 200
    pin_a = pins_res.json()["pins"][0]["pin"]

    st_login = client.post(
        "/api/auth/verify-pin",
        json={"roll_no": "TT101", "pin": pin_a},
    )
    assert st_login.status_code == 200
    st_token = st_login.json()["access_token"]
    st_session_id = st_login.json()["session_id"]

    # Authenticated student logs a violation
    viol_res = client.post(
        "/api/v1/proctor/violation-log",
        headers={"Authorization": f"Bearer {st_token}"},
        json={
            "candidateId": "TT101",
            "examId": "exam_tt",
            "sessionId": str(st_session_id),
            "timestamp": "2026-12-01T10:15:00Z",
            "violationType": "TAB_SWITCH",
        },
    )
    assert viol_res.status_code == 201
    viol_id = viol_res.json()["violationId"]

    # Institute B must NOT see Institute A's students, questions, proctor session report, or review violation!
    students_b = client.get("/api/admin/students", headers=headers_b)
    assert students_b.status_code == 200
    assert students_b.json() == []

    questions_b = client.get("/api/exam/admin/questions", headers=headers_b)
    assert questions_b.status_code == 200
    assert questions_b.json() == []

    del_other_q = client.delete(f"/api/exam/admin/questions/{q_a_id}", headers=headers_b)
    assert del_other_q.status_code == 403

    report_b = client.get(f"/api/v1/proctor/sessions/{st_session_id}/report", headers=headers_b)
    assert report_b.status_code == 403

    review_b = client.post(
        f"/api/v1/proctor/violations/{viol_id}/review",
        headers=headers_b,
        json={"action": "CONFIRMED"},
    )
    assert review_b.status_code == 403

    # Institute A CAN view its own session report
    report_a = client.get(f"/api/v1/proctor/sessions/{st_session_id}/report", headers=headers_a)
    assert report_a.status_code == 200
    assert report_a.json()["candidate"]["rollNo"] == "TT101"


def test_persisted_coaching_exam_duration_and_rbac_staff_workflow(client: TestClient):
    inst_token = _login(client, "targettopper", "topper123")["access_token"]
    inst_headers = {"Authorization": f"Bearer {inst_token}"}

    # 1. Publish persisted coaching exam with custom 45-min duration
    pub_res = client.post(
        "/api/exam/admin/publish-coaching-exam",
        headers=inst_headers,
        json={
            "coaching_name": "Target Topper Classes",
            "exam_title": "Physics Weekly Test",
            "duration_minutes": 45,
        },
    )
    assert pub_res.status_code == 200
    slug = pub_res.json()["slug"]

    meta_res = client.get(f"/api/exam/coaching-exam/{slug}")
    assert meta_res.status_code == 200
    assert meta_res.json()["duration_minutes"] == 45

    # Student self-onboards into that persisted exam and gets authoritative 45-min timer
    onboard_res = client.post(
        "/api/auth/coaching-candidate-onboard",
        json={
            "name": "Priya Verma",
            "roll_no": "TT-PRIYA-01",
            "coaching_name": "Target Topper Classes",
            "exam_id": slug,
        },
    )
    assert onboard_res.status_code == 200
    st_headers = {"Authorization": f"Bearer {onboard_res.json()['access_token']}"}
    status_res = client.get("/api/exam/session-status", headers=st_headers)
    assert status_res.status_code == 200
    assert status_res.json()["duration_minutes"] == 45

    portal_res = client.get("/api/exam/student/portal-summary", headers=st_headers)
    assert portal_res.status_code == 200
    portal_data = portal_res.json()
    assert portal_data["institute_name"] == "Target Topper Classes"
    assert any(ex["slug"] == slug for ex in portal_data["available_exams"])

    # 2. Institute Admin creates Teacher and Invigilator accounts
    t_res = client.post(
        "/api/admin/staff",
        headers=inst_headers,
        json={
            "full_name": "Prof. Sharma",
            "email": "sharma@targettopper.in",
            "password": "teacherPass99",
            "role": "TEACHER",
        },
    )
    assert t_res.status_code == 201

    inv_res = client.post(
        "/api/admin/staff",
        headers=inst_headers,
        json={
            "full_name": "Proctor Ravi",
            "email": "ravi@targettopper.in",
            "password": "invigPass99",
            "role": "INVIGILATOR",
        },
    )
    assert inv_res.status_code == 201

    # Teacher logs in -> can create questions, cannot create staff or manage institutes
    teacher_token = _login(client, "sharma@targettopper.in", "teacherPass99")["access_token"]
    teacher_headers = {"Authorization": f"Bearer {teacher_token}"}
    assert client.post(
        "/api/exam/admin/questions",
        headers=teacher_headers,
        json={
            "question_text": "SI unit of Force?",
            "option_a": "Joule",
            "option_b": "Newton",
            "option_c": "Watt",
            "option_d": "Pascal",
            "correct_option": "B",
        },
    ).status_code == 201
    assert client.post(
        "/api/admin/staff",
        headers=teacher_headers,
        json={"full_name": "X", "email": "x@y.com", "password": "pass"},
    ).status_code == 403

    # Invigilator logs in -> can issue WS ticket & read live matrix, cannot create questions
    inv_token = _login(client, "ravi@targettopper.in", "invigPass99")["access_token"]
    inv_headers = {"Authorization": f"Bearer {inv_token}"}
    assert client.post("/api/v1/invigilator/ws-ticket?exam_id=ALL", headers=inv_headers).status_code == 200
    assert client.get("/api/v1/invigilator/ALL/matrix", headers=inv_headers).status_code == 200
    assert client.post(
        "/api/exam/admin/questions",
        headers=inv_headers,
        json={
            "question_text": "Blocked?",
            "option_a": "A",
            "option_b": "B",
            "option_c": "C",
            "option_d": "D",
            "correct_option": "A",
        },
    ).status_code == 403

    # 3. Courses, Subjects, Batches, Settings, Audit Logs
    c_res = client.post("/api/admin/courses", headers=inst_headers, json={"name": "JEE Main", "code": "JEE2026", "duration_months": 12})
    assert c_res.status_code == 201
    s_res = client.post("/api/admin/subjects", headers=inst_headers, json={"name": "Physics", "code": "PHY", "course_id": c_res.json()["id"]})
    assert s_res.status_code == 201
    b_res = client.post("/api/admin/batches", headers=inst_headers, json={"name": "Morning Alpha", "course_id": c_res.json()["id"], "capacity": 120})
    assert b_res.status_code == 201

    logs_res = client.get("/api/admin/audit-logs", headers=inst_headers)
    assert logs_res.status_code == 200
    actions = {item["action"] for item in logs_res.json()}
    assert "COACHING_EXAM_PUBLISHED" in actions
    assert "STAFF_CREATED" in actions
