"""Issue 28: shared login quota and new-account password policy, on PostgreSQL."""
import pytest
from datetime import timedelta
from fastapi import HTTPException
from starlette.requests import Request
from sqlmodel import Session
from sqlmodel import select
from app.users.model import LoginRateLimit, Role, User, UserSession, utc_now
from app.users.security import hash_password, hash_session_token


@pytest.fixture
def service(engine):
    # 配置在全部测试夹具收集后初始化，避免污染其他模块的隔离数据库。
    from app.users import service
    return service

def test_issue28_login_has_a_bounded_quota(client):
    for _ in range(10):
        response = client.post("/users/login", json={
            "email": "quota-absent@example.com", "password": "fixed-negative-fixture"})
        assert response.status_code == 401
    response = client.post("/users/login", json={
        "email": "quota-absent@example.com", "password": "fixed-negative-fixture"})
    assert response.status_code == 429
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert "set-cookie" not in response.headers

def test_issue28_short_registration_has_no_side_effects(client, db):
    response = client.post("/users/register", json={
        "email": "short-password@example.com", "password": "1234567", "role": "candidate"})
    assert response.status_code == 422
    assert "set-cookie" not in response.headers
    assert db.exec(select(User)).all() == []

@pytest.mark.parametrize("role", ["candidate", "employer"])
@pytest.mark.parametrize("password", ["12345678", "密码长度恰好八字", "🙂" * 8, "  six!  "])
def test_issue28_eight_character_registration_and_exact_login(client, role, password):
    created = client.post("/users/register", json={
        "email": "boundary@example.com", "password": password, "role": role})
    assert created.status_code == 200, created.text
    logged_in = client.post("/users/login", json={
        "email": "boundary@example.com", "password": password})
    assert logged_in.status_code == 200
    assert logged_in.json()["user"]["role"] == role

@pytest.mark.parametrize("password", ["x", "1234567", "🙂" * 7])
def test_issue28_rejected_password_never_echoes_or_writes(client, db, password):
    response = client.post("/users/register", json={
        "email": "rejected@example.com", "password": password, "role": "employer"})
    assert response.status_code == 422
    assert "input" not in str(response.json())
    assert db.exec(select(User)).all() == []
    assert db.exec(select(UserSession)).all() == []

def request_from(ip):
    return Request({"type": "http", "client": (ip, 12345), "headers": []})

def quota_row(db, ip="unknown"):
    return db.get(LoginRateLimit, hash_session_token("login:" + ip))

def test_issue28_same_quota_across_emails_and_no_kdf_after_limit(client, db, monkeypatch, service):
    calls = []
    original = service.verify_password
    def trace(password, encoded):
        calls.append(encoded)
        return original(password, encoded)
    monkeypatch.setattr(service, "verify_password", trace)
    for i in range(10):
        assert client.post("/users/login", json={
            "email": f"absent-{i}@example.com", "password": "fixed-negative"}).status_code == 401
    expires = quota_row(db).expires_at
    for i in range(2):
        response = client.post("/users/login", json={
            "email": f"another-{i}@example.com", "password": "fixed-negative"})
        assert response.status_code == 429
        assert response.json() == {"detail": "Too many login attempts. Try again later."}
        assert response.headers["cache-control"] == "no-store"
    assert len(calls) == 10
    db.expire_all()
    assert quota_row(db).attempts == 11  # saturates, cannot overflow
    assert quota_row(db).expires_at == expires  # rejection cannot prolong the window
    assert db.exec(select(UserSession)).all() == []
    assert len(db.exec(select(LoginRateLimit)).all()) == 1

def test_issue28_correct_password_cannot_skip_exhausted_quota(client, account, db):
    account("candidate", complete=False)
    user = db.exec(select(User)).one()
    for _ in range(10):
        assert client.post("/users/login", json={
            "email": user.email, "password": "fixed-negative"}).status_code == 401
    response = client.post("/users/login", json={
        "email": user.email, "password": "test-local-password", "remember_me": True})
    assert response.status_code == 429
    assert len(db.exec(select(UserSession)).all()) == 1

