"""
[tests/test_pg_charge.py] PG 실결제(충전·환불·웹훅) 시나리오
=========================================================
실제 PG 서버 대신 '가짜 토스 서버'(httpx MockTransport)를 끼워, 우리 코드가 PG 와 주고받는 요청·응답과
돈이 틀어지는 경계 상황(위변조·시간 초과·중복·한도 초과·외부 취소)을 검증한다.
가짜 서버는 PG 의 상태 전이(IN_PROGRESS → DONE → CANCELED)와 오류 코드를 실제 API 처럼 흉내 낸다.
"""
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app import config, maintenance, pg
from app.db import SessionLocal, utcnow
from app.models import ChargeOrder, LedgerEntry, Wallet, Withdrawal

from conftest import ADMIN, make_member


class FakeToss:
    """토스 결제 API 흉내: 결제창 인증을 마친 결제(IN_PROGRESS)를 test 가 등록하고, 서버가 confirm/cancel 한다."""

    def __init__(self):
        self.payments: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.confirm_mode = "ok"   # ok | decline | timeout(돈은 빠졌는데 응답 유실)
        self.cancel_mode = "ok"    # ok | reject | timeout(취소는 됐는데 응답 유실)

    def authenticate(self, key: str, order_id: str, amount: int):
        self.payments[key] = {"paymentKey": key, "orderId": order_id, "totalAmount": amount, "status": "IN_PROGRESS",
                              "method": "", "receipt": {"url": ""}}

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"].startswith("Basic ")  # 비밀키 Basic 인증
        self.calls.append((req.method, req.url.path))
        body = json.loads(req.content) if req.content else {}
        path = req.url.path
        if path == "/v1/payments/confirm":
            p = self.payments.get(body["paymentKey"])
            if not p:
                return httpx.Response(404, json={"code": "NOT_FOUND_PAYMENT", "message": "없는 결제"})
            if self.confirm_mode == "decline":
                return httpx.Response(400, json={"code": "REJECT_CARD_COMPANY", "message": "카드사에서 거절했습니다"})
            if body["orderId"] != p["orderId"] or body["amount"] != p["totalAmount"]:
                return httpx.Response(400, json={"code": "INVALID_REQUEST", "message": "금액/주문 불일치"})
            if p["status"] == "DONE":
                return httpx.Response(400, json={"code": "ALREADY_PROCESSED_PAYMENT", "message": "이미 처리됨"})
            p.update(status="DONE", method="카드", receipt={"url": "https://receipt.test/" + p["paymentKey"]})
            if self.confirm_mode == "timeout":
                raise httpx.ReadTimeout("응답 유실")
            return httpx.Response(200, json=p)
        if path.startswith("/v1/payments/") and path.endswith("/cancel"):
            p = self.payments[path.split("/")[3]]
            if self.cancel_mode == "reject":
                return httpx.Response(400, json={"code": "NOT_CANCELABLE_PAYMENT", "message": "취소 불가"})
            if p["status"] == "CANCELED":
                return httpx.Response(400, json={"code": "ALREADY_CANCELED_PAYMENT", "message": "이미 취소됨"})
            p["status"] = "CANCELED"
            if self.cancel_mode == "timeout":
                raise httpx.ReadTimeout("응답 유실")
            return httpx.Response(200, json=p)
        if path.startswith("/v1/payments/"):
            p = self.payments.get(path.split("/")[3])
            return httpx.Response(200, json=p) if p else httpx.Response(404, json={"code": "NOT_FOUND_PAYMENT", "message": "없음"})
        return httpx.Response(404, json={})


@pytest.fixture()
def toss(monkeypatch):
    fake = FakeToss()
    monkeypatch.setattr(pg, "get_client", lambda: pg.TossClient("test_sk_x", "https://api.test", 5,
                                                                  transport=httpx.MockTransport(fake.handler)))
    return fake


def order(client, m, amount=10000):
    r = client.post("/v1/me/charges", headers=m["h"], json={"amount": amount})
    assert r.status_code == 201, r.text
    return r.json()


