"""
[tests/test_coverage_gaps.py] 요구사항 추적표(RTM)에서 '미자동화'였던 항목 보강
=========================================================
 1) test_login_success_and_lock            FR-MBR-02  로그인 / 오류 통일 메시지 / 5회 실패 30분 잠금
 2) test_settlement_list_and_mark_paid     FR-STL-05  정산 조회 / 지급완료(멱등) / 없는 정산 404
 3) test_merchant_suspend_blocks_payment   FR-MCH-04  가맹점 중지 시 승인 차단, 재활성화, 잘못된 상태값
 4) test_terminal_key_rotation             FR-MCH-03  키 교체 후 옛 키 서명 무효
 5) test_inactive_member_or_wallet         회원/지갑 정지 시 결제 거부 + 바코드 보존(롤백)
 6) test_concurrent_cancel_cannot_exceed   동시 취소여도 누적 취소액 ≤ 승인액
"""
import threading
from datetime import timedelta

from sqlalchemy import func, select, update

from app.db import SessionLocal, utcnow
from app.models import Member, Merchant, Payment, PaymentCancel, Wallet
from app.services import payments
from conftest import ADMIN, deposit, make_member, make_pos, new_barcode


def _pay(pos, client, m, order_no, amount):
    bar = new_barcode(client, m)
    return bar, pos.call("POST", "/v1/pos/payments",
                         {"merchant_order_no": order_no, "barcode": bar["barcode"], "amount": amount})


def test_login_success_and_lock(client):
    make_member(client, "user_login")  # 가입 + 로그인 성공 포함
    ok = client.post("/v1/auth/login", json={"login_id": "user_login", "password": "Passw0rd!Long"})
    assert ok.status_code == 200 and ok.json()["access_token"]

    # 없는 아이디와 틀린 비밀번호는 같은 응답(아이디 존재 여부 노출 금지)
    nouser = client.post("/v1/auth/login", json={"login_id": "no_such_user", "password": "x" * 12})
    bad = client.post("/v1/auth/login", json={"login_id": "user_login", "password": "WrongPassw0rd"})
    assert nouser.status_code == bad.status_code == 401
    assert nouser.json() == bad.json()

    # 이미 1회 실패. 4회 더 실패하면 5회째에 잠금 → 올바른 비밀번호도 423
    for _ in range(4):
        assert client.post("/v1/auth/login", json={"login_id": "user_login", "password": "WrongPassw0rd"}).status_code == 401
    r = client.post("/v1/auth/login", json={"login_id": "user_login", "password": "Passw0rd!Long"})
    assert r.status_code == 423 and r.json()["error"]["code"] == "MEMBER_LOCKED"

    # 잠금 시각이 지나면 다시 로그인 가능
    with SessionLocal() as db:
        db.execute(update(Member).where(Member.login_id == "user_login").values(locked_until=utcnow() - timedelta(seconds=1)))
        db.commit()
    assert client.post("/v1/auth/login", json={"login_id": "user_login", "password": "Passw0rd!Long"}).status_code == 200


def test_settlement_list_and_mark_paid(client):
    m = make_member(client, "user_stl")
    mid, pos = make_pos(client, "SEVEN_STL", biz="666-77-88888", fee_bps=200)
    deposit(client, m["wallet"], 20_000, "BANK-STL-1")
    _, r = _pay(pos, client, m, "STL-1", 10_000)
    assert r.status_code == 201

    # 거래를 2일 전으로 이동 후 그 날짜 정산 (다른 테스트의 '어제' 정산과 겹치지 않게)
    d2 = utcnow() - timedelta(days=2)
    with SessionLocal() as db:
        db.execute(update(Payment).where(Payment.merchant_id == mid).values(approved_at=d2))
        db.commit()
    day = (utcnow() + timedelta(hours=9) - timedelta(days=2)).date().isoformat()
    run = client.post("/v1/admin/settlements/run", headers=ADMIN, params={"settle_date": day}).json()
    sid = [x for x in run if x["merchant_id"] == mid][0]["id"]

    rows = client.get("/v1/admin/settlements", headers=ADMIN, params={"merchant_id": mid}).json()
    assert len(rows) == 1 and rows[0]["id"] == sid and rows[0]["status"] == "CREATED"
    assert (rows[0]["sales"], rows[0]["fee"], rows[0]["payout"]) == (10_000, 200, 9_800)

    paid = client.post(f"/v1/admin/settlements/{sid}/paid", headers=ADMIN)
    assert paid.status_code == 200 and paid.json()["status"] == "PAID"
    assert client.post(f"/v1/admin/settlements/{sid}/paid", headers=ADMIN).json()["status"] == "PAID"  # 멱등
    assert client.get("/v1/admin/settlements", headers=ADMIN, params={"merchant_id": mid}).json()[0]["status"] == "PAID"
    assert client.post("/v1/admin/settlements/999999/paid", headers=ADMIN).status_code == 404
    # 관리자 키 없으면 거부
    assert client.get("/v1/admin/settlements").status_code == 403