def test_issue28_successes_also_consume_quota(client, account, db):
    account("employer", complete=False)
    user = db.exec(select(User)).one()
    for _ in range(10):
        assert client.post("/users/login", json={
            "email": user.email, "password": "test-local-password"}).status_code == 200
    assert client.post("/users/login", json={
        "email": user.email, "password": "test-local-password"}).status_code == 429

def test_issue28_malformed_requests_are_counted_before_validation(client, db):
    for _ in range(10):
        assert client.post("/users/login", json={}).status_code == 422
    assert client.post("/users/login", json={}).status_code == 429
    assert quota_row(db).attempts == 11
    assert db.exec(select(UserSession)).all() == []

def test_issue28_expired_window_recovers_without_changing_other_ip(engine, db, service):
    for _ in range(10):
        service.enforce_login_rate_limit(request_from("192.0.2.1"), db)
    row = quota_row(db, "192.0.2.1")
    row.expires_at = utc_now() - timedelta(seconds=1)
    db.add(row)
    db.commit()
    # New Sessions represent independent requests/process-local application state.
    with Session(engine) as fresh:
        service.enforce_login_rate_limit(request_from("192.0.2.1"), fresh)
        service.enforce_login_rate_limit(request_from("192.0.2.2"), fresh)
    db.expire_all()
    assert quota_row(db, "192.0.2.1").attempts == 1
    assert quota_row(db, "192.0.2.2").attempts == 1

def test_issue28_new_session_cannot_reset_live_quota(engine, db, service):
    for _ in range(10):
        service.enforce_login_rate_limit(request_from("192.0.2.3"), db)
    with Session(engine) as fresh:
        with pytest.raises(HTTPException) as error:
            service.enforce_login_rate_limit(request_from("192.0.2.3"), fresh)
    assert error.value.status_code == 429
    service.enforce_login_rate_limit(request_from("192.0.2.4"), db)

def test_issue28_atomic_reservation_under_concurrent_requests(engine, db, service):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    barrier = Barrier(12)
    def reserve(_):
        with Session(engine) as session:
            barrier.wait(timeout=20)
            try:
                service.enforce_login_rate_limit(request_from("192.0.2.5"), session)
                return 200
            except HTTPException as error:
                return error.status_code
    with ThreadPoolExecutor(max_workers=12) as workers:
        results = list(workers.map(reserve, range(12)))
    assert sorted(results) == [200] * 10 + [429] * 2
    assert quota_row(db, "192.0.2.5").attempts == 11

def test_issue28_expired_quota_cleanup_is_bounded(db, service):
    for i in range(102):
        db.add(LoginRateLimit(
            client_hash=f"{i:064x}", attempts=1, expires_at=utc_now() - timedelta(seconds=5)))
    db.commit()
    service.enforce_login_rate_limit(request_from("192.0.2.6"), db)
    rows = db.exec(select(LoginRateLimit)).all()
    assert len(rows) == 3  # one live + two remaining expired records
    assert quota_row(db, "192.0.2.6").attempts == 1

def test_issue28_legacy_short_password_still_authenticates(client, db):
    user = User(email="legacy@example.com", role=Role.Candidate,
                hashed_password=hash_password("x"))
    db.add(user)
    db.commit()
    response = client.post("/users/login", json={"email": user.email, "password": "x"})
    assert response.status_code == 200
    assert response.json()["user"]["email"] == user.email

def test_issue28_forwarding_headers_do_not_select_quota(client, db):
    for i in range(10):
        response = client.post("/users/login",
            headers={"X-Forwarded-For": f"192.0.2.{i+1}", "X-Real-IP": f"192.0.2.{i+1}"},
            json={"email": "absent@example.com", "password": "fixed-negative"})
        assert response.status_code == 401
    response = client.post("/users/login", headers={"X-Forwarded-For": "198.51.100.1"},
        json={"email": "absent@example.com", "password": "fixed-negative"})
    assert response.status_code == 429
    assert len(db.exec(select(LoginRateLimit)).all()) == 1

def test_issue28_canonical_ipv6_shares_quota(db, service):
    for _ in range(10):
        service.enforce_login_rate_limit(request_from("2001:db8::1"), db)
    with pytest.raises(HTTPException) as error:
        service.enforce_login_rate_limit(request_from("2001:0db8:0:0:0:0:0:1"), db)
    assert error.value.status_code == 429