def pay_and_confirm(client, toss, m, amount=10000, key=None):
    o = order(client, m, amount)
    key = key or f"pk_{o['order_id']}"
    toss.authenticate(key, o["order_id"], amount)
    r = client.post("/v1/me/charges/confirm", headers=m["h"],
                    json={"payment_key": key, "order_id": o["order_id"], "amount": amount})
    return o, key, r


def balance(client, m):
    return client.get("/v1/me/wallet", headers=m["h"]).json()["balance"]


def webhook(client, key):
    return client.post("/v1/webhooks/toss", json={"eventType": "PAYMENT_STATUS_CHANGED", "data": {"paymentKey": key}})


def ledger_balanced():
    with SessionLocal() as db:
        d, c = db.execute(select(func.sum(LedgerEntry.debit), func.sum(LedgerEntry.credit))).one()
        assert (d or 0) == (c or 0)
        wallets = db.scalar(select(func.coalesce(func.sum(Wallet.balance), 0)))
        wd, wc = db.execute(select(func.coalesce(func.sum(LedgerEntry.debit), 0), func.coalesce(func.sum(LedgerEntry.credit), 0))
                            .where(LedgerEntry.account.like("WALLET:%"))).one()
        assert wallets == wc - wd  # 지갑 잔액 합 = 원장의 지갑 계정 합


def order_status(order_id):
    with SessionLocal() as db:
        return db.scalar(select(ChargeOrder.status).where(ChargeOrder.order_id == order_id))


# ---- 승인 ---------------------------------------------------------------------
def test_charge_happy_path_and_idempotent_confirm(client, toss):
    m = make_member(client, "pgc_happy")
    o, key, r = pay_and_confirm(client, toss, m, 30000)
    assert r.status_code == 200 and r.json()["status"] == "DONE" and r.json()["method"] == "카드"
    assert balance(client, m) == 30000
    # 앱이 같은 승인 요청을 다시 보내도 한 번만 충전되고 PG 도 다시 부르지 않는다
    n = len(toss.calls)
    r2 = client.post("/v1/me/charges/confirm", headers=m["h"], json={"payment_key": key, "order_id": o["order_id"], "amount": 30000})
    assert r2.status_code == 200 and balance(client, m) == 30000 and len(toss.calls) == n
    hist = client.get("/v1/me/charges", headers=m["h"]).json()
    assert hist[0]["status"] == "DONE" and hist[0]["receipt_url"].startswith("https://receipt.test/")
    tx = client.get("/v1/me/transactions", headers=m["h"]).json()
    assert tx[0]["type"] == "CHARGE" and tx[0]["ref_no"] == o["order_id"]
    ledger_balanced()


def test_order_response_has_sdk_params_and_validation(client, toss):
    m = make_member(client, "pgc_params")
    o = order(client, m, 5000)
    assert o["order_id"].startswith("C") and o["customer_key"].startswith("mp_") and o["client_key"] == config.TOSS_CLIENT_KEY
    assert client.post("/v1/me/charges", headers=m["h"], json={"amount": 999}).status_code == 422
    assert client.post("/v1/me/charges", headers=m["h"], json={"amount": config.CHARGE_MAX + 1}).status_code == 422


def test_amount_tampering_is_rejected_before_pg(client, toss):
    m = make_member(client, "pgc_tamper")
    o = order(client, m, 50000)
    toss.authenticate("pk_t", o["order_id"], 50000)
    r = client.post("/v1/me/charges/confirm", headers=m["h"], json={"payment_key": "pk_t", "order_id": o["order_id"], "amount": 100})
    assert r.status_code == 422 and r.json()["error"]["code"] == "AMOUNT_MISMATCH"
    assert toss.calls == [] and balance(client, m) == 0 and order_status(o["order_id"]) == "READY"


