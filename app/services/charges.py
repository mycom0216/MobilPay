"""
[services/charges.py] PG 카드/간편결제 충전 (실결제)
=========================================================
회원이 카드 등으로 지갑을 충전하는 전체 흐름. 돈이 실제로 움직이므로 '금액은 서버가 정하고, PG 가 확인해준 것만 믿는다'.

  1) 주문 생성   서버가 orderId·금액을 정해 저장(READY). 앱은 이 값으로 PG 결제창을 연다.
  2) 결제창      고객이 PG 에서 인증(앱↔PG). 이 시점엔 아직 돈이 움직이지 않는다.
  3) 승인        앱이 paymentKey·orderId·amount 를 서버로 → 서버가 '주문 금액과 대조'한 뒤 PG 에 승인 요청.
                 → 승인 성공(DONE)이면 지갑 반영(차변 PG_RECEIVABLE / 대변 WALLET).
  4) 웹훅        앱이 중간에 꺼져도 PG 가 서버로 알려준다. 웹훅 본문은 믿지 않고 PG 조회 API 로 '진짜 상태'를 확인.
  5) 환불        운영자가 환불 → 잔액 먼저 차감(이미 쓴 돈은 환불 불가) → PG 취소 → 실패하면 잔액 복원.

돈이 틀어지는 지점별 방어
  - 금액 위변조         : 앱이 보낸 amount 가 주문 금액과 다르면 PG 를 호출하지 않고 거절, PG 응답 금액도 다시 대조.
  - 이중 승인/이중 충전 : PG Idempotency-Key + 주문 상태 조건부 UPDATE + 지갑 거래 유니크(CHARGE, orderId).
  - 승인 결과 불확실    : 시간 초과면 실패로 확정하지 않는다(READY 유지) → 웹훅/정리 작업이 PG 조회로 확정.
  - 승인 후 충전 불가   : 보유한도 초과 등으로 지갑에 못 넣으면 즉시 PG 자동 취소, 취소도 실패하면 NEEDS_REFUND 로 표시.
"""
import hmac
import secrets
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import config, pg
from ..db import utcnow
from ..errors import ApiError, err
from ..models import ChargeOrder, Member, Wallet, WalletTransaction
from ..observability import event
from . import ledger
from . import wallet as wallet_svc

PENDING_EXPIRE_HOURS = 24  # 결제창만 열고 끝낸 주문은 이 시간이 지나면 정리


def _new_order_id() -> str:
    """주문번호: C + 시각 + 무작위 12자리 16진수. 추측 불가(남의 주문 승인 시도 방어에도 도움)."""
    return f"C{utcnow():%y%m%d%H%M%S}{secrets.token_hex(6)}"


def customer_key(member_id: int) -> str:
    """PG 에 넘기는 고객 식별키. 회원 ID 를 그대로 쓰지 않고 마스터키로 파생(추측 불가)."""
    mac = hmac.new(config.MASTER_KEY.encode(), f"pg-customer:{member_id}".encode(), sha256).hexdigest()
    return "mp_" + mac[:32]


def _cap(member: Member) -> int:
    return config.MAX_BALANCE_VERIFIED if member.kyc_verified else config.MAX_BALANCE_UNVERIFIED


def _own(db: Session, member: Member, order_id: str) -> ChargeOrder:
    o = db.scalar(select(ChargeOrder).where(ChargeOrder.order_id == order_id))
    if not o or o.member_id != member.id:  # 남의 주문은 '없음'으로 응답
        raise err("ORDER_NOT_FOUND", "주문을 찾을 수 없습니다", 404)
    return o


def _set_status(db: Session, order_id_pk: int, expect: tuple[str, ...], new: str, **values) -> bool:
    """주문 상태를 expect 중 하나일 때만 new 로 바꾼다(조건부 UPDATE). 바꿨으면 True."""
    r = db.execute(update(ChargeOrder).where(ChargeOrder.id == order_id_pk, ChargeOrder.status.in_(expect))
                   .values(status=new, **values))
    db.commit()
    return r.rowcount == 1


