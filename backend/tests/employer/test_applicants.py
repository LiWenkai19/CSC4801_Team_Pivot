"""FP-EMP-3 申请人管理：列表字段与排序、状态四值、预约保留与权限边界。"""

import uuid

import pytest


def test_fp_emp_3_applicant_rows_contain_required_fields(
    client, make_employer, make_candidate, make_job, make_application
):
    """每行含身份、邮箱、技能、匹配分、状态、预约；绝不含简历。"""
    employer = make_employer()
    candidate = make_candidate(
        email="alice@example.com", name="Alice", skills=["python", "sql"]
    )
    job = make_job(employer, required_skills=["python", "sql"])
    application = make_application(candidate, job)

    listed = client.get(
        f"/employer/jobs/{job['id']}/applications", headers=employer
    )
    assert listed.status_code == 200, listed.text
    assert "resume_text" not in listed.text
    rows = listed.json()
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {
        "version",
        "application_id",
        "candidate_id",
        "display_name",
        "email",
        "skills",
        "match_score",
        "status",
        "booking",
    }
    assert row["application_id"] == str(application.id)
    assert row["display_name"] == "Alice"
    assert row["email"] == "alice@example.com"
    assert row["skills"] == ["python", "sql"]
    assert row["match_score"] == 100
    assert row["status"] == "Pending"
    assert row["booking"] is None


def test_fp_emp_3_applicants_sorted_by_match_score_desc(
    client, make_employer, make_candidate, make_job, make_application
):
    """申请人按匹配分从高到低排列。"""
    employer = make_employer()
    job = make_job(employer, required_skills=["python", "sql"])
    strong = make_candidate(email="s@example.com", name="Strong", skills=["python", "sql"])
    weak = make_candidate(email="w@example.com", name="Weak", skills=["python"])
    none_ = make_candidate(email="n@example.com", name="None", skills=["rust"])
    for candidate_headers in (weak, none_, strong):
        make_application(candidate_headers, job)

    rows = client.get(
        f"/employer/jobs/{job['id']}/applications", headers=employer
    ).json()
    assert [(row["display_name"], row["match_score"]) for row in rows] == [
        ("Strong", 100),
        ("Weak", 50),
        ("None", 0),
    ]


def test_fp_emp_3_applicant_row_shows_booking(
    client, db, make_employer, make_candidate, make_job, make_application, make_slot
):
    """有预约时行内带出时段起止时间。"""
    employer = make_employer()
    candidate = make_candidate()
    job = make_job(employer)
    application = make_application(candidate, job)
    slot = make_slot(employer, job)

    from app.employer.model import Booking

    db.add(Booking(application_id=application.id, slot_id=slot.id))
    db.commit()

    rows = client.get(
        f"/employer/jobs/{job['id']}/applications", headers=employer
    ).json()
    booking = rows[0]["booking"]
    assert booking is not None
    assert booking["slot_id"] == str(slot.id)
    assert booking["starts_at"] is not None
    assert booking["ends_at"] is not None


@pytest.mark.parametrize(
    "new_status", ["Pending", "Interviewing", "Rejected", "Accepted"]
)
def test_fp_emp_3_set_status_all_four_values(
    client, db, make_employer, make_candidate, make_job, make_application, new_status
):
    """四个状态都可设置；非法取值 422。"""
    from app.employer.model import Application

    employer = make_employer()
    candidate = make_candidate()
    job = make_job(employer)
    application = make_application(candidate, job)

    response = client.patch(
        f"/employer/applications/{application.id}/status",
        json={"version": 1, "status": new_status},
        headers=employer,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "version",
        "application_id",
        "job_id",
        "candidate_id",
        "status",
        "updated_at",
    }
    assert body["version"] == 2
    assert body["status"] == new_status
    assert body["job_id"] == job["id"]
    assert body["application_id"] == str(application.id)

    db.expire_all()
    saved = db.get(Application, application.id)
    assert saved.status.value == new_status

    invalid = client.patch(
        f"/employer/applications/{application.id}/status",
        json={"version": body["version"], "status": "Hired"},
        headers=employer,
    )
    assert invalid.status_code == 422