def test_cannot_confirm_someone_elses_order(client, toss):
    a, b = make_member(client, "pgc_owner"), make_member(client, "pgc_thief")
    o = order(client, a, 10000)
    toss.authenticate("pk_o", o["order_id"], 10000)
    r = client.post("/v1/me/charges/confirm", headers=b["h"], json={"payment_key": "pk_o", "order_id": o["order_id"], "amount": 10000})
    assert r.status_code == 404 and toss.calls == []


def test_pg_decline_marks_failed_without_credit(client, toss):
    m = make_member(client, "pgc_decline")
    toss.confirm_mode = "decline"
    o, _, r = pay_and_confirm(client, toss, m)
    assert r.status_code == 402 and r.json()["error"]["code"] == "PAYMENT_DECLINED"
    assert balance(client, m) == 0 and order_status(o["order_id"]) == "FAILED"


def test_requires_login_and_pg_disabled(client, monkeypatch):
    assert client.post("/v1/me/charges", json={"amount": 10000}).status_code == 401
    m = make_member(client, "pgc_disabled")
    monkeypatch.setattr(config, "PG_PROVIDER", "none")
    r = client.post("/v1/me/charges", headers=m["h"], json={"amount": 10000})
    assert r.status_code == 503 and r.json()["error"]["code"] == "PG_DISABLED"


# ---- 결과 불확실(시간 초과) → 웹훅/정리 작업으로 확정 ------------------------------
def test_timeout_keeps_pending_then_webhook_credits_exactly_once(client, toss):
    m = make_member(client, "pgc_timeout")
    toss.confirm_mode = "timeout"
    o, key, r = pay_and_confirm(client, toss, m, 20000)
    assert r.status_code == 502 and r.json()["error"]["code"] == "PG_UNCERTAIN"
    assert order_status(o["order_id"]) == "READY" and balance(client, m) == 0  # 실패로 확정하지 않았다

    assert webhook(client, key).json()["result"] == "DONE"
    assert balance(client, m) == 20000
    assert webhook(client, key).json()["result"] == "DONE"  # 웹훅 재전송
    assert balance(client, m) == 20000
    # 앱이 뒤늦게 다시 승인 요청해도 이중 충전 없음
    r2 = client.post("/v1/me/charges/confirm", headers=m["h"], json={"payment_key": key, "order_id": o["order_id"], "amount": 20000})
    assert r2.status_code == 200 and balance(client, m) == 20000
    ledger_balanced()


def test_reconcile_job_confirms_stale_uncertain_order(client, toss):
    m = make_member(client, "pgc_reconcile")
    toss.confirm_mode = "timeout"
    o, _, _ = pay_and_confirm(client, toss, m, 12000)
    with SessionLocal() as db:  # 5분 지난 주문으로 만든다
        row = db.scalar(select(ChargeOrder).where(ChargeOrder.order_id == o["order_id"]))
        row.created_at = utcnow() - timedelta(minutes=5)
        db.commit()
    out = maintenance.run_once()
    assert out["charges"]["confirmed"] >= 1
    assert balance(client, m) == 12000 and order_status(o["order_id"]) == "DONE"


def test_webhook_ignores_unknown_and_forged_payloads(client, toss, monkeypatch):
    assert webhook(client, "no_such_key").json()["result"] == "unknown_payment"
    assert client.post("/v1/webhooks/toss", json={"eventType": "X", "data": {}}).json()["result"] == "ignored"
    assert client.post("/v1/webhooks/toss", content=b"not json").status_code == 400
    # 토큰을 설정하면 토큰 없는 호출은 거부
    monkeypatch.setattr(config, "TOSS_WEBHOOK_TOKEN", "s3cret")
    assert webhook(client, "k").status_code == 403
    assert client.post("/v1/webhooks/toss?token=s3cret", json={"data": {}}).status_code == 200


def test_webhook_marks_abandoned_payment_failed(client, toss):
    m = make_member(client, "pgc_abort")
    o = order(client, m, 10000)
    toss.authenticate("pk_ab", o["order_id"], 10000)
    toss.payments["pk_ab"]["status"] = "EXPIRED"
    assert webhook(client, "pk_ab").json()["result"] == "FAILED"
    assert balance(client, m) == 0