def test_merchant_suspend_blocks_payment(client):
    m = make_member(client, "user_susp")
    mid, pos = make_pos(client, "GS_SUSP", biz="777-88-99999")
    deposit(client, m["wallet"], 20_000, "BANK-SUSP-1")

    assert client.post(f"/v1/admin/merchants/{mid}/status", headers=ADMIN, params={"status": "BROKEN"}).status_code == 422
    assert client.post(f"/v1/admin/merchants/{mid}/status", headers=ADMIN, params={"status": "SUSPENDED"}).status_code == 200
    bar, r = _pay(pos, client, m, "SUSP-1", 1_000)
    assert r.status_code == 403 and r.json()["error"]["code"] == "TERMINAL_INACTIVE"
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 20_000
    assert client.get(f"/v1/me/barcodes/{bar['barcode_id']}", headers=m["h"]).json()["status"] == "ISSUED"

    # 재활성화하면 같은 바코드로 결제 가능
    assert client.post(f"/v1/admin/merchants/{mid}/status", headers=ADMIN, params={"status": "ACTIVE"}).status_code == 200
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "SUSP-2", "barcode": bar["barcode"], "amount": 1_000})
    assert r.status_code == 201

    # 해지(CLOSED)도 차단
    client.post(f"/v1/admin/merchants/{mid}/status", headers=ADMIN, params={"status": "CLOSED"})
    _, r = _pay(pos, client, m, "SUSP-3", 1_000)
    assert r.status_code == 403


def test_terminal_key_rotation(client):
    m = make_member(client, "user_rot")
    _, pos = make_pos(client, "CU_ROT", biz="888-99-11111")
    deposit(client, m["wallet"], 10_000, "BANK-ROT-1")
    old = pos.secret

    r = client.post(f"/v1/admin/terminals/{pos.tid}/rotate-key", headers=ADMIN)
    assert r.status_code == 200
    new = r.json()["secret"]
    assert new != old

    _, r = _pay(pos, client, m, "ROT-1", 1_000)  # 옛 키로 서명 → 거부
    assert r.status_code == 401 and r.json()["error"]["code"] == "POS_AUTH_FAILED"
    pos.secret = new
    _, r = _pay(pos, client, m, "ROT-2", 1_000)
    assert r.status_code == 201
    assert client.post("/v1/admin/terminals/999999/rotate-key", headers=ADMIN).status_code == 404


