from fastapi.testclient import TestClient


def _login(client: TestClient, username: str, password: str, mfa_code: str | None = None) -> dict:
    payload = {"username": username, "password": password}
    if mfa_code:
        payload["mfa_code"] = mfa_code
    res = client.post("/api/auth/admin-login", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def test_role_based_login_redirection_and_password_reset(client: TestClient):
    # Super Admin redirects to super-admin.html
    sa = _login(client, "piyushbarnwal811@gmail.com", "piyush@123")
    assert sa["is_super_admin"] is True
    assert sa["redirect_url"] == "super-admin.html"
    sa_h = {"Authorization": f"Bearer {sa['access_token']}"}

    # Institute Admin redirects to admin.html
    ia = _login(client, "targettopper", "topper123")
    assert ia["role"] == "coaching_admin"
    assert ia["redirect_url"] == "admin.html"
    ia_h = {"Authorization": f"Bearer {ia['access_token']}"}

    # /auth/me confirms role & institute metadata
    me_res = client.get("/api/auth/me", headers=ia_h)
    assert me_res.status_code == 200
    assert me_res.json()["role"] == "coaching_admin"

    # Teacher & Invigilator creation & role-based redirect URLs
    t_res = client.post(
        "/api/admin/staff",
        headers=ia_h,
        json={"full_name": "Faculty Alpha", "email": "teacher.alpha@example.com", "password": "pass1234", "role": "TEACHER"},
    )
    assert t_res.status_code == 201
    t_login = _login(client, "teacher.alpha@example.com", "pass1234")
    assert t_login["role"] == "teacher"
    assert t_login["redirect_url"] == "teacher.html"

    inv_res = client.post(
        "/api/admin/staff",
        headers=ia_h,
        json={"full_name": "Proctor One", "email": "proctor.one@example.com", "password": "pass1234", "role": "INVIGILATOR"},
    )
    assert inv_res.status_code == 201
    inv_login = _login(client, "proctor.one@example.com", "pass1234")
    assert inv_login["role"] == "invigilator"
    assert inv_login["redirect_url"] == "invigilator.html"

    # Non-super-admin cannot hit super-admin endpoints
    for h in (ia_h, {"Authorization": f"Bearer {t_login['access_token']}"}, {"Authorization": f"Bearer {inv_login['access_token']}"}):
        denied = client.get("/api/super-admin/dashboard", headers=h)
        assert denied.status_code == 403

    # Forgot password works safely without SMTP configured (no secret leak)
    fp = client.post("/api/auth/forgot-password", json={"email": "teacher.alpha@example.com"})
    assert fp.status_code == 200
    assert "token" not in str(fp.json()).lower() or "smtp_not_configured" in str(fp.json())

    # Change password works for teacher
    cp = client.post(
        "/api/auth/change-password",
        headers={"Authorization": f"Bearer {t_login['access_token']}"},
        json={"current_password": "pass1234", "new_password": "newpass999"},
    )
    assert cp.status_code == 200
    t_login_2 = _login(client, "teacher.alpha@example.com", "newpass999")
    assert t_login_2["role"] == "teacher"

    # Logout audit check
    lo = client.post("/api/auth/logout", headers=sa_h)
    assert lo.status_code == 200


def test_super_admin_platform_billing_announcements_tickets_and_maintenance(client: TestClient):
    sa = _login(client, "piyushbarnwal811@gmail.com", "piyush@123")
    sa_h = {"Authorization": f"Bearer {sa['access_token']}"}
    ia = _login(client, "targettopper", "topper123")
    ia_h = {"Authorization": f"Bearer {ia['access_token']}"}

    dash = client.get("/api/super-admin/dashboard", headers=sa_h)
    assert dash.status_code == 200
    assert dash.json()["kpis"]["total_institutes"] >= 1

    # Create institute, assign plan, issue invoice
    new_inst = client.post(
        "/api/super-admin/institutes",
        headers=sa_h,
        json={"name": "Apex Academy", "username": "apexacademy", "password": "apex1234", "email": "apex@example.com"},
    )
    assert new_inst.status_code == 201
    inst_id = new_inst.json()["id"]

    plans = client.get("/api/super-admin/plans", headers=sa_h).json()
    assert len(plans) >= 1
    assign = client.post(
        f"/api/super-admin/institutes/{inst_id}/subscription",
        headers=sa_h,
        json={"plan_id": plans[1]["id"], "billing_cycle": "MONTHLY", "status": "ACTIVE", "amount_paid_inr": 2999},
    )
    assert assign.status_code == 200
    assert assign.json()["invoice_number"].startswith("INV-")

    # Razorpay missing configuration returns 501 (never fakes payment success!)
    rzp = client.post(
        "/api/super-admin/billing/razorpay/order",
        headers=sa_h,
        json={"institute_id": inst_id, "plan_id": plans[1]["id"], "billing_cycle": "MONTHLY"},
    )
    assert rzp.status_code == 501

    # Support Ticket round-trip between Institute Admin and Super Admin
    tkt = client.post(
        "/api/admin/support-tickets",
        headers=ia_h,
        json={"category": "SUPPORT", "priority": "HIGH", "subject": "Need extra seats", "description": "Please increase quota."},
    )
    assert tkt.status_code == 201
    tkt_id = tkt.json()["id"]

    res_tkt = client.patch(
        f"/api/super-admin/support-tickets/{tkt_id}",
        headers=sa_h,
        json={"status": "RESOLVED", "resolution_notes": "Quota upgraded."},
    )
    assert res_tkt.status_code == 200
    assert res_tkt.json()["status"] == "RESOLVED"

    # Broadcast announcement
    ann = client.post(
        "/api/super-admin/announcements",
        headers=sa_h,
        json={"title": "Welcome 2026", "message": "New portal live", "target_role": "ALL"},
    )
    assert ann.status_code == 201

    # Maintenance mode blocks institute login until turned off
    mm_on = client.patch("/api/super-admin/platform-settings", headers=sa_h, json={"maintenance_mode": True})
    assert mm_on.status_code == 200
    blocked = client.post("/api/auth/admin-login", json={"username": "targettopper", "password": "topper123"})
    assert blocked.status_code == 503
    mm_off = client.patch("/api/super-admin/platform-settings", headers=sa_h, json={"maintenance_mode": False})
    assert mm_off.status_code == 200


def test_teacher_invigilator_student_parent_rbac_and_isolation(client: TestClient):
    sa = _login(client, "piyushbarnwal811@gmail.com", "piyush@123")
    sa_h = {"Authorization": f"Bearer {sa['access_token']}"}
    ia = _login(client, "targettopper", "topper123")
    ia_h = {"Authorization": f"Bearer {ia['access_token']}"}

    # Create Courses & Batches A and B
    course = client.post("/api/admin/courses", headers=ia_h, json={"name": "Foundation", "code": "FND1"}).json()
    batch_a = client.post("/api/admin/batches", headers=ia_h, json={"name": "Batch A", "course_id": course["id"]}).json()
    batch_b = client.post("/api/admin/batches", headers=ia_h, json={"name": "Batch B", "course_id": course["id"]}).json()

    # Create Individual Student A (Batch A) & Student B (Batch B)
    stu_a = client.post(
        "/api/admin/students",
        headers=ia_h,
        json={"roll_no": "STUA01", "name": "Aarav Sharma", "email": "aarav@example.com", "course_id": course["id"], "batch_id": batch_a["id"]},
    ).json()
    stu_b = client.post(
        "/api/admin/students",
        headers=ia_h,
        json={"roll_no": "STUB01", "name": "Bhavna Verma", "email": "bhavna@example.com", "course_id": course["id"], "batch_id": batch_b["id"]},
    ).json()

    # Create Teacher & assign ONLY to Batch A
    t_create = client.post(
        "/api/admin/staff",
        headers=ia_h,
        json={"full_name": "Prof Batch A", "email": "prof.a@example.com", "password": "pass1234", "role": "TEACHER"},
    ).json()
    client.post(
        "/api/admin/teacher-assignments",
        headers=ia_h,
        json={"user_id": t_create["user_id"], "batch_id": batch_a["id"], "course_id": course["id"]},
    )
    t_h = {"Authorization": f"Bearer {_login(client, 'prof.a@example.com', 'pass1234')['access_token']}"}

    # Teacher sees Student A but NOT Student B
    my_classes = client.get("/api/teacher/my-classes", headers=t_h).json()
    stu_rolls = {s["roll_no"] for s in my_classes["students"]}
    assert "STUA01" in stu_rolls
    assert "STUB01" not in stu_rolls

    # Teacher CANNOT create exam for unassigned Batch B
    forbidden_exam = client.post(
        "/api/teacher/exams",
        headers=t_h,
        json={"title": "Illegal Exam", "exam_mode": "MCQ", "batch_id": batch_b["id"], "status": "LIVE"},
    )
    assert forbidden_exam.status_code == 403

    # Create two Invigilators & two Exams
    inv1 = client.post(
        "/api/admin/staff",
        headers=ia_h,
        json={"full_name": "Invig One", "email": "inv1@example.com", "password": "pass1234", "role": "INVIGILATOR"},
    ).json()
    inv1_h = {"Authorization": f"Bearer {_login(client, 'inv1@example.com', 'pass1234')['access_token']}"}

    ex1 = client.post(
        "/api/admin/exams",
        headers=ia_h,
        json={
            "title": "Physics Mid-Term",
            "exam_mode": "MCQ",
            "exam_type": "SCHEDULED",
            "duration_minutes": 45,
            "passing_marks": 1.0,
            "status": "LIVE",
            "batch_ids": [batch_a["id"]],
            "invigilator_user_ids": [inv1["user_id"]],
            "proctor_config": {"webcam": False, "fullscreen": True},
        },
    ).json()
    ex2 = client.post(
        "/api/admin/exams",
        headers=ia_h,
        json={"title": "Chemistry Unassigned", "exam_mode": "MCQ", "status": "LIVE"},
    ).json()

    # Invigilator 1 sees Exam 1, CANNOT inspect Exam 2
    assert any(e["id"] == ex1["id"] for e in client.get("/api/invigilator/exams", headers=inv1_h).json())
    assert client.get(f"/api/invigilator/exams/{ex2['id']}/live-sessions", headers=inv1_h).status_code == 403

    # Student A logs in & launches Exam 1
    stu_a_login = client.post("/api/auth/student-login", json={"roll_no": "STUA01", "pin": stu_a["generated_pin"]})
    assert stu_a_login.status_code == 200
    stu_a_h = {"Authorization": f"Bearer {stu_a_login.json()['access_token']}"}

    summary = client.get("/api/exam/student/portal-summary", headers=stu_a_h).json()
    assert any(e["id"] == ex1["id"] for e in summary["exams_available"])

    launch = client.post(f"/api/exam/student/exams/{ex1['id']}/start", headers=stu_a_h)
    assert launch.status_code == 200
    assert launch.json()["proctor_config"]["webcam"] is False
    sess_id = launch.json()["session_id"]

    # Invigilator pauses & warns candidate session
    ctrl = client.post(
        f"/api/invigilator/sessions/{sess_id}/control",
        headers=inv1_h,
        json={"action": "PAUSE", "reason": "Suspicious activity check"},
    )
    assert ctrl.status_code == 200
    assert ctrl.json()["is_frozen"] is True

    # Parent Portal: blocked until enabled by Institute Admin
    client.post(
        "/api/admin/parent-links",
        headers=ia_h,
        json={"parent_name": "Rajesh Sharma", "parent_email": "parent.a@example.com", "parent_password": "parent123", "student_id": stu_a["id"]},
    )
    denied_parent = client.post("/api/auth/admin-login", json={"username": "parent.a@example.com", "password": "parent123"})
    assert denied_parent.status_code == 403

    # Enable Parent Portal in Institute Settings -> Parent login works & sees ONLY Student A
    client.put("/api/admin/settings", headers=ia_h, json={"enable_parent_portal": True})
    p_login = _login(client, "parent.a@example.com", "parent123")
    assert p_login["redirect_url"] == "parent.html"
    p_h = {"Authorization": f"Bearer {p_login['access_token']}"}
    assert len(client.get("/api/parent/dashboard", headers=p_h).json()["children"]) == 1
    assert client.get(f"/api/parent/children/{stu_a['id']}/progress", headers=p_h).status_code == 200
    assert client.get(f"/api/parent/children/{stu_b['id']}/progress", headers=p_h).status_code == 403

    # Cross-Institute Isolation: Institute B CANNOT read Institute A's exam analytics or report card
    inst_b = client.post(
        "/api/super-admin/institutes",
        headers=sa_h,
        json={"name": "Institute Beta", "username": "instbeta", "password": "beta1234"},
    )
    assert inst_b.status_code == 201
    beta_h = {"Authorization": f"Bearer {_login(client, 'instbeta', 'beta1234')['access_token']}"}
    assert client.get(f"/api/admin/exams/{ex1['id']}/analytics", headers=beta_h).status_code == 404
    assert client.get(f"/api/admin/exams/{ex1['id']}/report-card", headers=beta_h).status_code == 404

    # Institute Admin Dashboard & Notifications work cleanly
    assert client.get("/api/admin/dashboard", headers=ia_h).status_code == 200
    assert client.get("/api/notifications", headers=stu_a_h).status_code == 200