# ---- 승인 후 충전 불가 → 자동 취소 ----------------------------------------------
def test_limit_exceeded_after_approval_is_auto_canceled(client, toss):
    m = make_member(client, "pgc_cap", kyc=False)           # 한도 50만원
    toss.confirm_mode = "timeout"
    o, key, _ = pay_and_confirm(client, toss, m, 400000)    # 승인됐지만 응답 유실
    assert client.post("/v1/admin/deposits", headers=ADMIN, json={"wallet_id": m["wallet"], "amount": 200000, "ref_no": "cap-1"}).status_code == 201
    assert webhook(client, key).status_code == 200          # 이제 40만원을 넣으면 한도 초과
    assert toss.payments[key]["status"] == "CANCELED"       # PG 결제를 즉시 취소했다
    assert order_status(o["order_id"]) == "FAILED" and balance(client, m) == 200000
    ledger_balanced()


def test_auto_cancel_failure_flags_needs_refund_then_operator_refunds(client, toss):
    m = make_member(client, "pgc_needref", kyc=False)
    toss.confirm_mode = "timeout"
    o, key, _ = pay_and_confirm(client, toss, m, 400000)
    client.post("/v1/admin/deposits", headers=ADMIN, json={"wallet_id": m["wallet"], "amount": 200000, "ref_no": "cap-2"})
    toss.cancel_mode = "reject"
    webhook(client, key)
    assert order_status(o["order_id"]) == "NEEDS_REFUND"
    assert any(c["order_id"] == o["order_id"] for c in client.get("/v1/admin/charges?status=NEEDS_REFUND", headers=ADMIN).json())
    toss.cancel_mode = "ok"
    r = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={"reason": "한도 초과 환불"})
    assert r.status_code == 200 and r.json()["status"] == "CANCELED"
    assert balance(client, m) == 200000  # 지갑은 처음부터 건드리지 않았다
    ledger_balanced()


# ---- 환불 ---------------------------------------------------------------------
def test_admin_refund_debits_wallet_and_cancels_at_pg(client, toss):
    m = make_member(client, "pgc_refund")
    o, key, _ = pay_and_confirm(client, toss, m, 40000)
    r = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={"reason": "고객 요청"})
    assert r.status_code == 200 and r.json()["status"] == "CANCELED"
    assert balance(client, m) == 0 and toss.payments[key]["status"] == "CANCELED"
    again = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={})
    assert again.status_code == 200 and balance(client, m) == 0  # 멱등
    assert client.get("/v1/me/transactions", headers=m["h"]).json()[0]["type"] == "CHG_REFUND"
    ledger_balanced()


def test_refund_blocked_when_funds_already_spent(client, toss):
    m = make_member(client, "pgc_spent")
    o, key, _ = pay_and_confirm(client, toss, m, 40000)
    client.post("/v1/me/withdrawals", headers=m["h"], json={"amount": 30000, "bank_code": "088", "account_no": "110123456789",
                                                           "pin": m["pin"], "client_request_id": "pgc-spent-0001"})
    r = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert toss.payments[key]["status"] == "DONE" and order_status(o["order_id"]) == "DONE"


def test_refund_rejected_by_pg_restores_wallet_and_can_retry(client, toss):
    m = make_member(client, "pgc_rejref")
    o, key, _ = pay_and_confirm(client, toss, m, 25000)
    toss.cancel_mode = "reject"
    r = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "REFUND_FAILED"
    assert balance(client, m) == 25000 and order_status(o["order_id"]) == "DONE"  # 미리 뺀 잔액이 복원됨
    toss.cancel_mode = "ok"
    assert client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={}).json()["status"] == "CANCELED"
    assert balance(client, m) == 0
    ledger_balanced()


