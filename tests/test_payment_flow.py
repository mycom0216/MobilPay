"""
[tests/test_payment_flow.py] 결제 시스템 통합 테스트 7종
=========================================================
 1) test_code128_patterns_are_valid        바코드 패턴표 무결성(폭 합 11) 검증
 2) test_end_to_end_pay_cancel_settle      충전→결제→재전송(멱등)→재사용 거부→부분취소→정산 전체 흐름
 3) test_pos_security                      서명 불일치 / 시간 초과 / Nonce 재사용 / 타 가맹점 접근 차단
 4) test_barcode_rules                     재발급 시 폐기, 만료, 없는 바코드, PIN 5회 오류 잠금
 5) test_limits_and_balance                보유한도, 잔액부족 시 롤백(바코드 유지), 1회 한도
 6) test_concurrent_double_spend_...       동시에 5건 결제 → 잔액 한도 내 3건만 성공(경합 방지)
 7) test_ledger_is_balanced                장부 차대 일치 + 지갑 잔액 합 = 장부 합(회계 불변식)
실행: python -m pytest -q
"""
import threading
from datetime import timedelta

from sqlalchemy import func, select, update

from app import barcode as bc
from app.db import SessionLocal, utcnow
from app.models import Barcode, LedgerEntry, Wallet
from app.services import payments
from conftest import ADMIN, deposit, make_member, make_pos, new_barcode


def test_code128_patterns_are_valid():
    for i, p in enumerate(bc._PATTERNS):
        assert sum(map(int, p)) == (13 if i == 106 else 11), i
    assert len(bc._PATTERNS) == 107
    syms = bc.encode_symbols("8812345678901234567890"[:20])
    assert syms[0] == 105 and syms[-1] == 106 and len(syms) == 13
    assert "<svg" in bc.render_svg("88" + "0" * 18)


def test_end_to_end_pay_cancel_settle(client):
    m = make_member(client, "user_e2e")
    mid, pos = make_pos(client, "SEVEN_E2E")
    assert deposit(client, m["wallet"], 50_000, "BANK-E2E-1").status_code == 201
    # 동일 입금통지 재수신 → 멱등(잔액 중복 증가 없음)
    r = deposit(client, m["wallet"], 50_000, "BANK-E2E-1")
    assert r.status_code == 200 and r.json()["balance_after"] == 50_000

    bar = new_barcode(client, m)
    assert len(bar["barcode"]) == 20 and "<svg" in bar["svg"]
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "ORD-1", "barcode": bar["barcode"], "amount": 12_000})
    assert r.status_code == 201, r.text
    pno = r.json()["payment_no"]
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 38_000
    assert client.get(f"/v1/me/barcodes/{bar['barcode_id']}", headers=m["h"]).json()["status"] == "USED"

    # 같은 요청 재전송(네트워크 타임아웃 재시도) → 같은 결제 반환, 이중 차감 없음
    r2 = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "ORD-1", "barcode": bar["barcode"], "amount": 12_000})
    assert r2.status_code == 200 and r2.json()["payment_no"] == pno
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 38_000
    # 같은 주문번호, 다른 금액 → 거부
    r3 = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "ORD-1", "barcode": bar["barcode"], "amount": 1_000})
    assert r3.status_code == 409

    # 사용된 바코드 재사용 불가
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "ORD-2", "barcode": bar["barcode"], "amount": 1_000})
    assert r.status_code == 422 and r.json()["error"]["code"] == "BARCODE_EXPIRED_OR_USED"

    # 부분취소 → 잔여 초과 취소 거부 → 나머지 전체취소
    r = pos.call("POST", f"/v1/pos/payments/{pno}/cancel", {"merchant_cancel_no": "C1", "amount": 5_000})
    assert r.status_code == 201 and r.json()["payment"]["status"] == "PARTIAL_CANCELED"
    assert pos.call("POST", f"/v1/pos/payments/{pno}/cancel", {"merchant_cancel_no": "C1", "amount": 5_000}).status_code == 200
    r = pos.call("POST", f"/v1/pos/payments/{pno}/cancel", {"merchant_cancel_no": "C2", "amount": 8_000})
    assert r.status_code == 422 and r.json()["error"]["code"] == "CANCEL_AMOUNT_EXCEEDED"
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 43_000
    # 조회
    assert pos.call("GET", f"/v1/pos/payments/{pno}").json()["canceled_amount"] == 5_000

    # 정산 대상 거래를 '어제'로 이동시킨 뒤 정산 실행: 순매출 7,000 × 1.5% = 105 (절사)
    with SessionLocal() as db:
        from app.models import Payment, PaymentCancel
        y = utcnow() - timedelta(days=1)
        db.execute(update(Payment).where(Payment.merchant_id == mid).values(approved_at=y))
        db.execute(update(PaymentCancel).values(canceled_at=y))
        db.commit()
    y_kst = (utcnow() + timedelta(hours=9) - timedelta(days=1)).date().isoformat()
    r = client.post("/v1/admin/settlements/run", headers=ADMIN, params={"settle_date": y_kst})
    row = [x for x in r.json() if x["merchant_id"] == mid][0]
    assert (row["net"], row["fee"], row["payout"]) == (7_000, 105, 6_895)
    # 재실행 멱등
    assert client.post("/v1/admin/settlements/run", headers=ADMIN, params={"settle_date": y_kst}).json() == []
    # 오늘 정산 거부
    today = (utcnow() + timedelta(hours=9)).date().isoformat()
    assert client.post("/v1/admin/settlements/run", headers=ADMIN, params={"settle_date": today}).status_code == 422