# ---- 1) 주문 생성 ---------------------------------------------------------------
def create_order(db: Session, member: Member, amount: int) -> ChargeOrder:
    if not pg.enabled():
        raise err("PG_DISABLED", "결제(PG) 연동이 설정되지 않았습니다", 503)
    if member.status != "ACTIVE":
        raise err("MEMBER_INACTIVE", "이용할 수 없는 회원입니다", 403)
    if not (config.CHARGE_MIN <= amount <= config.CHARGE_MAX):
        raise err("INVALID_AMOUNT", f"충전 금액은 {config.CHARGE_MIN:,}원 ~ {config.CHARGE_MAX:,}원입니다", 422)
    w = db.scalar(select(Wallet).where(Wallet.member_id == member.id))
    if w.status != "ACTIVE":
        raise err("WALLET_SUSPENDED", "지갑이 정지 상태입니다", 403)
    if w.balance + amount > _cap(member):  # 결제 전에 미리 막는다(돈을 받고 나서 거절하는 일을 줄임)
        raise err("BALANCE_LIMIT_EXCEEDED", f"보유 한도({_cap(member):,}원)를 초과합니다", 422)
    o = ChargeOrder(order_id=_new_order_id(), member_id=member.id, wallet_id=w.id, amount=amount)
    db.add(o)
    db.commit()
    return o


# ---- 3) 승인 --------------------------------------------------------------------
# 앱이 준 금액을 저장 주문과 먼저 비교한다. 이미 완료된 주문은 다시 승인하지 않고 기존 결과를 반환한다.
def confirm(db: Session, member: Member, payment_key: str, order_id: str, amount: int) -> ChargeOrder:
    o = _own(db, member, order_id)
    if o.amount != amount:  # 앱이 보낸 금액 위변조: PG 에 가기 전에 차단
        event("charge_amount_mismatch", level=30, order_id=order_id, member_id=member.id)
        raise err("AMOUNT_MISMATCH", "주문 금액과 결제 금액이 일치하지 않습니다", 422)
    if o.status == "DONE":
        return o  # 멱등: 앱이 재시도해도 같은 결과
    if o.status != "READY":
        raise err("INVALID_STATE", f"승인할 수 없는 주문 상태입니다({o.status})", 409)
    if o.payment_key and o.payment_key != payment_key:
        raise err("PAYMENT_KEY_MISMATCH", "이 주문에는 다른 결제가 연결되어 있습니다", 409)

    w = db.get(Wallet, o.wallet_id)
    if w.balance + o.amount > _cap(member):
        _set_status(db, o.id, ("READY",), "FAILED", fail_reason="보유 한도 초과")
        raise err("BALANCE_LIMIT_EXCEEDED", f"보유 한도({_cap(member):,}원)를 초과합니다", 422)

    # 승인 요청 '전에' 결제키를 저장한다 → 응답이 유실돼도 조회/웹훅/정리 작업이 이 결제를 찾아 확정할 수 있다.
    if not o.payment_key:
        o.payment_key = payment_key
        db.commit()

    client = pg.get_client()
    try:
        p = client.confirm(payment_key, order_id, amount)
    except pg.PgError as e:
        if e.code == "ALREADY_PROCESSED_PAYMENT":  # 같은 결제를 이미 승인함 → 현재 상태를 조회해 이어간다
            p = _lookup(client, payment_key)
        elif e.definitive:  # PG 가 명확히 거절: 돈이 움직이지 않았다
            _set_status(db, o.id, ("READY",), "FAILED", fail_reason=f"{e.code} {e.message}"[:200])
            raise err("PAYMENT_DECLINED", e.message, 402) from e
        else:  # 결과를 모른다: 실패로 확정하지 않는다
            event("charge_confirm_uncertain", level=30, order_id=order_id, code=e.code)
            raise err("PG_UNCERTAIN", "결제 결과를 확인 중입니다. 잠시 후 내역에서 확인해주세요", 502) from e
    db.refresh(o)
    return apply_payment(db, o, p)


def _lookup(client: pg.TossClient, payment_key: str) -> dict:
    try:
        return client.get(payment_key)
    except pg.PgError as e:
        raise err("PG_UNCERTAIN", "결제 결과를 확인 중입니다. 잠시 후 내역에서 확인해주세요", 502) from e