def test_inactive_member_or_wallet(client):
    m = make_member(client, "user_inact")
    mid, pos = make_pos(client, "EM_INACT", biz="999-11-22222")
    deposit(client, m["wallet"], 10_000, "BANK-INACT-1")

    # 지갑 정지: 바코드는 발급돼 있으나 결제는 거부, 바코드·잔액은 보존
    bar = new_barcode(client, m)
    with SessionLocal() as db:
        db.execute(update(Wallet).where(Wallet.id == m["wallet"]).values(status="SUSPENDED"))
        db.commit()
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "IN-1", "barcode": bar["barcode"], "amount": 1_000})
    assert r.status_code == 403 and r.json()["error"]["code"] == "WALLET_SUSPENDED"
    assert client.get(f"/v1/me/barcodes/{bar['barcode_id']}", headers=m["h"]).json()["status"] == "ISSUED"
    with SessionLocal() as db:
        db.execute(update(Wallet).where(Wallet.id == m["wallet"]).values(status="ACTIVE"))
        db.commit()

    # 회원 정지: 결제 거부 + 바코드 신규 발급도 거부
    with SessionLocal() as db:
        db.execute(update(Member).where(Member.id == m["id"]).values(status="LOCKED"))
        db.commit()
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "IN-2", "barcode": bar["barcode"], "amount": 1_000})
    assert r.status_code == 403 and r.json()["error"]["code"] == "MEMBER_INACTIVE"
    r = client.post("/v1/me/barcodes", headers=m["h"], json={"pin": m["pin"]})
    assert r.status_code == 403 and r.json()["error"]["code"] == "MEMBER_INACTIVE"
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 10_000


def test_concurrent_cancel_cannot_exceed(client):
    """승인 10,000원에 3,000원 취소 5건을 동시에 → 정확히 3건만 성공, 누적 취소 9,000원."""
    m = make_member(client, "user_ccancel")
    mid, pos = make_pos(client, "SEVEN_CC", biz="121-21-21212")
    deposit(client, m["wallet"], 10_000, "BANK-CC-1")
    _, r = _pay(pos, client, m, "CC-1", 10_000)
    assert r.status_code == 201
    pno = r.json()["payment_no"]

    results = []

    def worker(i):
        with SessionLocal() as db:
            merchant = db.get(Merchant, mid)
            try:
                payments.cancel(db, merchant, pno, f"CC-C{i}", 3_000, "race")
                results.append("ok")
            except Exception as e:  # noqa: BLE001
                results.append(getattr(e, "code", repr(e)))

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    [t.start() for t in ths]
    [t.join() for t in ths]

    assert results.count("ok") == 3, results
    with SessionLocal() as db:
        p = db.scalar(select(Payment).where(Payment.payment_no == pno))
        assert p.canceled_amount == 9_000 and p.status == "PARTIAL_CANCELED"
        n = db.scalar(select(func.count()).where(PaymentCancel.payment_id == p.id))
        assert n == 3
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 9_000


# ---------------------------------------------------------------------------
# 정산 후 취소: 승인일과 취소일이 다른 정산에 잡히는지, 음수 정산의 분개가 맞는지
# ---------------------------------------------------------------------------
def _kst_day(n_days_ago):
    return (utcnow() + timedelta(hours=9) - timedelta(days=n_days_ago)).date().isoformat()


def _settle(client, n_days_ago, mid):
    r = client.post("/v1/admin/settlements/run", headers=ADMIN, params={"settle_date": _kst_day(n_days_ago)})
    assert r.status_code == 200, r.text
    return [x for x in r.json() if x["merchant_id"] == mid][0]


def _merchant_balance(mid):
    """MERCHANT:{id} 미지급금 잔액(대변-차변). 승인·취소·정산이 모두 반영되면 0이 되어야 한다."""
    from app.models import LedgerEntry
    with SessionLocal() as db:
        return db.scalar(select(func.coalesce(func.sum(LedgerEntry.credit - LedgerEntry.debit), 0))
                         .where(LedgerEntry.account == f"MERCHANT:{mid}"))


def _ledger_balanced():
    from app.models import LedgerEntry
    with SessionLocal() as db:
        d, c = db.execute(select(func.sum(LedgerEntry.debit), func.sum(LedgerEntry.credit))).one()
        return d == c