def test_pos_security(client):
    m = make_member(client, "user_sec")
    _, pos = make_pos(client, "GS_SEC", biz="111-22-33333")
    deposit(client, m["wallet"], 10_000, "BANK-SEC-1")
    bar = new_barcode(client, m)
    body = {"merchant_order_no": "S-1", "barcode": bar["barcode"], "amount": 1_000}
    assert pos.call("POST", "/v1/pos/payments", body, secret="x" * 64).status_code == 401      # 서명 불일치
    import time
    assert pos.call("POST", "/v1/pos/payments", body, ts=int(time.time()) - 3600).status_code == 401  # 시간창 초과
    assert pos.call("POST", "/v1/pos/payments", body, nonce="fixednonce01").status_code == 201
    r = pos.call("POST", "/v1/pos/payments", body, nonce="fixednonce01")                          # Nonce 재사용
    assert r.status_code == 401 and r.json()["error"]["code"] == "POS_REPLAY"
    assert client.post("/v1/pos/payments", json=body).status_code == 401                         # 헤더 없음
    # 타 가맹점 단말은 남의 결제를 취소/조회할 수 없다
    _, other = make_pos(client, "CU_SEC", biz="222-33-44444")
    pno = pos.call("GET", "/v1/pos/payments/none").status_code
    assert pno == 404
    p = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "S-2", "barcode": new_barcode(client, m)["barcode"], "amount": 500})
    assert other.call("POST", f"/v1/pos/payments/{p.json()['payment_no']}/cancel", {"merchant_cancel_no": "X"}).status_code == 404


def test_barcode_rules(client):
    m = make_member(client, "user_bar")
    _, pos = make_pos(client, "CU_BAR", biz="333-44-55555")
    deposit(client, m["wallet"], 30_000, "BANK-BAR-1")
    a = new_barcode(client, m)
    b = new_barcode(client, m)  # 새 발급 시 이전 바코드 폐기
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "B-1", "barcode": a["barcode"], "amount": 1_000})
    assert r.status_code == 422
    # 만료
    with SessionLocal() as db:
        db.execute(update(Barcode).where(Barcode.id == b["barcode_id"]).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "B-2", "barcode": b["barcode"], "amount": 1_000})
    assert r.json()["error"]["code"] == "BARCODE_EXPIRED_OR_USED"
    # 존재하지 않는 바코드
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "B-3", "barcode": "88" + "1" * 18, "amount": 1_000})
    assert r.json()["error"]["code"] == "BARCODE_INVALID"
    # 잘못된 PIN 5회 → 잠금
    for _ in range(5):
        r = client.post("/v1/me/barcodes", headers=m["h"], json={"pin": "000111"})
    assert r.status_code == 401
    assert client.post("/v1/me/barcodes", headers=m["h"], json={"pin": m["pin"]}).status_code == 423


def test_limits_and_balance(client):
    m = make_member(client, "user_lim", kyc=False)
    _, pos = make_pos(client, "EM_LIM", biz="444-55-66666")
    assert deposit(client, m["wallet"], 500_001, "BANK-LIM-1").status_code == 422   # 미인증 한도 50만원
    assert deposit(client, m["wallet"], 3_000, "BANK-LIM-2").status_code == 201
    bar = new_barcode(client, m)
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "L-1", "barcode": bar["barcode"], "amount": 5_000})
    assert r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    # 잔액 부족 실패 시 바코드는 소비되지 않고(트랜잭션 롤백) 잔액도 그대로
    assert client.get(f"/v1/me/barcodes/{bar['barcode_id']}", headers=m["h"]).json()["status"] == "ISSUED"
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 3_000
    r = pos.call("POST", "/v1/pos/payments", {"merchant_order_no": "L-2", "barcode": bar["barcode"], "amount": 600_000})
    assert r.json()["error"]["code"] == "INVALID_AMOUNT"


def test_concurrent_double_spend_is_impossible(client):
    """잔액 10,000원 + 바코드 5개를 동시에 3,000원씩 결제 → 정확히 3건만 성공해야 한다."""
    m = make_member(client, "user_race")
    mid, pos = make_pos(client, "SEVEN_RACE", biz="555-66-77777")
    deposit(client, m["wallet"], 10_000, "BANK-RACE-1")
    # 바코드는 동시에 1개만 유효하므로 DB에 직접 5개 활성 바코드 생성
    from app.security import barcode_hash, new_barcode_value
    from app.models import Terminal, Store, Merchant
    values = []
    with SessionLocal() as db:
        for _ in range(5):
            v = new_barcode_value()
            db.add(Barcode(member_id=m["id"], token_hash=barcode_hash(v), expires_at=utcnow() + timedelta(minutes=3)))
            values.append(v)
        db.commit()
    results = []

    def worker(i):
        with SessionLocal() as db:
            t = db.get(Terminal, pos.tid)
            s = db.get(Store, t.store_id)
            mer = db.get(Merchant, s.merchant_id)
            try:
                payments.approve(db, t, s, mer, f"RACE-{i}", values[i], 3_000)
                results.append("ok")
            except Exception as e:  # noqa: BLE001
                results.append(getattr(e, "code", repr(e)))

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert results.count("ok") == 3, results
    assert client.get("/v1/me/wallet", headers=m["h"]).json()["balance"] == 1_000


def test_ledger_is_balanced():
    with SessionLocal() as db:
        d, c = db.execute(select(func.sum(LedgerEntry.debit), func.sum(LedgerEntry.credit))).one()
        assert d == c and d > 0
        # 회원 지갑 잔액 합계 == 원장상 WALLET:* 계정 대변-차변 합계
        bal = db.scalar(select(func.sum(Wallet.balance)))
        led = db.scalar(select(func.sum(LedgerEntry.credit - LedgerEntry.debit)).where(LedgerEntry.account.like("WALLET:%")))
        assert bal == led