def test_refund_timeout_then_retry_completes_without_double_debit(client, toss):
    m = make_member(client, "pgc_cancel_to")
    o, key, _ = pay_and_confirm(client, toss, m, 25000)
    client.post("/v1/me/charges", headers=m["h"], json={"amount": 5000})  # 다른 주문이 있어도 무관
    toss.cancel_mode = "timeout"
    r = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={})
    assert r.status_code == 502 and order_status(o["order_id"]) == "CANCELING" and balance(client, m) == 0
    toss.cancel_mode = "ok"  # PG 는 이미 취소했으므로 ALREADY_CANCELED_PAYMENT 를 돌려준다 → 성공으로 취급
    r2 = client.post(f"/v1/admin/charges/{o['order_id']}/cancel", headers=ADMIN, json={})
    assert r2.status_code == 200 and r2.json()["status"] == "CANCELED" and balance(client, m) == 0
    ledger_balanced()


def test_external_cancel_via_webhook_claws_back_wallet(client, toss):
    m = make_member(client, "pgc_ext")
    o, key, _ = pay_and_confirm(client, toss, m, 18000)
    toss.payments[key]["status"] = "CANCELED"   # PG 관리자 화면에서 취소됨
    assert webhook(client, key).json()["result"] == "CANCELED"
    assert balance(client, m) == 0
    ledger_balanced()


def test_external_cancel_after_spending_goes_to_review(client, toss):
    m = make_member(client, "pgc_ext_spent")
    o, key, _ = pay_and_confirm(client, toss, m, 18000)
    client.post("/v1/me/withdrawals", headers=m["h"], json={"amount": 15000, "bank_code": "088", "account_no": "110123456789",
                                                           "pin": m["pin"], "client_request_id": "pgc-ext-sp-001"})
    toss.payments[key]["status"] = "CANCELED"
    assert webhook(client, key).json()["result"] == "REVIEW"   # 회수 불가 → 사람이 처리
    assert balance(client, m) == 3000


# ---- 운영 안전장치 ---------------------------------------------------------------
def test_manual_deposit_can_be_disabled(client, monkeypatch):
    m = make_member(client, "pgc_manual")
    monkeypatch.setattr(config, "ALLOW_MANUAL_DEPOSIT", False)
    r = client.post("/v1/admin/deposits", headers=ADMIN, json={"wallet_id": m["wallet"], "amount": 1000, "ref_no": "man-1"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "MANUAL_DEPOSIT_DISABLED"


def test_checkout_page_served_with_csp(client):
    r = client.get("/checkout")
    assert r.status_code == 200 and "js.tosspayments.com" in r.headers["content-security-policy"]


def test_withdrawal_account_is_encrypted_and_wiped_after_processing(client, toss):
    m = make_member(client, "pgc_acct")
    pay_and_confirm(client, toss, m, 50000)
    r = client.post("/v1/me/withdrawals", headers=m["h"], json={"amount": 20000, "bank_code": "088", "account_no": "110123456789",
                                                               "pin": m["pin"], "client_request_id": "pgc-acct-0001"})
    assert r.status_code == 201
    wid = client.get("/v1/admin/withdrawals?status=REQUESTED", headers=ADMIN).json()[0]["id"]
    with SessionLocal() as db:
        enc = db.scalar(select(Withdrawal.account_enc).where(Withdrawal.id == wid))
    assert enc and "110123456789" not in enc  # DB 에는 암호문만
    info = client.get(f"/v1/admin/withdrawals/{wid}/account", headers=ADMIN).json()
    assert info["account_no"] == "110123456789" and info["bank_code"] == "088" and info["holder_name_hint"] == "홍길동"
    assert any(a["action"] == "WITHDRAW_ACCOUNT_VIEW" for a in client.get("/v1/admin/audit-logs", headers=ADMIN).json())
    assert client.post(f"/v1/admin/withdrawals/{wid}/complete", headers=ADMIN).status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(Withdrawal.account_enc).where(Withdrawal.id == wid)) == ""  # 처리 후 삭제
    assert client.get(f"/v1/admin/withdrawals/{wid}/account", headers=ADMIN).status_code == 409