def test_cancel_after_settlement_creates_negative_settlement(client):
    m = make_member(client, "user_negstl")
    mid, pos = make_pos(client, "SEVEN_NEG", biz="131-31-31313", fee_bps=150)
    deposit(client, m["wallet"], 20_000, "BANK-NEG-1")
    _, r = _pay(pos, client, m, "NEG-1", 10_000)
    pno = r.json()["payment_no"]

    # 승인을 6일 전으로 → 그날 정산(지급 9,850 확정)
    with SessionLocal() as db:
        db.execute(update(Payment).where(Payment.merchant_id == mid).values(approved_at=utcnow() - timedelta(days=6)))
        db.commit()
    s1 = _settle(client, 6, mid)
    assert (s1["net"], s1["fee"], s1["payout"]) == (10_000, 150, 9_850)
    assert _merchant_balance(mid) == 0

    # 정산 '후'에 전액 취소 → 취소일을 5일 전으로 → 그날 정산은 음수(환수)
    assert pos.call("POST", f"/v1/pos/payments/{pno}/cancel", {"merchant_cancel_no": "NEG-C1"}).status_code == 201
    assert _merchant_balance(mid) == -10_000          # 이미 지급한 돈을 가맹점에게서 돌려받을 상태
    with SessionLocal() as db:
        db.execute(update(PaymentCancel).where(PaymentCancel.merchant_cancel_no == "NEG-C1")
                   .values(canceled_at=utcnow() - timedelta(days=5)))
        db.commit()
    s2 = _settle(client, 5, mid)
    assert (s2["net"], s2["fee"], s2["payout"]) == (-10_000, -150, -9_850)

    # 두 정산을 합치면 0, 미지급금도 0, 장부 차대 일치, 회원 잔액 환원
    assert s1["net"] + s2["net"] == 0 and s1["fee"] + s2["fee"] == 0 and s1["payout"] + s2["payout"] == 0
    assert _merchant_balance(mid) == 0
    assert _ledger_balanced()
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 20_000
    # 이전 정산 행은 그대로(소급 수정 없음)
    rows = {x["settle_date"]: x for x in client.get("/v1/admin/settlements", headers=ADMIN, params={"merchant_id": mid}).json()}
    assert rows[_kst_day(6)]["net"] == 10_000 and rows[_kst_day(5)]["net"] == -10_000


def test_partial_cancel_fee_rounding_drift(client):
    """1,001원 결제를 두 번에 나눠(500 + 501) 다른 날 취소하면, 절사 때문에 수수료가 정확히 0으로 돌아오는가?"""
    m = make_member(client, "user_round")
    mid, pos = make_pos(client, "SEVEN_RND", biz="141-41-41414", fee_bps=150)
    deposit(client, m["wallet"], 20_000, "BANK-RND-1")
    _, r = _pay(pos, client, m, "RND-1", 1_001)
    pno = r.json()["payment_no"]
    with SessionLocal() as db:
        db.execute(update(Payment).where(Payment.merchant_id == mid).values(approved_at=utcnow() - timedelta(days=9)))
        db.commit()
    s1 = _settle(client, 9, mid)

    fees, nets = [s1["fee"]], [s1["net"]]
    for i, (amt, day) in enumerate([(500, 8), (501, 7)]):
        assert pos.call("POST", f"/v1/pos/payments/{pno}/cancel",
                        {"merchant_cancel_no": f"RND-C{i}", "amount": amt}).status_code == 201
        with SessionLocal() as db:
            db.execute(update(PaymentCancel).where(PaymentCancel.merchant_cancel_no == f"RND-C{i}")
                       .values(canceled_at=utcnow() - timedelta(days=day)))
            db.commit()
        s = _settle(client, day, mid)
        fees.append(s["fee"]); nets.append(s["net"])

    assert sum(nets) == 0                  # 순매출은 정확히 0
    assert _merchant_balance(mid) == 0     # 가맹점 미지급금도 0
    assert _ledger_balanced()              # 어떤 경우에도 장부는 맞아야 한다
    print("fees per settlement:", fees, "total:", sum(fees))
    assert sum(fees) == 0, f"전액 취소됐는데 수수료 {sum(fees)}원이 남음: {fees}"


def test_database_backend_matches_url():
    """DATABASE_URL 이 PostgreSQL 이면 실제로 PostgreSQL 위에서 돌고 있는지 확인(CI 에서 SQLite 로 조용히 대체되는 사고 방지)."""
    import os
    from app.db import engine
    url = os.environ["DATABASE_URL"]
    expected = "postgresql" if url.startswith("postgres") else "sqlite"
    assert engine.dialect.name == expected
