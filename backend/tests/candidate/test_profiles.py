"""FP-CAN-1：资料、纯文本持久化及投递关系授权。"""

import uuid


import pytest


def test_profile_failed_commit_rolls_back_text_and_skills(
    client, account, db, monkeypatch
):
    """提交失败时不能只保存简历或只替换技能。"""
    from sqlalchemy.exc import SQLAlchemyError
    from app.candidate import service
    from app.candidate.schema import ProfileUpdate
    from app.users.model import User

    candidate, candidate_id = account(skills=["python"])
    before = client.get("/candidate/profile", headers=candidate).json()
    user = db.get(User, candidate_id)

    def fail_commit():
        raise SQLAlchemyError("Injected commit failure")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(SQLAlchemyError):
        service.update_my_profile(
            db, user, ProfileUpdate(version=before["version"], resume_text="unsaved", skills=["sql"])
        )
    assert client.get("/candidate/profile", headers=candidate).json() == before


def test_profile_patch_persists_and_preserves_omitted_fields(client, account):
    candidate, _ = account(skills=[" PYTHON ", "python", " "])
    initial = client.get("/candidate/profile", headers=candidate).json()
    assert initial["skills"] == ["python"]
    text = "  中文\n<script>alert(1)</script>\n' ; DROP TABLE job; --  "
    updated = client.patch(
        "/candidate/profile", headers=candidate, json={"version": initial["version"], "resume_text": text}
    )
    assert updated.status_code == 200
    assert updated.json() == initial | {"resume_text": text, "version": 2}
    assert (
        client.get("/candidate/profile", headers=candidate).json()["resume_text"]
        == text
    )
    changed = client.patch(
        "/candidate/profile",
        headers=candidate,
        json={"version": updated.json()["version"], "display_name": " Alice ", "skills": [" SQL ", "sql", "PYTHON", ""]},
    )
    assert changed.json()["skills"] == ["python", "sql"]
    assert changed.json()["display_name"] == "Alice"
    assert changed.json()["resume_text"] == text
    assert changed.json()["version"] == 3
    empty = client.patch(
        "/candidate/profile", headers=candidate, json={"version": changed.json()["version"], "resume_text": "", "skills": []}
    )
    assert empty.json()["resume_text"] == "" and empty.json()["skills"] == []
    assert (
        client.patch("/candidate/profile", headers=candidate, json={"version": empty.json()["version"]}).json()
        == empty.json()
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"display_name": " "},
        {"display_name": None},
        {"resume_text": None},
        {"skills": None},
        {"skills": "python"},
        {"skills": [1]},
        {"resume_text": 5},
        {"user_id": str(uuid.uuid4())},
        {"role": "employer"},
    ],
)
def test_profile_invalid_patch_is_atomic(client, account, payload):
    candidate, _ = account()
    initial = client.get("/candidate/profile", headers=candidate).json()
    assert (
        client.patch("/candidate/profile", headers=candidate, json={"version": initial["version"], **payload}).status_code
        == 422
    )
    assert client.get("/candidate/profile", headers=candidate).json() == initial


def test_profile_permission_matrix(client, account, job):
    candidate, candidate_id = account()
    other, _ = account()
    employer, _ = account("employer")
    outsider, _ = account("employer")
    path = f"/candidate/profiles/{candidate_id}"
    assert client.get(path).status_code == 401
    assert (
        client.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
    )
    assert client.get(path, headers=other).status_code == 403
    assert client.get(path, headers=employer).status_code == 403
    posting = job(employer)
    application = client.post(
        f"/candidate/jobs/{posting['id']}/applications", headers=candidate
    ).json()
    for version, state in enumerate(["Pending", "Interviewing", "Rejected", "Accepted"], start=1):
        assert (
            client.patch(
                f"/employer/applications/{application['application_id']}/status",
                headers=employer,
                json={"version": version, "status": state},
            ).status_code
            == 200
        )
        # 课程 FP-CAN-1：简历私有，雇主不得直接访问；与投递关系及状态无关。
        assert client.get(path, headers=employer).status_code == 403
    assert client.get(path, headers=outsider).status_code == 403
    assert (
        client.patch(
            "/candidate/profile", headers=employer, json={"version": 1, "resume_text": "stolen"}
        ).status_code
        == 403
    )
    assert client.get("/candidate/profile", headers=employer).status_code == 403
    assert (
        client.get(f"/candidate/profiles/{uuid.uuid4()}", headers=other).status_code
        == 403
    )
    incomplete, incomplete_id = account(complete=False)
    assert client.get("/candidate/profile", headers=incomplete).status_code == 404
    assert (
        client.get(
            f"/candidate/profiles/{incomplete_id}", headers=incomplete
        ).status_code
        == 404
    )


