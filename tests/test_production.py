"""
[tests/test_production.py] 운영 수준 기능 테스트
=========================================================
 1) 관측성   요청 ID·보안 헤더·healthz/readyz·예상 못 한 오류(500) 응답 형식
 2) 속도 제한 로그인/가입 429 + Retry-After
 3) 관리자 키 운영자별 키·키 교체·감사로그 행위자
 4) 정리 작업 만료 바코드 삭제(사용된 바코드·최근 바코드는 보존), Nonce 삭제
 5) 출금     신청→완료/거절, 멱등, 한도·KYC·PIN, 동시 처리, 원장 정합성, 계좌 비보관
 6) 정책     취소 환원은 보유한도를 넘어도 항상 성공
"""
import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app import config, maintenance, ratelimit
from app.db import SessionLocal, utcnow
from app.main import app
from app.models import AuditLog, Barcode, LedgerEntry, RequestNonce, Wallet, Withdrawal
from app.security import barcode_hash, new_barcode_value
from app.services import withdrawals as wd_svc
from conftest import ADMIN, deposit, make_member, make_pos, new_barcode


@pytest.fixture
def limits_on(monkeypatch):
    """속도 제한을 켜고(기본은 테스트에서 꺼져 있음) 카운터를 비운다."""
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", True)
    ratelimit.reset()
    yield
    ratelimit.reset()


