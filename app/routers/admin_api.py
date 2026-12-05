"""
[routers/admin_api.py] 운영자용 API
=========================================================
라우터 전체에 dependencies=[Depends(require_admin)] 가 걸려 있어
이 파일의 모든 API 는 'X-Admin-Key' 헤더가 맞아야만 호출된다.

기능 묶음
  가맹점 관리 : 가맹점(본사) / 점포 / 단말 등록, 단말 키 교체, 가맹점 상태 변경
  회원 관리   : 본인인증(KYC) 반영
  자금        : 수기 입금 확정(개발용·운영 기본 차단), PG 충전 조회/환불
  정산        : 일 정산 실행 / 조회 / 지급완료 처리
"""
from datetime import date

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config, maintenance
from ..db import get_db
from ..deps import require_admin
from ..errors import err
from ..models import AuditLog, ChargeOrder, Member, Merchant, Settlement, Store, Terminal, Withdrawal
from ..security import terminal_secret
from ..services import charges as charge_svc
from ..services import settlement as settle_svc
from ..services import wallet as wallet_svc
from ..services import withdrawals as wd_svc
from ..services.members import audit

router = APIRouter(prefix="/v1/admin", dependencies=[Depends(require_admin)])


class MerchantIn(BaseModel):
    code: str = Field(pattern=r"^[A-Z0-9_]{2,20}$")                   # 대문자/숫자/_ 코드
    brand: str
    name: str
    category: str = "ETC"
    biz_reg_no: str = Field(pattern=r"^\d{3}-\d{2}-\d{5}$")           # 123-45-67890 형식
    fee_bps: int = Field(ge=0, le=1000)                               # 0~10%
    payout_account_ref: str = ""


class StoreIn(BaseModel):
    store_code: str
    name: str
    address: str = ""


class RejectIn(BaseModel):
    reason: str = Field(default="", max_length=100)


class DepositIn(BaseModel):
    wallet_id: int
    amount: int = Field(gt=0)
    ref_no: str = Field(min_length=1, max_length=64)  # 은행/PG 입금통지 고유번호 (= 멱등키)
    source: str = "BANK"


def _commit_unique(db: Session, obj, msg: str):
    """객체를 저장하되, 유니크 제약 위반(중복)이면 409 오류로 바꿔준다."""
    db.add(obj)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise err("DUPLICATE", msg, 409)


