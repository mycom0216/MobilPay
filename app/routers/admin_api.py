"""
[routers/admin_api.py] 운영자용 API
=========================================================
라우터 전체에 dependencies=[Depends(require_admin)] 가 걸려 있어
이 파일의 모든 API 는 'X-Admin-Key' 헤더가 맞아야만 호출된다.

기능 묶음
  가맹점 관리 : 가맹점(본사) / 점포 / 단말 등록, 단말 키 교체, 가맹점 상태 변경
  회원 관리   : 본인인증(KYC) 반영
  자금        : 입금 확정(충전)
  정산        : 일 정산 실행 / 조회 / 지급완료 처리
"""
from datetime import date

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import require_admin
from ..errors import err
from ..models import Member, Merchant, Settlement, Store, Terminal
from ..security import terminal_secret
from ..services import settlement as settle_svc
from ..services import wallet as wallet_svc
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
def create_merchant(b: MerchantIn, db: Session = Depends(get_db)):
    """가맹점(본사/브랜드) 등록. 예) 세븐일레븐."""
    m = Merchant(**b.model_dump())
    _commit_unique(db, m, "이미 존재하는 가맹점 코드입니다")
    audit(db, "admin", "MERCHANT_CREATE", m.code)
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
def create_terminal(store_id: int, terminal_no: str, db: Session = Depends(get_db)):
    """점포에 POS 단말 등록 + 단말 서명키 발급.
    키는 DB에 저장되지 않고 (마스터키, 단말ID, 키버전)에서 계산되는 값이다."""
    if not db.get(Store, store_id):
        raise err("NOT_FOUND", "점포가 없습니다", 404)
    t = Terminal(store_id=store_id, terminal_no=terminal_no)
    _commit_unique(db, t, "이미 존재하는 단말번호입니다")
    audit(db, "admin", "TERMINAL_CREATE", str(t.id))
    db.commit()
    return {"terminal_id": t.id, "secret": terminal_secret(t.id, t.key_version)}


@router.post("/terminals/{terminal_id}/rotate-key")
def rotate_key(terminal_id: int, db: Session = Depends(get_db)):
    """단말 키 교체: key_version 을 올리면 예전 키로 만든 서명은 전부 무효가 된다(키 유출 대응)."""
    t = db.get(Terminal, terminal_id)
    if not t:
        raise err("NOT_FOUND", "단말이 없습니다", 404)
    t.key_version += 1
    audit(db, "admin", "TERMINAL_KEY_ROTATE", str(t.id))
    db.commit()
    return {"terminal_id": t.id, "secret": terminal_secret(t.id, t.key_version)}


@router.post("/merchants/{merchant_id}/status")
def set_merchant_status(merchant_id: int, status: str, db: Session = Depends(get_db)):
    """가맹점 상태 변경(ACTIVE/SUSPENDED/CLOSED). 중지되면 모든 점포·단말의 결제가 즉시 차단된다."""
    m = db.get(Merchant, merchant_id)
    if not m or status not in ("ACTIVE", "SUSPENDED", "CLOSED"):
        raise err("INVALID_REQUEST", "가맹점 또는 상태값이 올바르지 않습니다", 422)
    m.status = status
    audit(db, "admin", "MERCHANT_STATUS", m.code, status)
    db.commit()
    return {"id": m.id, "status": m.status}


# ---- 회원 / 자금 ---------------------------------------------------------------
@router.post("/members/{member_id}/kyc")
def set_kyc(member_id: int, db: Session = Depends(get_db)):
    """본인인증(KYC) 완료 반영 → 지갑 보유한도가 50만원 → 200만원으로 상향.
    실제 운영에서는 본인확인기관 연동 결과를 운영 시스템이 이 API로 전달한다."""
    m = db.get(Member, member_id)
    if not m:
        raise err("NOT_FOUND", "회원이 없습니다", 404)
    m.kyc_verified = True
    audit(db, "admin", "KYC_VERIFIED", str(m.id))
    db.commit()
    return {"member_id": m.id, "kyc_verified": True}


@router.post("/deposits")
def deposit(b: DepositIn, response: Response, db: Session = Depends(get_db)):
    """입금 확정(충전). 은행 가상계좌/PG 입금통지를 받은 뒤 호출한다. ref_no 로 멱등."""
    tx, created = wallet_svc.deposit(db, b.wallet_id, b.amount, b.ref_no, b.source)
    audit(db, "admin", "DEPOSIT", str(b.wallet_id), f"{b.ref_no} {b.amount}")
    db.commit()
    response.status_code = 201 if created else 200
    return {"tx_id": tx.id, "balance_after": tx.balance_after, "created": created}


# ---- 정산 ----------------------------------------------------------------------
@router.post("/settlements/run")
def run_settlement(settle_date: date, db: Session = Depends(get_db)):
    """지정한 한국 날짜(전일 이전)의 정산 생성. 새로 만들어진 정산 목록을 반환(이미 있던 것은 제외)."""
    rows = settle_svc.run_daily(db, settle_date)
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
def settlement_paid(settlement_id: int, db: Session = Depends(get_db)):
    """송금 완료된 정산건을 PAID 로 표시."""
    s = settle_svc.mark_paid(db, settlement_id)
    return {"id": s.id, "status": s.status}