# ---------------------------------------------------------------- 1) 관측성
def test_request_id_and_security_headers(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert len(r.headers["x-request-id"]) >= 8
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    # 형식에 맞는 요청 ID 는 그대로 이어받고, 이상한 값(로그 위조 시도)은 버리고 새로 만든다
    assert client.get("/healthz", headers={"X-Request-ID": "trace-abc-12345"}).headers["x-request-id"] == "trace-abc-12345"
    bad = client.get("/healthz", headers={"X-Request-ID": "evil\tvalue with spaces"}).headers["x-request-id"]
    assert bad != "evil\tvalue with spaces" and " " not in bad


def test_readyz_checks_database(client):
    assert client.get("/readyz").json() == {"status": "ready"}


def test_unhandled_error_hides_internals():
    @app.get("/__boom", include_in_schema=False)
    def boom():
        raise RuntimeError("secret internal detail")

    c = TestClient(app, raise_server_exceptions=False)
    r = c.get("/__boom", headers={"X-Request-ID": "trace-boom-0001"})
    assert r.status_code == 500
    body = r.json()["error"]
    assert body["code"] == "INTERNAL_ERROR" and body["request_id"] == "trace-boom-0001"
    assert "secret" not in r.text


def test_console_page_served(client):
    r = client.get("/console")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "Content-Security-Policy" in r.headers


# ---------------------------------------------------------------- 2) 속도 제한
def test_login_rate_limit(client, limits_on, monkeypatch):
    monkeypatch.setattr(config, "RATE_LOGIN_PER_MIN", 3)
    body = {"login_id": "nobody_rl", "password": "x" * 12}
    assert [client.post("/v1/auth/login", json=body).status_code for _ in range(3)] == [401, 401, 401]
    r = client.post("/v1/auth/login", json=body)
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
    assert int(r.headers["retry-after"]) >= 1
    # 다른 아이디는 별도 카운터
    assert client.post("/v1/auth/login", json={**body, "login_id": "other_rl"}).status_code == 401


def test_signup_rate_limit(client, limits_on, monkeypatch):
    monkeypatch.setattr(config, "RATE_SIGNUP_PER_HOUR", 2)
    codes = []
    for i in range(3):
        codes.append(client.post("/v1/auth/signup", json={"login_id": f"rl_user_{i}", "password": "Passw0rd!Long",
                                                          "name": "홍길동", "phone": "01012345678",
                                                          "pin": "482910"}).status_code)
    assert codes == [201, 201, 429]


# ---------------------------------------------------------------- 3) 관리자 키
def test_multiple_admin_keys_and_audit_actor(client, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_API_KEY", "kim=key-kim-1,lee=key-lee-2")
    assert client.get("/v1/admin/merchants").status_code == 403                       # 키 없음
    assert client.get("/v1/admin/merchants", headers={"X-Admin-Key": "test-admin-key"}).status_code == 403  # 옛 키 폐기됨
    m = make_member(client, "user_actor") if False else None  # noqa: F841 (회원 생성은 아래 KYC 호출 대상만 필요)
    r = client.post("/v1/auth/signup", json={"login_id": "user_actor", "password": "Passw0rd!Long", "name": "홍길동",
                                             "phone": "01012345678", "pin": "482910"})
    mid = r.json()["member_id"]
    assert client.post(f"/v1/admin/members/{mid}/kyc", headers={"X-Admin-Key": "key-kim-1"}).status_code == 200
    assert client.post(f"/v1/admin/members/{mid}/kyc", headers={"X-Admin-Key": "key-lee-2"}).status_code == 200
    logs = client.get("/v1/admin/audit-logs", headers={"X-Admin-Key": "key-kim-1"}, params={"action": "KYC_VERIFIED"}).json()
    assert {x["actor"] for x in logs if x["target"] == str(mid)} == {"kim", "lee"}


# ---------------------------------------------------------------- 4) 정리 작업
def test_cleanup_purges_only_stale_unused_barcodes(client):
    m = make_member(client, "user_clean")
    old = utcnow() - timedelta(hours=config.BARCODE_RETENTION_HOURS + 2)
    recent = utcnow() - timedelta(minutes=10)
    with SessionLocal() as db:
        def add(status, exp):
            v = new_barcode_value()
            b = Barcode(member_id=m["id"], token_hash=barcode_hash(v), status=status, expires_at=exp)
            db.add(b)
            db.flush()
            return b.id
        stale_issued, stale_revoked = add("ISSUED", old), add("REVOKED", old)
        stale_used, fresh_expired = add("USED", old), add("ISSUED", recent)
        fresh_valid = add("ISSUED", utcnow() + timedelta(minutes=3))
        db.add(RequestNonce(terminal_id=999, nonce="stale-nonce-1", created_at=utcnow() - timedelta(hours=1)))
        db.add(RequestNonce(terminal_id=999, nonce="fresh-nonce-1"))
        db.commit()

    out = client.post("/v1/admin/maintenance/cleanup", headers=ADMIN).json()
    assert out["barcodes"] >= 2 and out["nonces"] >= 1
    with SessionLocal() as db:
        alive = set(db.scalars(select(Barcode.id).where(Barcode.id.in_(
            [stale_issued, stale_revoked, stale_used, fresh_expired, fresh_valid]))))
        assert alive == {stale_used, fresh_expired, fresh_valid}   # 결제에 쓰인 것·최근 것은 보존
        assert db.scalar(select(RequestNonce.nonce).where(RequestNonce.nonce == "stale-nonce-1")) is None
        assert db.scalar(select(RequestNonce.nonce).where(RequestNonce.nonce == "fresh-nonce-1")) == "fresh-nonce-1"
    assert maintenance.run_once()["barcodes"] == 0               # 두 번째 실행은 지울 것이 없다(멱등)


# ---------------------------------------------------------------- 5) 출금
def _withdraw(client, m, amount=10_000, rid="req-0001-aaaa", pin=None, bank="088", acct="110123456789"):
    return client.post("/v1/me/withdrawals", headers=m["h"], json={
        "amount": amount, "bank_code": bank, "account_no": acct, "pin": pin or m["pin"], "client_request_id": rid})


def _balance(client, m):
    return client.get("/v1/me/wallet", headers=m["h"]).json()["balance"]


def _payable_net(ref):
    with SessionLocal() as db:
        return db.scalar(select(func.coalesce(func.sum(LedgerEntry.credit - LedgerEntry.debit), 0)).where(
            LedgerEntry.account == "WITHDRAW_PAYABLE", LedgerEntry.ref_id == ref))


def test_withdraw_request_complete_flow(client):
    m = make_member(client, "user_wd1")
    deposit(client, m["wallet"], 50_000, "BANK-WD1")
    r = _withdraw(client, m, 20_000, "wd1-req-0001")
    assert r.status_code == 201, r.text
    wd = r.json()
    assert wd["status"] == "REQUESTED" and wd["account"] == "********6789"
    assert "110123456789" not in r.text                          # 실계좌번호는 응답에 없다
    with SessionLocal() as db:                                   # DB 에도 없다
        row = db.scalar(select(Withdrawal).where(Withdrawal.withdrawal_no == wd["withdrawal_no"]))
        assert "110123456789" not in " ".join(str(getattr(row, c.name)) for c in row.__table__.columns)
    assert _balance(client, m) == 30_000                         # 신청 즉시 차감

    # 같은 요청 ID 재전송 → 200, 이중 차감 없음 / 내용이 다르면 409
    r2 = _withdraw(client, m, 20_000, "wd1-req-0001")
    assert r2.status_code == 200 and r2.json()["withdrawal_no"] == wd["withdrawal_no"]
    assert _withdraw(client, m, 5_000, "wd1-req-0001").status_code == 409
    assert _balance(client, m) == 30_000

    # 운영자 목록(대기)에 보이고, 완료 처리(멱등)
    pend = client.get("/v1/admin/withdrawals", headers=ADMIN, params={"status": "REQUESTED"}).json()
    wid = [x["id"] for x in pend if x["withdrawal_no"] == wd["withdrawal_no"]][0]
    assert _payable_net(wd["withdrawal_no"]) == 20_000           # 지급 예정금으로 옮겨진 상태
    done = client.post(f"/v1/admin/withdrawals/{wid}/complete", headers=ADMIN)
    assert done.status_code == 200 and done.json()["status"] == "COMPLETED"
    assert client.post(f"/v1/admin/withdrawals/{wid}/complete", headers=ADMIN).json()["status"] == "COMPLETED"
    assert _payable_net(wd["withdrawal_no"]) == 0                # 송금 완료 → 지급 예정금 소멸
    assert client.post(f"/v1/admin/withdrawals/{wid}/reject", headers=ADMIN, json={"reason": "x"}).status_code == 409
    assert _balance(client, m) == 30_000
    mine = client.get("/v1/me/withdrawals", headers=m["h"]).json()
    assert mine[0]["status"] == "COMPLETED"
    types = [t["type"] for t in client.get("/v1/me/transactions", headers=m["h"]).json()]
    assert "WITHDRAW" in types


def test_withdraw_reject_refunds_wallet(client):
    m = make_member(client, "user_wd2")
    deposit(client, m["wallet"], 30_000, "BANK-WD2")
    wd = _withdraw(client, m, 12_000, "wd2-req-0001").json()
    wid = [x["id"] for x in client.get("/v1/admin/withdrawals", headers=ADMIN).json()
           if x["withdrawal_no"] == wd["withdrawal_no"]][0]
    assert _balance(client, m) == 18_000
    r = client.post(f"/v1/admin/withdrawals/{wid}/reject", headers=ADMIN, json={"reason": "계좌 오류"})
    assert r.status_code == 200 and r.json()["status"] == "REJECTED" and r.json()["reject_reason"] == "계좌 오류"
    assert _balance(client, m) == 30_000                         # 환원
    assert client.post(f"/v1/admin/withdrawals/{wid}/reject", headers=ADMIN, json={}).json()["status"] == "REJECTED"
    assert _balance(client, m) == 30_000                         # 재거절해도 이중 환원 없음
    assert client.post(f"/v1/admin/withdrawals/{wid}/complete", headers=ADMIN).status_code == 409
    assert _payable_net(wd["withdrawal_no"]) == 0
    assert client.post("/v1/admin/withdrawals/999999/complete", headers=ADMIN).status_code == 404


def test_withdraw_validation_and_limits(client, monkeypatch):
    m = make_member(client, "user_wd3")
    deposit(client, m["wallet"], 100_000, "BANK-WD3")
    assert _withdraw(client, m, 500, "wd3-min-0001").json()["error"]["code"] == "INVALID_AMOUNT"       # 최소 1,000원
    assert _withdraw(client, m, 5_000, "wd3-bank-001", bank="12").json()["error"]["code"] == "INVALID_BANK"
    assert _withdraw(client, m, 5_000, "wd3-acct-001", acct="12ab").json()["error"]["code"] == "INVALID_ACCOUNT"
    assert _withdraw(client, m, 200_000, "wd3-bal-0001").json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert _balance(client, m) == 100_000                                                              # 실패는 롤백
    # PIN 오류
    r = _withdraw(client, m, 5_000, "wd3-pin-0001", pin="000111")
    assert r.status_code == 401 and r.json()["error"]["code"] == "PIN_MISMATCH"
    # 일 한도
    monkeypatch.setattr(config, "WITHDRAW_DAILY_LIMIT", 30_000)
    assert _withdraw(client, m, 20_000, "wd3-lim-0001").status_code == 201
    r = _withdraw(client, m, 20_000, "wd3-lim-0002")
    assert r.status_code == 422 and r.json()["error"]["code"] == "DAILY_LIMIT_EXCEEDED"
    # 인증 없이는 불가
    assert client.post("/v1/me/withdrawals", json={}).status_code in (401, 422)


def test_withdraw_requires_kyc(client):
    m = make_member(client, "user_wd4", kyc=False)
    deposit(client, m["wallet"], 30_000, "BANK-WD4")
    r = _withdraw(client, m, 5_000, "wd4-kyc-0001")
    assert r.status_code == 403 and r.json()["error"]["code"] == "KYC_REQUIRED"
    assert _balance(client, m) == 30_000


def test_withdraw_blocked_when_wallet_suspended(client):
    m = make_member(client, "user_wd5")
    deposit(client, m["wallet"], 30_000, "BANK-WD5")
    with SessionLocal() as db:
        db.execute(update(Wallet).where(Wallet.id == m["wallet"]).values(status="SUSPENDED"))
        db.commit()
    r = _withdraw(client, m, 5_000, "wd5-susp-001")
    assert r.status_code == 422 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert _balance(client, m) == 30_000


def test_withdraw_complete_and_reject_race_has_one_winner(client):
    """운영자 두 명이 같은 건을 동시에 완료/거절해도 한쪽만 반영되고, 돈과 원장이 어긋나지 않는다."""
    m = make_member(client, "user_wd6")
    deposit(client, m["wallet"], 40_000, "BANK-WD6")
    wd = _withdraw(client, m, 15_000, "wd6-race-001").json()
    with SessionLocal() as db:
        wid = db.scalar(select(Withdrawal.id).where(Withdrawal.withdrawal_no == wd["withdrawal_no"]))
    results = []

    def worker(kind):
        with SessionLocal() as db:
            try:
                (wd_svc.complete(db, wid) if kind == "c" else wd_svc.reject(db, wid, "race"))
                results.append(kind)
            except Exception as e:  # noqa: BLE001
                results.append(getattr(e, "code", repr(e)))

    ths = [threading.Thread(target=worker, args=(k,)) for k in ("c", "r", "c", "r")]
    [t.start() for t in ths]
    [t.join() for t in ths]
    with SessionLocal() as db:
        final = db.scalar(select(Withdrawal.status).where(Withdrawal.id == wid))
    assert final in ("COMPLETED", "REJECTED"), results
    expected_bal = 25_000 if final == "COMPLETED" else 40_000
    assert _balance(client, m) == expected_bal, (final, results)
    assert _payable_net(wd["withdrawal_no"]) == 0


def test_ledger_still_balances_with_withdrawals():
    with SessionLocal() as db:
        d, c = db.execute(select(func.sum(LedgerEntry.debit), func.sum(LedgerEntry.credit))).one()
        assert d == c and d > 0
        bal = db.scalar(select(func.sum(Wallet.balance)))
        led = db.scalar(select(func.sum(LedgerEntry.credit - LedgerEntry.debit)).where(LedgerEntry.account.like("WALLET:%")))
        assert bal == led


# ---------------------------------------------------------------- 6) 정책
def test_cancel_refund_ignores_holding_limit(client):
    """취소 환원은 '내 돈 돌려주기'이므로, 그 사이 충전해서 보유한도를 넘더라도 항상 성공한다."""
    m = make_member(client, "user_refund_cap", kyc=False)        # 한도 500,000
    _, pos = make_pos(client, "SEVEN_RFC", biz="151-51-51515")
    deposit(client, m["wallet"], 400_000, "BANK-RFC-1")
    bar = new_barcode(client, m)
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "RFC-1", "barcode": bar["barcode"], "amount": 300_000})
    pno = r.json()["payment_no"]
    assert deposit(client, m["wallet"], 400_000, "BANK-RFC-2").status_code == 201   # 잔액 500,000(한도)
    assert deposit(client, m["wallet"], 1_000, "BANK-RFC-3").status_code == 422     # 더는 충전 불가
    assert pos.call("POST", f"/v1/pos/payments/{pno}/cancel", {"merchant_cancel_no": "RFC-C1"}).status_code == 201
    assert _balance(client, m) == 800_000                        # 한도를 넘어도 환원 성공
