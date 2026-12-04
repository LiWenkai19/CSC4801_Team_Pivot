"""FP-SCHED-2/3：真实数据库事务、状态一致性与并发竞争。"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.employer.model import Booking, InterviewSlot
from app.users.model import utc_now


def test_booking_visible_to_both_roles_and_survives_status_change(client, interview, db):
    data = interview
    application_id = data["application"]["application_id"]
    path = f"/candidate/applications/{application_id}"
    slots = client.get(path + "/slots", headers=data["candidate"])
    assert slots.status_code == 200 and slots.json()[0]["id"] == str(data["slot"].id)
    booked = client.post(
        path + "/booking",
        headers=data["candidate"],
        json={"slot_id": str(data["slot"].id)},
    )
    assert booked.status_code == 201
    assert booked.json()["starts_at"].endswith("Z")
    # 预约成功后时段归属到该职位，供职位删除依赖和雇主列表使用。
    db.refresh(data["slot"])
    assert data["slot"].job_id == uuid.UUID(data["job"]["id"])
    ours = client.get(path, headers=data["candidate"]).json()["booking"]
    theirs = client.get(
        f"/employer/jobs/{data['job']['id']}/applications", headers=data["employer"]
    ).json()[0]["booking"]
    assert ours == booked.json()
    assert ours["booking_id"] == theirs["booking_id"]
    assert ours["slot_id"] == theirs["slot_id"]
    assert datetime.fromisoformat(ours["starts_at"]) == datetime.fromisoformat(
        theirs["starts_at"]
    )
    assert datetime.fromisoformat(ours["ends_at"]) == datetime.fromisoformat(
        theirs["ends_at"]
    )
    client.patch(
        f"/employer/applications/{application_id}/status",
        headers=data["employer"],
        json={"version": 2, "status": "Accepted"},
    )
    assert (
        client.get(path, headers=data["candidate"]).json()["booking"] == booked.json()
    )
    again = client.post(
        path + "/booking",
        headers=data["candidate"],
        json={"slot_id": str(data["slot"].id)},
    )
    assert again.status_code == 409


@pytest.mark.parametrize(
    "kind,expected",
    [("past", 409), ("duration", 409), ("foreign", 403), ("missing", 404)],
)
def test_booking_invalid_slot_rolls_back(
    client, interview, account, db, kind, expected
):
    data = interview
    slot = data["slot"]
    if kind == "past":
        slot.starts_at = utc_now() - timedelta(days=1)
        slot.ends_at = slot.starts_at + timedelta(minutes=30)
    elif kind == "duration":
        slot.ends_at = slot.starts_at + timedelta(minutes=45)
    elif kind == "foreign":
        _, slot.employer_id = account("employer")
    db.add(slot)
    db.commit()
    slot_id = str(uuid.uuid4()) if kind == "missing" else str(slot.id)
    path = f"/candidate/applications/{data['application']['application_id']}"
    response = client.post(
        path + "/booking", headers=data["candidate"], json={"slot_id": slot_id}
    )
    assert response.status_code == expected
    assert db.exec(select(Booking)).all() == []
    if kind != "missing":
        assert client.get(path + "/slots", headers=data["candidate"]).json() == []


def test_booking_rejects_foreign_application_and_non_interviewing(
    client, interview, account
):
    data = interview
    other, _ = account()
    path = f"/candidate/applications/{data['application']['application_id']}"
    payload = {"slot_id": str(data["slot"].id)}
    for suffix in ["/slots", "/booking"]:
        response = (
            client.get(path + suffix, headers=other)
            if suffix == "/slots"
            else client.post(path + suffix, headers=other, json=payload)
        )
        assert response.status_code == 403
    assert (
        client.post(
            path + "/booking",
            headers=data["candidate"],
            json=payload | {"candidate_id": str(uuid.uuid4())},
        ).status_code
        == 422
    )
    for version, state in enumerate(["Pending", "Rejected", "Accepted"], start=2):
        client.patch(
            f"/employer/applications/{data['application']['application_id']}/status",
            headers=data["employer"],
            json={"version": version, "status": state},
        )
        assert client.get(path + "/slots", headers=data["candidate"]).status_code == 409
        assert (
            client.post(
                path + "/booking", headers=data["candidate"], json=payload
            ).status_code
            == 409
        )


def test_real_postgres_two_candidates_compete_for_one_slot(
    client, interview, account, engine
):
    data = interview
    second, _ = account()
    applied = client.post(
        f"/candidate/jobs/{data['job']['id']}/applications", headers=second
    ).json()
    client.patch(
        f"/employer/applications/{applied['application_id']}/status",
        headers=data["employer"],
        json={"version": 1, "status": "Interviewing"},
    )
    barrier = Barrier(2)
    from app.main import app

    def reserve(headers, application_id):
        with TestClient(app) as local_client:
            barrier.wait(timeout=10)
            return local_client.post(
                f"/candidate/applications/{application_id}/booking",
                headers=headers,
                json={"slot_id": str(data["slot"].id)},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            reserve, data["candidate"], data["application"]["application_id"]
        )
        other = pool.submit(reserve, second, applied["application_id"])
        results = [first.result(timeout=20), other.result(timeout=20)]
    assert sorted(response.status_code for response in results) == [201, 409]
    assert (
        next(response for response in results if response.status_code == 409).json()[
            "detail"
        ]
        == "Slot already booked"
    )
    with Session(engine) as session:
        assert len(session.exec(select(Booking)).all()) == 1
    loser = data["candidate"] if results[0].status_code == 409 else second
    loser_id = (
        data["application"]["application_id"]
        if results[0].status_code == 409
        else applied["application_id"]
    )
    assert (
        client.get(f"/candidate/applications/{loser_id}/slots", headers=loser).json()
        == []
    )


def test_employer_slot_list_shows_applicant_and_job(client, interview, db):
    """雇主时段列表带出申请人名称和职位，供前端跳转到职位详情。"""
    data = interview
    booked = client.post(
        f"/candidate/applications/{data['application']['application_id']}/booking",
        headers=data["candidate"],
        json={"slot_id": str(data["slot"].id)},
    )
    assert booked.status_code == 201

    rows = client.get("/employer/interview-slots", headers=data["employer"]).json()
    assert len(rows) == 1
    row = rows[0]
    assert row["is_booked"] is True
    assert row["application_id"] == data["application"]["application_id"]
    assert row["job_id"] == data["job"]["id"]
    assert row["job_title"] == "Engineer"
    assert row["applicant_name"] == "Candidate"


def test_booking_rejects_slot_reserved_for_another_job(client, interview, job, db):
    """已归属其他职位的时段不展示、也不能被本职位预约。"""
    data = interview
    other = job(data["employer"], title="Other Role")
    start = utc_now() + timedelta(days=3)
    slot = InterviewSlot(
        employer_id=data["employer_id"],
        job_id=uuid.UUID(other["id"]),
        starts_at=start,
        ends_at=start + timedelta(minutes=30),
    )
    db.add(slot)
    db.commit()
    db.refresh(slot)

    path = f"/candidate/applications/{data['application']['application_id']}"
    visible = client.get(path + "/slots", headers=data["candidate"]).json()
    assert str(slot.id) not in [row["id"] for row in visible]

    response = client.post(
        path + "/booking", headers=data["candidate"], json={"slot_id": str(slot.id)}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Slot is reserved for another job"
    db.expire_all()
    assert db.exec(select(Booking)).all() == []
    db.refresh(slot)
    assert slot.job_id == uuid.UUID(other["id"])


def test_same_application_concurrent_booking_has_one_winner(
    client, interview, db, engine
):
    data = interview
    start = utc_now() + timedelta(days=2)
    slot = InterviewSlot(
        employer_id=data["employer_id"],
        starts_at=start,
        ends_at=start + timedelta(minutes=30),
    )
    db.add(slot)
    db.commit()
    db.refresh(slot)
    barrier = Barrier(2)
    from app.main import app

    def reserve(slot_id):
        with TestClient(app) as local_client:
            barrier.wait(timeout=10)
            return local_client.post(
                f"/candidate/applications/{data['application']['application_id']}/booking",
                headers=data["candidate"],
                json={"slot_id": str(slot_id)},
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(reserve, slot_id) for slot_id in [slot.id, data["slot"].id]
        ]
        results = [future.result(timeout=20) for future in futures]
    assert sorted(row.status_code for row in results) == [201, 409]
    with Session(engine) as session:
        assert len(session.exec(select(Booking)).all()) == 1


@pytest.mark.parametrize("offset", [
    "+01:75", "+01:00:30", "-01:75", "-01:00:30",
    "+00:60", "+0175", "+00:00:00", "+01:00.5",
])
def test_issue43_invalid_offset_is_422_without_any_business_write(client, account, engine, offset):
    from sqlalchemy import text
    from sqlmodel import SQLModel

    employer, _ = account("employer")

    def snapshot():
        with engine.connect() as connection:
            return {table.name: list(connection.execute(text(
                f'SELECT to_jsonb(t)::text FROM "{table.name}" t ORDER BY to_jsonb(t)::text'
            )).scalars()) for table in SQLModel.metadata.sorted_tables}

    before = snapshot()
    response = client.post("/employer/interview-slots", headers=employer,
        json={"starts_at": "2031-02-10T11:00:00" + offset})
    assert response.status_code == 422, response.text
    assert snapshot() == before


@pytest.mark.parametrize(("offset", "expected"), [
    ("Z", "2031-02-10T11:00:00Z"),
    ("+02:15", "2031-02-10T08:45:00Z"),
    ("-05:45", "2031-02-10T16:45:00Z"),
    ("+01", "2031-02-10T10:00:00Z"),
    ("+0215", "2031-02-10T08:45:00Z"),
    ("-23:59", "2031-02-11T10:59:00Z"),
])
def test_issue43_valid_offset_creates_lists_and_persists_exact_slot(client, account, db, offset, expected):
    employer, employer_id = account("employer")
    response = client.post("/employer/interview-slots", headers=employer,
        json={"starts_at": "2031-02-10T11:00:00" + offset})
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["starts_at"] == expected
    stored = db.get(InterviewSlot, uuid.UUID(data["id"]))
    assert stored.starts_at == datetime.fromisoformat(expected)
    assert stored.ends_at - stored.starts_at == timedelta(minutes=30)
    assert stored.employer_id == employer_id
    assert len(db.exec(select(InterviewSlot)).all()) == 1
    listed = client.get("/employer/interview-slots", headers=employer)
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["id"] == data["id"]
    assert listed.json()[0]["starts_at"] == expected
    assert listed.json()[0]["is_booked"] is False

@pytest.mark.parametrize("resource", ["booking", "job", "status"])
@pytest.mark.parametrize("scope", ["owner", "foreign", "missing"])
@pytest.mark.parametrize("body_kind", ["missing", "invalid", "valid"])
def test_issue47_object_access_precedes_field_validation_without_writes(
    client, interview, account, db, resource, scope, body_kind
):
    import json
    from sqlmodel import SQLModel
    from app.employer.model import Application, Job

    data = interview
    application_id = data["application"]["application_id"]
    job_id = data["job"]["id"]
    if resource == "booking":
        method, path = "POST", f"/candidate/applications/{application_id}/booking"
        headers = data["candidate"]
        invalid, valid = {"slot_id": "not-a-uuid"}, {"slot_id": str(data["slot"].id)}
    elif resource == "job":
        method, path = "PATCH", f"/employer/jobs/{job_id}"
        headers = data["employer"]
        invalid = {"version": 1, "title": ""}
        valid = {"version": 1, "title": "Updated job"}
    else:
        method, path = "PATCH", f"/employer/applications/{application_id}/status"
        headers = data["employer"]
        invalid = {"version": 2, "status": "not-a-status"}
        valid = {"version": 2, "status": "Accepted"}
    if scope == "foreign":
        headers, _ = account("candidate" if resource == "booking" else "employer")
    elif scope == "missing":
        original = job_id if resource == "job" else application_id
        path = path.replace(original, str(uuid.uuid4()))

    def snapshot():
        return {
            table.name: sorted(
                json.dumps(dict(row), sort_keys=True, default=str)
                for row in db.connection().execute(table.select()).mappings()
            )
            for table in SQLModel.metadata.sorted_tables
        }

    payload = {} if body_kind == "missing" else invalid if body_kind == "invalid" else valid
    before = snapshot()
    response = client.request(method, path, headers=headers, json=payload)
    expected = 403 if scope == "foreign" else 404 if scope == "missing" else (
        (201 if resource == "booking" else 200) if body_kind == "valid" else 422
    )
    assert response.status_code == expected, response.text
    db.expire_all()
    if expected >= 400:
        assert snapshot() == before
    elif resource == "booking":
        saved = db.exec(select(Booking)).one()
        assert saved.application_id == uuid.UUID(application_id)
        assert saved.slot_id == data["slot"].id
        assert response.json()["booking_id"] == str(saved.id)
    elif resource == "job":
        saved = db.get(Job, uuid.UUID(job_id))
        assert saved.title == "Updated job" and saved.version == 2
    else:
        saved = db.get(Application, uuid.UUID(application_id))
        assert saved.status.value == "Accepted" and saved.version == 3

@pytest.mark.parametrize("kind", ["recommendations", "applications"])
def test_issue53_candidate_reads_use_one_committed_snapshot(client, interview, engine, db, kind):
    from sqlalchemy import event, delete as sa_delete
    from sqlmodel import Session, select
    from app.candidate import service
    from app.employer.model import Application, ApplicationStatus, Booking, JobSkill
    from app.users.model import CandidateSkill, User

    data = interview
    cid, jid = data["candidate_id"], uuid.UUID(data["job"]["id"])
    aid = uuid.UUID(data["application"]["application_id"])
    application = db.get(Application, aid)
    application.status = ApplicationStatus.Pending
    db.add(application)
    db.exec(sa_delete(CandidateSkill).where(CandidateSkill.candidate_id == cid))
    db.add(CandidateSkill(candidate_id=cid, name="rust"))
    db.commit()
    fired = False

    def change_after_read(connection, cursor, statement, parameters, context, executemany):
        nonlocal fired
        target = "candidate_skill" if kind == "recommendations" else "FROM application"
        if fired or not statement.lstrip().upper().startswith("SELECT") or target not in statement:
            return
        fired = True
        with Session(engine) as writer:
            if kind == "recommendations":
                writer.exec(sa_delete(CandidateSkill).where(CandidateSkill.candidate_id == cid))
                writer.exec(sa_delete(JobSkill).where(JobSkill.job_id == jid))
                writer.add(CandidateSkill(candidate_id=cid, name="go"))
                writer.add(JobSkill(job_id=jid, name="rust"))
            else:
                changed = writer.get(Application, aid)
                changed.status = ApplicationStatus.Interviewing
                changed.version += 1
                writer.add(changed)
                writer.add(Booking(application_id=aid, slot_id=data["slot"].id))
            writer.commit()

    event.listen(engine, "after_cursor_execute", change_after_read)
    try:
        with Session(engine) as reader:
            user = reader.get(User, cid)
            if kind == "recommendations":
                row = next(r for r in service.list_jobs(reader, user) if r.id == jid)
                assert row.match_score == 0
                assert row.required_skills == ["python", "sql"]
            else:
                row = next(r for r in service.list_applications(reader, user) if r.application_id == aid)
                assert row.status == ApplicationStatus.Pending
                assert row.booking is None
        assert fired
    finally:
        event.remove(engine, "after_cursor_execute", change_after_read)
    with Session(engine) as fresh:
        user = fresh.get(User, cid)
        if kind == "recommendations":
            row = next(r for r in service.list_jobs(fresh, user) if r.id == jid)
            assert row.required_skills == ["rust"] and row.match_score == 0
        else:
            row = next(r for r in service.list_applications(fresh, user) if r.application_id == aid)
            assert row.status == ApplicationStatus.Interviewing and row.booking is not None