# ---- 가맹점 / 점포 / 단말 -----------------------------------------------------
@router.post("/merchants", status_code=201)
def create_merchant(b: MerchantIn, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """가맹점(본사/브랜드) 등록. 예) 세븐일레븐."""
    m = Merchant(**b.model_dump())
    _commit_unique(db, m, "이미 존재하는 가맹점 코드입니다")
    audit(db, actor, "MERCHANT_CREATE", m.code)
    db.commit()
    return {"merchant_id": m.id, "code": m.code}


@router.get("/merchants")
def list_merchants(db: Session = Depends(get_db)):
    """가맹점 목록."""
    return [{"id": m.id, "code": m.code, "brand": m.brand, "category": m.category, "fee_bps": m.fee_bps,
             "status": m.status} for m in db.scalars(select(Merchant).order_by(Merchant.id))]


@router.post("/merchants/{merchant_id}/stores", status_code=201)
def create_store(merchant_id: int, b: StoreIn, db: Session = Depends(get_db)):
    """가맹점 아래에 점포 등록. 예) 세븐일레븐 → 강남점."""
    if not db.get(Merchant, merchant_id):
        raise err("NOT_FOUND", "가맹점이 없습니다", 404)
    s = Store(merchant_id=merchant_id, **b.model_dump())
    _commit_unique(db, s, "이미 존재하는 점포 코드입니다")
    return {"store_id": s.id}


@router.post("/stores/{store_id}/terminals", status_code=201)
def create_terminal(store_id: int, terminal_no: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """점포에 POS 단말 등록 + 단말 서명키 발급.
    키는 DB에 저장되지 않고 (마스터키, 단말ID, 키버전)에서 계산되는 값이다."""
    if not db.get(Store, store_id):
        raise err("NOT_FOUND", "점포가 없습니다", 404)
    t = Terminal(store_id=store_id, terminal_no=terminal_no)
    _commit_unique(db, t, "이미 존재하는 단말번호입니다")
    audit(db, actor, "TERMINAL_CREATE", str(t.id))
    db.commit()
    return {"terminal_id": t.id, "secret": terminal_secret(t.id, t.key_version)}


@router.post("/terminals/{terminal_id}/rotate-key")
def rotate_key(terminal_id: int, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """단말 키 교체: key_version 을 올리면 예전 키로 만든 서명은 전부 무효가 된다(키 유출 대응)."""
    t = db.get(Terminal, terminal_id)
    if not t:
        raise err("NOT_FOUND", "단말이 없습니다", 404)
    t.key_version += 1
    audit(db, actor, "TERMINAL_KEY_ROTATE", str(t.id))
    db.commit()
    return {"terminal_id": t.id, "secret": terminal_secret(t.id, t.key_version)}


@router.post("/merchants/{merchant_id}/status")
def set_merchant_status(merchant_id: int, status: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """가맹점 상태 변경(ACTIVE/SUSPENDED/CLOSED). 중지되면 모든 점포·단말의 결제가 즉시 차단된다."""
    m = db.get(Merchant, merchant_id)
    if not m or status not in ("ACTIVE", "SUSPENDED", "CLOSED"):
        raise err("INVALID_REQUEST", "가맹점 또는 상태값이 올바르지 않습니다", 422)
    m.status = status
    audit(db, actor, "MERCHANT_STATUS", m.code, status)
    db.commit()
    return {"id": m.id, "status": m.status}


# ---- 회원 / 자금 ---------------------------------------------------------------
@router.post("/members/{member_id}/kyc")
def set_kyc(member_id: int, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """본인인증(KYC) 완료 반영 → 지갑 보유한도가 50만원 → 200만원으로 상향.
    실제 운영에서는 본인확인기관 연동 결과를 운영 시스템이 이 API로 전달한다."""
    m = db.get(Member, member_id)
    if not m:
        raise err("NOT_FOUND", "회원이 없습니다", 404)
    m.kyc_verified = True
    audit(db, actor, "KYC_VERIFIED", str(m.id))
    db.commit()
    return {"member_id": m.id, "kyc_verified": True}


@router.post("/deposits")
def deposit(b: DepositIn, response: Response, actor: str = Depends(require_admin),
            db: Session = Depends(get_db)):
    """수기 입금 확정(충전). 은행 입금 확인 후 운영자가 호출, ref_no 로 멱등.
    실제 입금 근거 없이 잔액이 생기는 경로라 운영(production)에서는 기본 차단(ALLOW_MANUAL_DEPOSIT=true 로만 허용).
    카드 충전은 PG 연동(/v1/me/charges)을 쓴다."""
    if not config.ALLOW_MANUAL_DEPOSIT:
        raise err("MANUAL_DEPOSIT_DISABLED", "수기 입금 확정은 이 환경에서 비활성화되어 있습니다", 403)
    tx, created = wallet_svc.deposit(db, b.wallet_id, b.amount, b.ref_no, b.source)
    audit(db, actor, "DEPOSIT", str(b.wallet_id), f"{b.ref_no} {b.amount}")
    db.commit()
    response.status_code = 201 if created else 200
    return {"tx_id": tx.id, "balance_after": tx.balance_after, "created": created}


# ---- PG 충전 -------------------------------------------------------------------
def _charge(o: ChargeOrder):
    return {"id": o.id, "order_id": o.order_id, "member_id": o.member_id, "amount": o.amount, "status": o.status,
            "method": o.method, "payment_key": o.payment_key, "fail_reason": o.fail_reason,
            "created_at": o.created_at.isoformat() + "Z",
            "approved_at": o.approved_at.isoformat() + "Z" if o.approved_at else None,
            "canceled_at": o.canceled_at.isoformat() + "Z" if o.canceled_at else None}


@router.get("/charges")
def list_charges(status: str | None = Query(None, pattern="^(READY|DONE|FAILED|CANCELING|CANCELED|NEEDS_REFUND|REVIEW)$"),
                 db: Session = Depends(get_db)):
    """PG 충전 주문 목록(최신 200건). NEEDS_REFUND/REVIEW 는 운영자가 처리해야 하는 건."""
    q = select(ChargeOrder).order_by(ChargeOrder.id.desc()).limit(200)
    if status:
        q = q.where(ChargeOrder.status == status)
    return [_charge(o) for o in db.scalars(q)]


@router.post("/charges/{order_id}/cancel")
def cancel_charge(order_id: str, b: RejectIn, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """충전 환불(전액): 회원 잔액 차감 → PG 카드 취소. 충전금을 이미 써서 잔액이 모자라면 422.
    502 PG_UNCERTAIN 이면 같은 요청을 다시 보내면 이어서 처리한다(멱등)."""
    try:
        o = charge_svc.cancel_charge(db, order_id, b.reason)
    finally:
        audit(db, actor, "CHARGE_CANCEL", order_id, b.reason)
        db.commit()
    return _charge(o)


# ---- 정산 ----------------------------------------------------------------------
@router.post("/settlements/run")
def run_settlement(settle_date: date, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """지정한 한국 날짜(전일 이전)의 정산 생성. 새로 만들어진 정산 목록을 반환(이미 있던 것은 제외)."""
    rows = settle_svc.run_daily(db, settle_date)
    audit(db, actor, "SETTLEMENT_RUN", str(settle_date), f"created={len(rows)}")
    db.commit()
    return [{"id": s.id, "merchant_id": s.merchant_id, "net": s.net_amount, "fee": s.fee_amount,
             "payout": s.payout_amount} for s in rows]


@router.get("/settlements")
def list_settlements(merchant_id: int | None = None, db: Session = Depends(get_db)):
    """정산 목록(최신 200건). merchant_id 로 특정 가맹점만 볼 수 있다."""
    q = select(Settlement).order_by(Settlement.settle_date.desc(), Settlement.id.desc()).limit(200)
    if merchant_id:
        q = q.where(Settlement.merchant_id == merchant_id)
    return [{"id": s.id, "merchant_id": s.merchant_id, "settle_date": s.settle_date.isoformat(),
             "sales": s.sales_amount, "cancel": s.cancel_amount, "net": s.net_amount, "fee": s.fee_amount,
             "payout": s.payout_amount, "status": s.status} for s in db.scalars(q)]


@router.post("/settlements/{settlement_id}/paid")
def settlement_paid(settlement_id: int, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """송금 완료된 정산건을 PAID 로 표시."""
    s = settle_svc.mark_paid(db, settlement_id)
    audit(db, actor, "SETTLEMENT_PAID", str(settlement_id))
    db.commit()
    return {"id": s.id, "status": s.status}


# ---- 출금 ----------------------------------------------------------------------
def _wd(w: Withdrawal):
    return {"id": w.id, "withdrawal_no": w.withdrawal_no, "member_id": w.member_id, "amount": w.amount,
            "bank_code": w.bank_code, "account": w.account_masked, "status": w.status,
            "reject_reason": w.reject_reason, "requested_at": w.requested_at.isoformat() + "Z",
            "processed_at": w.processed_at.isoformat() + "Z" if w.processed_at else None}


@router.get("/withdrawals")
def list_withdrawals(status: str | None = Query(None, pattern="^(REQUESTED|COMPLETED|REJECTED)$"),
                     db: Session = Depends(get_db)):
    """출금 신청 목록(최신 200건). status 로 처리 대기(REQUESTED)만 볼 수 있다."""
    q = select(Withdrawal).order_by(Withdrawal.id.desc()).limit(200)
    if status:
        q = q.where(Withdrawal.status == status)
    return [_wd(w) for w in db.scalars(q)]


@router.get("/withdrawals/{withdrawal_id}/account")
def withdrawal_account(withdrawal_id: int, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """송금 처리용 실계좌번호 조회(처리 대기 건만). 열람할 때마다 감사로그가 남는다.
    이 값으로 은행 송금(펌뱅킹/인터넷뱅킹)을 마친 뒤 /complete 를 호출한다."""
    w, account_no, holder = wd_svc.reveal_account(db, withdrawal_id)
    audit(db, actor, "WITHDRAW_ACCOUNT_VIEW", w.withdrawal_no)
    db.commit()
    return {"withdrawal_no": w.withdrawal_no, "amount": w.amount, "bank_code": w.bank_code,
            "account_no": account_no, "holder_name_hint": holder}


@router.post("/withdrawals/{withdrawal_id}/complete")
def complete_withdrawal(withdrawal_id: int, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """은행 송금을 마친 출금건을 완료 처리(멱등)."""
    w = wd_svc.complete(db, withdrawal_id)
    audit(db, actor, "WITHDRAW_COMPLETE", w.withdrawal_no)
    db.commit()
    return _wd(w)


@router.post("/withdrawals/{withdrawal_id}/reject")
def reject_withdrawal(withdrawal_id: int, b: RejectIn, actor: str = Depends(require_admin),
                      db: Session = Depends(get_db)):
    """송금 불가(계좌 오류 등) → 거절하고 회원 잔액을 환원(멱등)."""
    w = wd_svc.reject(db, withdrawal_id, b.reason)
    audit(db, actor, "WITHDRAW_REJECT", w.withdrawal_no, b.reason)
    db.commit()
    return _wd(w)


# ---- 운영 ----------------------------------------------------------------------
@router.post("/maintenance/cleanup")
def run_cleanup(actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """정리 작업(만료 바코드·오래된 Nonce)을 지금 실행하고 삭제 건수를 돌려준다."""
    out = maintenance.run_once()
    audit(db, actor, "CLEANUP", "", str(out))
    db.commit()
    return out


@router.get("/audit-logs")
def audit_logs(limit: int = Query(100, ge=1, le=500), action: str | None = None, db: Session = Depends(get_db)):
    """감사로그(최신순). 누가 언제 무엇을 했는지 추적한다."""
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
    if action:
        q = q.where(AuditLog.action == action)
    return [{"id": a.id, "actor": a.actor, "action": a.action, "target": a.target, "detail": a.detail,
             "created_at": a.created_at.isoformat() + "Z"} for a in db.scalars(q)]