def _issue25_database_snapshot(engine):
    from sqlalchemy import text
    from sqlmodel import SQLModel
    with engine.begin() as connection:
        return {
            table.name: connection.execute(text(
                f"""SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text), '[]'::jsonb)
                    FROM "{table.name}" t"""
            )).scalar_one()
            for table in SQLModel.metadata.sorted_tables
        }


@pytest.mark.parametrize("operation,field", [
    ("candidate-create", "resume_text"), ("candidate-create", "skills"),
    ("employer-create", "company_description"),
    ("candidate-update", "resume_text"), ("candidate-update", "skills"),
    ("employer-update", "company_description"),
    ("job-create", "description"), ("job-create", "required_skills"),
    ("job-update", "description"), ("job-update", "required_skills"),
])
@pytest.mark.parametrize("bad", ["\ud800", "\udbff", "\udc00", "\udfff"],
                         ids=["high-start", "high-end", "low-start", "low-end"])
def test_issue25_invalid_wire_text_returns_422_without_database_changes(
    client, account, job, engine, operation, field, bad
):
    import json
    role = "candidate" if operation.startswith("candidate") else "employer"
    identity, _ = account(role, complete=not operation.endswith("-create") or operation=="job-create")
    method = "POST" if operation.endswith("-create") else "PATCH"
    if operation == "candidate-create":
        path, payload = "/users/candidate/profile", {"display_name": "Candidate"}
    elif operation == "employer-create":
        path, payload = "/users/employer/profile", {"company_name": "Company"}
    elif operation == "candidate-update":
        path = "/candidate/profile"
        payload = {"version": client.get(path, headers=identity).json()["version"]}
    elif operation == "employer-update":
        path = "/employer/company"
        payload = {"version": client.get(path, headers=identity).json()["version"]}
    elif operation == "job-create":
        path, payload = "/employer/jobs", {"title": "Good title", "description": "Good description"}
    else:
        posting = job(identity)
        path, payload = "/employer/jobs/" + posting["id"], {"version": posting["version"]}
    value = "ordinary" + bad + "text"
    payload[field] = ["python", value] if field in {"skills", "required_skills"} else value
    before = _issue25_database_snapshot(engine)
    response = client.request(method, path, headers={**identity, "Content-Type": "application/json"},
                              content=json.dumps(payload, ensure_ascii=True).encode("ascii"))
    assert response.status_code == 422
    assert "input" not in str(response.json())
    assert any(error["loc"][:2] == ["body", field] for error in response.json()["detail"])
    assert _issue25_database_snapshot(engine) == before


@pytest.mark.parametrize("role", ["candidate", "employer"])
def test_issue25_valid_json_surrogate_pairs_and_literal_escapes_round_trip(client, account, role):
    import json
    identity, _ = account(role)
    value = "Résumé 中文 🙂\n" + r"literal \ud800"
    path = "/candidate/profile" if role == "candidate" else "/employer/company"
    field = "resume_text" if role == "candidate" else "company_description"
    before = client.get(path, headers=identity).json()
    encoded = json.dumps({"version": before["version"], field: value}, ensure_ascii=True).encode("ascii")
    assert b"\\ud83d\\ude42" in encoded
    changed = client.patch(path, headers={**identity, "Content-Type": "application/json"}, content=encoded)
    assert changed.status_code == 200, changed.text
    assert changed.json()[field] == value
    assert client.get(path, headers=identity).json()[field] == value