# PG 승인 결과와 앱 내부 충전 기록은 서로 다른 상태입니다.
# 승인 응답과 웹훅이 둘 다 도착할 수 있으므로 같은 주문에 잔액이 한 번만 반영되는지 확인하세요.
def apply_payment(db: Session, o: ChargeOrder, p: dict) -> ChargeOrder:
    """PG 가 알려준 결제 상태(p)를 주문에 반영한다. 승인(confirm)·웹훅·정리 작업이 모두 이 함수를 쓴다(멱등)."""
    # 적립은 결제사가 확인해 준 주문 번호·금액이 저장 주문과 일치할 때만 진행한다. 클라이언트의 값을 지갑에 바로 더하지 않는다.
    if p.get("orderId") != o.order_id or int(p.get("totalAmount", -1)) != o.amount:
        # PG 쪽 결제가 우리 주문과 다름 → 어떤 상태든 자동 반영하지 않고 사람이 보게 한다.
        _set_status(db, o.id, ("READY",), "REVIEW", fail_reason="PG 결제 정보가 주문과 다름")
        event("charge_pg_mismatch", level=40, order_id=o.order_id)
        raise err("PG_MISMATCH", "PG 결제 정보가 주문과 일치하지 않습니다. 운영자 확인이 필요합니다", 409)
    status = p.get("status")
    if status == "DONE":
        return _credit(db, o, p)
    if status in ("CANCELED", "ABORTED", "EXPIRED"):
        _set_status(db, o.id, ("READY",), "FAILED", fail_reason=f"PG 상태 {status}")
    elif p.get("paymentKey") and not o.payment_key:  # 입금 대기(가상계좌) 등: 결제키만 저장하고 대기
        o.payment_key = p["paymentKey"]
        db.commit()
    db.refresh(o)
    return o


def _credit(db: Session, o: ChargeOrder, p: dict) -> ChargeOrder:
    """PG 승인(DONE) 확인됨 → 지갑 반영. 지갑에 못 넣으면 그 자리에서 PG 취소."""
    key = p["paymentKey"]
    try:
        wallet_svc.deposit(db, o.wallet_id, o.amount, o.order_id, "PG", ledger.PG_RECEIVABLE, "CHARGE_PG")
    except ApiError as e:  # 한도 초과·지갑 정지: 돈은 이미 승인됐으므로 되돌려줘야 한다
        db.rollback()
        _auto_cancel(db, o, key, f"충전 불가: {e.message}")
        raise err(e.code, f"충전할 수 없어 결제를 취소했습니다: {e.message}", e.status) from e
    receipt = (p.get("receipt") or {}).get("url", "")
    _set_status(db, o.id, ("READY",), "DONE", payment_key=key, method=str(p.get("method") or "")[:30],
                receipt_url=str(receipt)[:300], approved_at=utcnow(), fail_reason="")
    db.refresh(o)
    return o


def _auto_cancel(db: Session, o: ChargeOrder, payment_key: str, reason: str) -> None:
    try:
        pg.get_client().cancel(payment_key, reason, idem=f"autocancel-{o.order_id}")
        _set_status(db, o.id, ("READY",), "FAILED", payment_key=payment_key, fail_reason=f"자동취소 완료: {reason}"[:200])
    except (pg.PgError, ApiError) as e:  # 취소도 못 함 → 운영자가 환불해야 한다(NEEDS_REFUND 목록에 노출)
        _set_status(db, o.id, ("READY",), "NEEDS_REFUND", payment_key=payment_key, fail_reason=f"자동취소 실패: {reason}"[:200])
        event("charge_needs_refund", level=40, order_id=o.order_id, error=str(e))