def test_fp_emp_3_status_change_keeps_booking(
    client, db, make_employer, make_candidate, make_job, make_application, make_slot
):
    """离开 Interviewing 后预约仍与申请关联。"""
    from app.employer.model import Booking

    employer = make_employer()
    candidate = make_candidate()
    job = make_job(employer)
    application = make_application(candidate, job)
    slot = make_slot(employer, job)
    booking = Booking(application_id=application.id, slot_id=slot.id)
    db.add(booking)
    db.commit()
    booking_id, slot_id = booking.id, slot.id

    rejected = client.patch(
        f"/employer/applications/{application.id}/status",
        json={"version": 1, "status": "Rejected"},
        headers=employer,
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "Rejected"

    db.expire_all()
    saved = db.get(Booking, booking_id)
    assert saved is not None
    assert saved.application_id == application.id
    assert saved.slot_id == slot_id


def test_fp_emp_3_other_employer_and_candidate_cannot_change(
    client, db, make_employer, make_candidate, make_job, make_application
):
    """FP-SEC-1 边界：其他雇主 403，候选人 403，状态不变。"""
    from app.employer.model import Application

    owner = make_employer(email="owner@example.com", company_name="Owner Co")
    other = make_employer(email="other@example.com", company_name="Other Co")
    candidate = make_candidate()
    job = make_job(owner)
    application = make_application(candidate, job)

    foreign = client.patch(
        f"/employer/applications/{application.id}/status",
        json={"version": 1, "status": "Accepted"},
        headers=other,
    )
    assert foreign.status_code == 403
    assert foreign.json()["detail"] == "Not the owner of this job"

    by_candidate = client.patch(
        f"/employer/applications/{application.id}/status",
        json={"version": 1, "status": "Accepted"},
        headers=candidate,
    )
    assert by_candidate.status_code == 403
    assert by_candidate.json()["detail"] == "Employer role required"

    db.expire_all()
    saved = db.get(Application, application.id)
    assert saved.status.value == "Pending"


def test_fp_emp_3_missing_application_returns_404(client, make_employer):
    """不存在的申请返回 404。"""
    employer = make_employer()
    response = client.patch(
        f"/employer/applications/{uuid.uuid4()}/status",
        json={"version": 1, "status": "Accepted"},
        headers=employer,
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "Application not found"


def test_fp_emp_3_applicant_list_owner_only(
    client, make_employer, make_candidate, make_job, make_application
):
    """他人职位的申请人列表 403；不存在的职位 404；不泄露简历。"""
    owner = make_employer(email="owner@example.com", company_name="Owner Co")
    other = make_employer(email="other@example.com", company_name="Other Co")
    candidate = make_candidate(name="Alice", skills=["python"],)
    # 简历放在资料里也不允许出现在申请人列表。
    job = make_job(owner)
    make_application(candidate, job)

    forbidden = client.get(
        f"/employer/jobs/{job['id']}/applications", headers=other
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "Not the owner of this job"

    missing = client.get(
        f"/employer/jobs/{uuid.uuid4()}/applications", headers=owner
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Job not found"

    listed = client.get(
        f"/employer/jobs/{job['id']}/applications", headers=owner
    )
    assert listed.status_code == 200
    assert "resume_text" not in listed.text


def test_issue40_applicant_score_uses_one_committed_snapshot(
    client, engine, db, make_employer, make_candidate, make_job, make_application
):
    """A real PostgreSQL lock exposes mixed-read scoring without changing services."""
    from concurrent.futures import ThreadPoolExecutor
    import time

    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app.candidate.router import candidate_router

    client.app.include_router(candidate_router)
    employer = make_employer()
    candidate = make_candidate(name="Snapshot Alice", skills=["sql"])
    job = make_job(employer, required_skills=["rust"])
    application = make_application(candidate, job)
    application_id = str(application.id)
    db.commit()  # Release the fixture's post-refresh read transaction before taking the lock.
    route = f"/employer/jobs/{job['id']}/applications"

    def listed():
        # Independent client and per-request database session for the concurrent read.
        with TestClient(client.app) as reader:
            response = reader.get(route, headers=employer)
            assert response.status_code == 200, response.text
            return response.json()

    def alice(rows):
        return next(row for row in rows if row["application_id"] == application_id)

    assert alice(listed())["match_score"] == 0
    committed_inputs = [({"rust"}, {"sql"})]
    blocked = []
    with engine.connect() as blocker:
        transaction = blocker.begin()
        blocker.execute(text("SET LOCAL lock_timeout = '10000'"))
        blocker.execute(text("LOCK TABLE application IN ACCESS EXCLUSIVE MODE"))
        blocker_pid = blocker.execute(text("SELECT pg_backend_pid()")).scalar_one()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(listed)
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    with engine.connect() as observer:
                        blocked = observer.execute(text("""
                            SELECT pid, query, pg_blocking_pids(pid) AS blockers
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND wait_event_type = 'Lock'
                              AND :blocker = ANY(pg_blocking_pids(pid))
                              AND query ILIKE '%application%'
                        """), {"blocker": blocker_pid}).mappings().all()
                    if blocked:
                        break
                    time.sleep(0.02)
                assert blocked, "The applicant SELECT must actually wait on the database lock"
                current = client.get(f"/employer/jobs/{job['id']}", headers=employer)
                assert current.status_code == 200, current.text
                changed_job = client.patch(f"/employer/jobs/{job['id']}", headers=employer,
                    json={"version": current.json()["version"], "required_skills": ["python"]})
                assert changed_job.status_code == 200, changed_job.text
                committed_inputs.append(({"python"}, {"sql"}))
                profile = client.get("/candidate/profile", headers=candidate)
                assert profile.status_code == 200, profile.text
                changed_candidate = client.patch("/candidate/profile", headers=candidate,
                    json={"version": profile.json()["version"], "skills": ["rust"]})
                assert changed_candidate.status_code == 200, changed_candidate.text
                committed_inputs.append(({"python"}, {"rust"}))
            finally:
                transaction.rollback()
            result = alice(pending.result(timeout=15))
    # Independent set intersection: every committed state has score zero.
    assert [100 * len(required & skills) // len(required)
            for required, skills in committed_inputs] == [0, 0, 0]
    assert result["match_score"] == 0, {"row": result, "blocked": [dict(row) for row in blocked]}
    assert alice(listed())["match_score"] == 0


def test_issue40_profile_and_skills_are_read_from_the_same_snapshot(
    client, engine, db, make_employer, make_candidate, make_job, make_application
):
    """A profile's name and skill replacement commit atomically and must be read together."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    from sqlalchemy import event
    from sqlmodel import Session
    from app.candidate.router import candidate_router
    from app.employer.service import list_job_applicants
    from app.users.model import User

    client.app.include_router(candidate_router)
    employer = make_employer()
    candidate = make_candidate(name="Before", skills=["sql"])
    job = make_job(employer, required_skills=["rust"])
    application_id = make_application(candidate, job).id
    db.commit()
    employer_id = uuid.UUID(client.get("/users/me", headers=employer).json()["id"])
    reached, release = Event(), Event()
    reader_thread = None

    def pause(connection, cursor, statement, parameters, context, executemany):
        if get_ident() == reader_thread and not reached.is_set() and (
            statement.lstrip().upper().startswith("SELECT") and "candidate_skill" in statement
        ):
            reached.set()
            assert release.wait(timeout=10), "Profile update did not release the read"

    def read():
        nonlocal reader_thread
        reader_thread = get_ident()
        with Session(engine) as session:
            rows = list_job_applicants(session, session.get(User, employer_id), uuid.UUID(job["id"]))
            return next(row for row in rows if row.application_id == application_id)

    event.listen(engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(read)
            try:
                assert reached.wait(timeout=10), "Reader did not reach the skills query"
                profile = client.get("/candidate/profile", headers=candidate)
                assert profile.status_code == 200, profile.text
                changed = client.patch("/candidate/profile", headers=candidate, json={
                    "version": profile.json()["version"], "display_name": "After", "skills": ["rust"],
                })
                assert changed.status_code == 200, changed.text
            finally:
                release.set()
            row = pending.result(timeout=15)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", pause)
    assert (row.display_name, row.skills, row.match_score) in [
        ("Before", ["sql"], 0), ("After", ["rust"], 100),
    ]


@pytest.mark.parametrize(("required", "skills", "score"), [
    ([], [], 100), ([], ["sql"], 100), (["rust"], [], 0),
    (["python", "rust"], ["rust", "sql"], 50),
])
def test_issue40_snapshot_projection_preserves_empty_inputs_and_booking(
    client, db, make_employer, make_candidate, make_job, make_application, make_slot,
    required, skills, score,
):
    """Outer-join gaps and multiplied skill rows must not lose or duplicate an applicant."""
    from app.employer.model import Booking

    employer = make_employer()
    candidate = make_candidate(name="Projection", skills=skills)
    job = make_job(employer, required_skills=required)
    application = make_application(candidate, job)
    slot = make_slot(employer, job)
    booking = Booking(application_id=application.id, slot_id=slot.id)
    db.add(booking)
    db.commit()
    response = client.get(f"/employer/jobs/{job['id']}/applications", headers=employer)
    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["match_score"] == score
    assert rows[0]["skills"] == sorted(skills)
    assert rows[0]["booking"]["booking_id"] == str(booking.id)
    assert rows[0]["booking"]["slot_id"] == str(slot.id)
    assert rows[0]["version"] == application.version
