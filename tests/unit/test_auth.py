"""FP-AUTH-1/2/3与FP-SEC-2：账户、凭据、会话和拒绝合同。"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from app.main import app
from app.users import security, service
from app.users.model import Role, UserSession
from app.users.schema import AuthResponse, UserCreate, UserPublic

NOW = datetime(2030, 5, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("role", list(Role))
def test_fp_auth_1_registration_and_session_lifecycle(db, actors, monkeypatch, role):
    request = UserCreate(
        email="unit@example.com", password="local-unit-only", role=role
    )
    created = service.create_user(db, request)
    assert created.email == request.email and created.role == role
    assert security.verify_password(request.password, created.hashed_password)
    db.commit.assert_called_once()
    monkeypatch.setattr(service, "utc_now", lambda: NOW)
    db.reset_mock()
    raw, row = service.create_session(db, created, remember_me=False)
    assert row.user_id == created.id
    assert row.token_hash == security.hash_session_token(raw) != raw
    assert row.csrf_token and row.csrf_token != raw
    assert row.expires_at == NOW + service.session_lifetime(False)
    service.revoke_session(db, row)
    db.delete.assert_called_once_with(row)
    assert db.commit.call_count == 2


def test_fp_auth_1_duplicate_identifier_is_rejected(db, actors, result):
    db.exec.return_value = result(first=actors[0])
    with pytest.raises(ValueError, match="User already exists"):
        service.create_user(
            db, UserCreate(email=actors[0].email, password="test-password", role=Role.Candidate)
        )
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "field,value", [("email", "invalid"), ("password", ""), ("role", "admin")]
)
def test_fp_auth_1_invalid_registration(field, value):
    payload = dict(email="normal@example.com", password="test-password", role="candidate")
    payload[field] = value
    with pytest.raises(ValidationError):
        UserCreate(**payload)


def test_fp_auth_1_login_checks_actual_password(db, actors, result):
    user = actors[0]
    user.hashed_password = security.hash_password("correct")
    db.exec.return_value = result(first=user)
    assert service.authenticate_user(db, user.email, "correct") is user
    assert service.authenticate_user(db, user.email, "wrong") is None
    db.exec.return_value = result()
    assert service.authenticate_user(db, "missing@example.com", "correct") is None


@pytest.mark.parametrize("account_exists", [False, True])
def test_issue27_failed_login_always_verifies_one_password(
    db, actors, result, monkeypatch, account_exists
):
    user = actors[0]
    user.hashed_password = security.hash_password("known-correct-password")
    db.exec.return_value = result(first=user if account_exists else None)
    verified_hashes = []

    def record_verification(password, hashed_password):
        verified_hashes.append(hashed_password)
        return security.verify_password(password, hashed_password)

    monkeypatch.setattr(service, "verify_password", record_verification)

    assert service.authenticate_user(db, user.email, "fixed-wrong-password") is None
    assert len(verified_hashes) == 1
    assert verified_hashes[0].startswith("$argon2id$")
    assert verified_hashes[0].split("$")[1:4] == user.hashed_password.split("$")[1:4]
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_issue27_unknown_account_stays_unauthenticated_if_verification_succeeds(
    db, monkeypatch
):
    verified_hashes = []

    def accept_verification(password, hashed_password):
        verified_hashes.append(hashed_password)
        return True

    monkeypatch.setattr(service, "verify_password", accept_verification)

    assert service.authenticate_user(db, "missing@example.com", "synthetic") is None
    assert verified_hashes == [security.DUMMY_PASSWORD_HASH]
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_issue27_unknown_account_reuses_hash_without_hashing_per_request(
    db, monkeypatch
):
    def forbid_hashing(*args, **kwargs):
        pytest.fail("Login must reuse the startup dummy hash")

    monkeypatch.setattr(security.PasswordHasher, "hash", forbid_hashing)

    for password in ("fixed-wrong-password-a", "fixed-wrong-password-b"):
        assert service.authenticate_user(db, "missing@example.com", password) is None
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("account_exists", [False, True])
def test_issue27_login_failures_keep_the_generic_response(
    db, actors, result, monkeypatch, account_exists
):
    from app.db.session import get_db

    user = actors[0]
    user.hashed_password = security.hash_password("known-correct-password")
    db.exec.return_value = result(first=user if account_exists else None)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)

    with TestClient(app) as client:
        response = client.post(
            "/users/login",
            json={"email": user.email, "password": "fixed-wrong-password"},
        )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert "set-cookie" not in response.headers
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_fp_auth_2_salted_hash_and_password_verification():
    first, second = security.hash_password("same"), security.hash_password("same")
    assert (
        first != second and first.startswith("$argon2") and second.startswith("$argon2")
    )
    assert security.verify_password("same", first)
    assert not security.verify_password("wrong", first)


def test_fp_auth_2_response_has_no_authentication_secrets(actors):
    user = actors[0]
    body = AuthResponse(
        user=UserPublic(
            id=user.id, email=user.email, role=user.role, profile_completed=False
        )
    ).model_dump()
    assert set(body) == {"user"}
    assert set(body["user"]) == {"id", "email", "role", "profile_completed"}


@pytest.mark.parametrize(
    "path,fields,missing",
    [
        ("/users/login", {}, "email"),
        ("/users/register", {"email": "unit@example.com"}, "role"),
    ],
)
def test_fp_auth_2_validation_errors_do_not_echo_password(path, fields, missing):
    """登录或注册缺少必填字段时，只返回校验详情，且不回显密码。"""
    password = "synthetic-validation-password"

    with TestClient(app) as client:
        response = client.post(path, json={**fields, "password": password})

    assert response.status_code == 422
    assert password not in response.text
    assert response.json() == {
        "detail": [{"loc": ["body", missing], "msg": "Field required", "type": "missing"}]
    }
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("token", [None, "unknown-token"])
def test_fp_auth_3_unauthenticated_is_401(db, token):
    with pytest.raises(HTTPException) as caught:
        service.get_valid_session(db, token)
    assert caught.value.status_code == 401


def test_fp_auth_3_expired_session_is_revoked(db, actors, result, monkeypatch):
    monkeypatch.setattr(service, "utc_now", lambda: NOW)
    row = UserSession(
        user_id=actors[0].id, token_hash="hash", csrf_token="csrf", expires_at=NOW
    )
    db.exec.return_value = result(first=row)
    with pytest.raises(HTTPException) as caught:
        service.get_valid_session(db, "token")
    assert caught.value.status_code == 401
    db.delete.assert_called_once_with(row)
    db.commit.assert_called_once()


def test_fp_auth_3_valid_session_and_role_guards(db, actors, result, monkeypatch):
    monkeypatch.setattr(service, "utc_now", lambda: NOW)
    row = SimpleNamespace(expires_at=NOW + timedelta(seconds=1), user=actors[0])
    db.exec.return_value = result(first=row)
    assert service.get_valid_session(db, "valid") is row
    assert service.get_current_user(row) is actors[0]
    assert service.require_candidate(actors[0]) is actors[0]
    assert service.require_employer(actors[1]) is actors[1]
    for guard, user in [
        (service.require_candidate, actors[1]),
        (service.require_employer, actors[0]),
    ]:
        with pytest.raises(HTTPException) as caught:
            guard(user)
        assert caught.value.status_code == 403


@pytest.mark.parametrize(
    "method,token,accepted",
    [
        ("GET", None, True),
        ("POST", None, False),
        ("PATCH", "wrong", False),
        ("DELETE", "right", True),
    ],
)
def test_fp_auth_3_csrf_contract(method, token, accepted):
    request = Request({"type": "http", "method": method})
    session = SimpleNamespace(csrf_token="right")
    if accepted:
        assert service.require_csrf(request, session, token) is session
    else:
        with pytest.raises(HTTPException) as caught:
            service.require_csrf(request, session, token)
        assert caught.value.status_code == 403


def test_fp_sec_2_email_is_a_bound_value(db):
    from sqlalchemy.dialects import postgresql

    ordinary_text = "ordinary'quote;--@example.com"
    service.get_user_by_email(db, ordinary_text)
    query = db.exec.call_args.args[0].compile(dialect=postgresql.dialect())
    assert ordinary_text in query.params.values()
    assert ordinary_text not in str(query)


def test_fp_auth_3_openapi_documents_actual_error_shapes():
    """错误响应声明覆盖已有的拒绝合同，且与真实未认证响应一致。"""
    from app.main import app
    from fastapi.testclient import TestClient

    schema = app.openapi()
    account_codes = {
        ("/users/register", "post"): (400,),
        ("/users/login", "post"): (400, 401, 429),
        ("/users/logout", "post"): (401, 403),
        ("/users/me", "get"): (401,),
        ("/users/candidate/profile", "post"): (401, 403, 409),
        ("/users/employer/profile", "post"): (401, 403, 409),
    }
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            if method not in {"get", "post", "patch", "delete"}:
                continue
            codes = account_codes.get((path, method), (401, 403))
            if path.startswith(("/candidate", "/employer")) and (
                "{" in path or path.endswith(("/profile", "/company"))
            ):
                codes = (*codes, 404)
            for code in codes:
                definition = operation["responses"][str(code)]["content"]["application/json"]["schema"]
                if "$ref" in definition:
                    definition = schema["components"]["schemas"][definition["$ref"].rsplit("/", 1)[-1]]
                assert "detail" in definition["required"]
                assert definition["properties"]["detail"]["type"] == "string"
    with TestClient(app) as client:
        actual = client.get("/candidate/jobs")
    assert actual.status_code == 401
    assert actual.json() == {"detail": "Not authenticated"}

@pytest.mark.parametrize("resource", ["booking", "job", "status"])
@pytest.mark.parametrize("scope", ["owner", "foreign", "missing", "wrong-role", "anonymous"])
@pytest.mark.parametrize("body_kind", ["missing", "invalid"])
def test_issue47_authorization_precedes_body_field_validation(
    db, actors, result, resource, scope, body_kind
):
    from uuid import uuid4
    from app.db.session import get_db
    from app.employer.model import Application, Job

    candidate, employer = actors
    job = Job(
        employer_id=employer.id if scope == "owner" else uuid4(),
        title="Job", description="Description"
    )
    application = Application(
        candidate_id=candidate.id if scope == "owner" else uuid4(), job_id=job.id
    )
    db.exec.return_value = result(first=None if scope == "missing" else application)
    db.get.return_value = None if scope == "missing" else job
    if resource == "booking":
        path = f"/candidate/applications/{application.id}/booking"
        method, valid_actor = "POST", candidate
        invalid = {"slot_id": "not-a-uuid"}
    elif resource == "job":
        path = f"/employer/jobs/{job.id}"
        method, valid_actor = "PATCH", employer
        invalid = {"version": 1, "title": ""}
    else:
        path = f"/employer/applications/{application.id}/status"
        method, valid_actor = "PATCH", employer
        invalid = {"version": 1, "status": "not-a-status"}
    actor = employer if resource == "booking" else candidate
    if scope != "wrong-role":
        actor = valid_actor

    def identity():
        if scope == "anonymous":
            raise HTTPException(401, "Not authenticated")
        return actor

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[service.get_current_user] = identity
    try:
        response = TestClient(app).request(
            method, path, json={} if body_kind == "missing" else invalid
        )
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
    expected = {"owner": 422, "foreign": 403, "missing": 404,
                "wrong-role": 403, "anonymous": 401}[scope]
    assert response.status_code == expected, response.text
    if scope == "foreign":
        expected_detail = ("Not the owner of this application" if resource == "booking"
                           else "Not the owner of this job")
        assert response.json() == {"detail": expected_detail}
    db.add.assert_not_called()
    db.execute.assert_not_called()
    db.commit.assert_not_called()

@pytest.mark.parametrize("password", ["abcd\nefgh1", "abcd\refgh1", "abcd\r\nefgh1"])
def test_issue59_registration_rejects_single_line_incompatible_passwords(password):
    with pytest.raises(ValidationError):
        UserCreate(email="line@example.com", password=password, role="candidate")


def test_issue62_logout_route_revokes_session_and_clears_both_cookies(db, actors, monkeypatch):
    from app.db.session import get_db
    from app.users import router
    row = UserSession(user_id=actors[0].id, token_hash="synthetic", csrf_token="synthetic")
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[service.require_csrf] = lambda: row
    try:
        response = TestClient(app).post("/users/logout")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
    assert response.status_code == 204
    db.delete.assert_called_once_with(row)
    db.commit.assert_called_once()
    cookies = response.headers.get_list("set-cookie")
    assert any(c.startswith("session=") and "Max-Age=0" in c for c in cookies)
    assert any(c.startswith("csrf_token=") and "Max-Age=0" in c for c in cookies)

@pytest.mark.parametrize("binding", ["same", "different", "omitted"])
def test_issue58_editor_identity_binding_is_checked_before_profile_fields(db, actors, monkeypatch, binding):
    from app.db.session import get_db
    row = UserSession(user_id=actors[1].id, token_hash="synthetic", csrf_token="synthetic")
    row.user = actors[1]
    headers = {} if binding == "omitted" else {
        "X-Expected-User-ID": str(actors[1 if binding == "same" else 0].id)
    }
    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[service.require_csrf] = lambda: row
    try:
        response = TestClient(app).patch("/employer/company", json={}, headers=headers)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
    assert response.status_code == (403 if binding == "different" else 422)
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("password", [" spaces stay ", "中文密码含八个字符", "pässword-🙂", "ordinary123"])
def test_issue59_supported_passwords_are_preserved(password):
    data = UserCreate(email="supported@example.com", password=password, role="candidate")
    assert data.password == password