# ---- 4) 웹훅 / 정리 -------------------------------------------------------------
def handle_webhook(db: Session, payload: dict) -> str:
    """토스 웹훅 처리. 본문은 믿지 않고 paymentKey 로 PG 를 조회해 확인한다. 반환 = 처리 결과 문자열."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    key = data.get("paymentKey")
    if not key or not isinstance(key, str):
        return "ignored"
    client = pg.get_client()
    try:
        p = client.get(key)
    except pg.PgError as e:
        if e.definitive:
            return "unknown_payment"  # PG 에도 없는 결제키 → 무시(200)
        raise err("PG_UNCERTAIN", "PG 조회 실패", 503) from e  # 5xx → PG 가 웹훅을 재전송한다
    o = db.scalar(select(ChargeOrder).where(ChargeOrder.order_id == p.get("orderId")))
    if not o:
        event("webhook_unknown_order", level=30, order_id=str(p.get("orderId"))[:64])
        return "unknown_order"
    try:
        if o.status == "READY":
            apply_payment(db, o, p)
        elif o.status in ("DONE", "CANCELING") and p.get("status") in ("CANCELED", "PARTIAL_CANCELED"):
            _external_cancel(db, o, p)
    except ApiError as e:  # 업무상 처리 불가(이미 자동취소됨 등)는 PG 재전송으로 풀리지 않으니 200 으로 끝낸다
        event("webhook_apply_error", level=30, order_id=o.order_id, code=e.code)
    db.refresh(o)
    return o.status


def reconcile_pending() -> dict:
    """정리 작업: 결제키가 있는 READY 주문은 PG 조회로 확정, 결제창만 열고 끝난 오래된 주문은 만료 처리."""
    from ..db import SessionLocal
    out = {"confirmed": 0, "expired": 0}
    if not pg.enabled():
        return out
    with SessionLocal() as db:
        stale = db.scalars(select(ChargeOrder).where(ChargeOrder.status == "READY",
                                                     ChargeOrder.created_at < utcnow() - timedelta(minutes=3))).all()
        client = pg.get_client()
        for o in stale:
            if o.payment_key:
                try:
                    p = client.get(o.payment_key)
                    before = o.status
                    apply_payment(db, o, p)
                    out["confirmed"] += o.status != before
                except (pg.PgError, ApiError) as e:
                    event("reconcile_error", level=30, order_id=o.order_id, error=str(e))
                    db.rollback()
            elif o.created_at < utcnow() - timedelta(hours=PENDING_EXPIRE_HOURS):
                out["expired"] += _set_status(db, o.id, ("READY",), "FAILED", fail_reason="결제창 미완료(만료)")
    return out


# ---- 5) 환불 --------------------------------------------------------------------
def _attempt_no(db: Session, order_id: str) -> int:
    """이 주문의 환불 시도 횟수(복원된 횟수). 거래내역 유니크(유형, 참조) 충돌을 피하려고 참조번호에 붙인다."""
    return db.scalar(select(func.count()).select_from(WalletTransaction).where(
        WalletTransaction.type == "CHG_REVERT", WalletTransaction.ref_no.like(f"{order_id}:%"))) or 0


def _debit_for_refund(db: Session, o: ChargeOrder) -> None:
    """DONE → CANCELING + 지갑 차감 + 거래내역 + 분개를 한 트랜잭션으로. 이미 쓴 돈이라 잔액이 모자라면 환불 불가."""
    try:
        r = db.execute(update(ChargeOrder).where(ChargeOrder.id == o.id, ChargeOrder.status == "DONE")
                       .values(status="CANCELING"))
        if r.rowcount != 1:
            raise err("INVALID_STATE", "이미 환불 처리 중이거나 환불할 수 없는 상태입니다", 409)
        r = db.execute(update(Wallet).where(Wallet.id == o.wallet_id, Wallet.balance >= o.amount)
                       .values(balance=Wallet.balance - o.amount))
        if r.rowcount != 1:
            raise err("INSUFFICIENT_BALANCE", "충전금을 이미 사용해 잔액이 부족하므로 환불할 수 없습니다", 422)
        bal = db.scalar(select(Wallet.balance).where(Wallet.id == o.wallet_id))
        db.add(WalletTransaction(wallet_id=o.wallet_id, type="CHG_REFUND", amount=o.amount, balance_after=bal,
                                 ref_no=f"{o.order_id}:{_attempt_no(db, o.order_id)}", description="충전 환불"))
        ledger.post(db, "CHARGE_REFUND", o.order_id, [(ledger.wallet_acct(o.wallet_id), o.amount, 0),
                                                      (ledger.PG_RECEIVABLE, 0, o.amount)])
        db.commit()
    except Exception:
        db.rollback()
        raise


def _revert_refund(db: Session, o: ChargeOrder) -> None:
    """PG 가 환불을 명확히 거절 → 미리 차감한 잔액을 되돌리고 DONE 으로 복귀."""
    try:
        n = _attempt_no(db, o.order_id)
        db.execute(update(Wallet).where(Wallet.id == o.wallet_id).values(balance=Wallet.balance + o.amount))
        bal = db.scalar(select(Wallet.balance).where(Wallet.id == o.wallet_id))
        db.add(WalletTransaction(wallet_id=o.wallet_id, type="CHG_REVERT", amount=o.amount, balance_after=bal,
                                 ref_no=f"{o.order_id}:{n}", description="충전 환불 실패 복원"))
        ledger.post(db, "CHARGE_REFUND_REVERT", o.order_id, [(ledger.PG_RECEIVABLE, o.amount, 0),
                                                             (ledger.wallet_acct(o.wallet_id), 0, o.amount)])
        db.execute(update(ChargeOrder).where(ChargeOrder.id == o.id, ChargeOrder.status == "CANCELING")
                   .values(status="DONE"))
        db.commit()
    except Exception:
        db.rollback()
        raise


def cancel_charge(db: Session, order_id: str, reason: str) -> ChargeOrder:
    """운영자 환불. 멱등: CANCELING(이전 시도가 불확실했음)·NEEDS_REFUND 도 같은 함수로 이어서 처리."""
    o = db.scalar(select(ChargeOrder).where(ChargeOrder.order_id == order_id))
    if not o:
        raise err("ORDER_NOT_FOUND", "주문을 찾을 수 없습니다", 404)
    if o.status == "CANCELED":
        return o
    if o.status == "DONE":
        _debit_for_refund(db, o)
    elif o.status not in ("CANCELING", "NEEDS_REFUND"):
        raise err("INVALID_STATE", f"환불할 수 없는 상태입니다({o.status})", 409)
    if not o.payment_key:
        raise err("INVALID_STATE", "PG 결제키가 없는 주문입니다", 409)
    db.refresh(o)

    try:
        pg.get_client().cancel(o.payment_key, reason or "운영자 환불", idem=f"cancel-{o.order_id}")
    except pg.PgError as e:
        if e.code != "ALREADY_CANCELED_PAYMENT":
            if e.definitive:
                if o.status == "CANCELING":
                    _revert_refund(db, o)
                raise err("REFUND_FAILED", e.message, 422) from e
            event("charge_cancel_uncertain", level=30, order_id=order_id, code=e.code)
            raise err("PG_UNCERTAIN", "환불 결과를 확인 중입니다. 같은 요청을 다시 실행하면 이어서 처리됩니다", 502) from e
    _set_status(db, o.id, ("CANCELING", "NEEDS_REFUND"), "CANCELED", canceled_at=utcnow(), fail_reason=reason[:200])
    db.refresh(o)
    return o


def _external_cancel(db: Session, o: ChargeOrder, p: dict) -> None:
    """PG 관리자 화면 등 '우리 시스템 밖'에서 취소된 결제 → 지갑에서 회수. 이미 쓴 돈이면 REVIEW 로 사람이 처리."""
    if p.get("status") != "CANCELED":  # 부분취소는 자동 처리하지 않는다
        _set_status(db, o.id, ("DONE",), "REVIEW", fail_reason="PG 부분취소 감지")
        event("charge_partial_cancel", level=40, order_id=o.order_id)
        return
    if o.status == "DONE":
        try:
            _debit_for_refund(db, o)
        except ApiError as e:
            _set_status(db, o.id, ("DONE",), "REVIEW", fail_reason=f"PG 취소됨, 회수 불가: {e.message}"[:200])
            event("charge_clawback_failed", level=40, order_id=o.order_id)
            return
    _set_status(db, o.id, ("CANCELING",), "CANCELED", canceled_at=utcnow(), fail_reason="PG 에서 취소됨")
