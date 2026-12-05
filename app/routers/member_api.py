"""
[routers/member_api.py] 모바일 앱(회원)용 API
=========================================================
라우터(Router)의 역할: HTTP 요청을 받아 '입력 검증 → 서비스 호출 → 응답 변환'만 한다.
업무 규칙(잔액 계산, 한도 등)은 services/ 에 있고, 여기에는 넣지 않는다(역할 분리).

엔드포인트
  POST /v1/auth/signup          회원가입
  POST /v1/auth/login           로그인(토큰 발급)
  GET  /v1/me/wallet            내 잔액
  GET  /v1/me/transactions      내 거래내역(커서 페이징)
  POST /v1/me/barcodes          결제 바코드 발급 (PIN 필요)
  GET  /v1/me/barcodes/{id}     바코드 상태 조회 (앱이 주기적으로 호출해 결제 완료 감지)
  POST /v1/me/withdrawals       출금 신청 (PIN·본인인증 필요, 멱등)
  GET  /v1/me/withdrawals       내 출금 내역
  POST /v1/me/charges           충전 주문 생성 (PG 결제창에 넘길 orderId·금액 발급)
  POST /v1/me/charges/confirm   PG 결제 승인 (결제창 인증 후 서버가 금액 대조 → PG 승인 → 지갑 반영)
  GET  /v1/me/charges           내 충전 내역
"""
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import config, ratelimit
from ..barcode import render_svg
from ..db import get_db, utcnow
from ..deps import current_member
from ..errors import err
from ..models import Barcode, ChargeOrder, Member, Wallet, WalletTransaction, Withdrawal
from ..services import charges as charge_svc
from ..services import members as svc
from ..services import withdrawals as wd_svc

router = APIRouter(prefix="/v1")  # 이 파일의 모든 경로 앞에 /v1 이 붙는다


# ---- 요청 본문 형식 (Pydantic) ------------------------------------------------
# 형식이 맞지 않으면 FastAPI 가 서비스 호출 전에 자동으로 422 응답을 낸다.
class SignupIn(BaseModel):
    login_id: str
    password: str = Field(min_length=10, max_length=128)
    name: str = Field(min_length=1, max_length=50)
    phone: str
    pin: str


class LoginIn(BaseModel):
    login_id: str
    password: str


class ChargeIn(BaseModel):
    amount: int = Field(gt=0)


class ChargeConfirmIn(BaseModel):
    payment_key: str = Field(min_length=1, max_length=200)   # PG 결제창 성공 후 받은 paymentKey
    order_id: str = Field(min_length=6, max_length=64)
    amount: int = Field(gt=0)                                  # 결제창이 알려준 금액(서버가 주문 금액과 대조)


class PinIn(BaseModel):
    pin: str


class WithdrawIn(BaseModel):
    amount: int = Field(gt=0)
    bank_code: str                                       # 금융결제원 은행코드 3자리 (예: 088 신한)
    account_no: str                                      # 숫자 8~16자리. 서버는 끝 4자리만 저장
    pin: str
    client_request_id: str = Field(min_length=8, max_length=64)  # 앱이 만든 UUID 등(멱등키)


@router.post("/auth/signup", status_code=201)
def signup(body: SignupIn, request: Request, db: Session = Depends(get_db)):
    """회원가입. 성공하면 회원ID와 지갑ID를 돌려준다. (같은 IP 의 대량 가입은 속도 제한)"""
    ratelimit.hit(f"signup:{ratelimit.client_ip(request)}", config.RATE_SIGNUP_PER_HOUR, 3600)
    m = svc.signup(db, **body.model_dump())  # body 의 필드를 그대로 인자로 펼쳐 전달
    return {"member_id": m.id, "wallet_id": m.wallet.id}


@router.post("/auth/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    """로그인. 이후 모든 /me API 호출에 'Authorization: Bearer <access_token>' 헤더로 사용.
    계정 잠금과 별개로 '출처(IP)' 기준 속도 제한: 한 아이디 집중 공격과 여러 아이디 돌려 대입 둘 다 막는다."""
    ip = ratelimit.client_ip(request)
    ratelimit.hit(f"login-ip:{ip}", config.RATE_LOGIN_IP_PER_MIN, 60)
    ratelimit.hit(f"login:{ip}:{body.login_id[:40]}", config.RATE_LOGIN_PER_MIN, 60)
    return {"access_token": svc.login(db, body.login_id, body.password), "token_type": "Bearer"}


@router.get("/me/wallet")
def my_wallet(m: Member = Depends(current_member), db: Session = Depends(get_db)):
    """내 잔액 조회. current_member 의존성이 토큰을 검증해 로그인한 회원(m)을 넘겨준다."""
    w = db.scalar(select(Wallet).where(Wallet.member_id == m.id))
    return {"wallet_id": w.id, "balance": w.balance, "status": w.status, "kyc_verified": m.kyc_verified}


@router.get("/me/transactions")
def my_transactions(limit: int = Query(30, ge=1, le=100), before_id: int | None = None,
                    m: Member = Depends(current_member), db: Session = Depends(get_db)):
    """내 거래내역(최신순). 커서 페이징: 다음 페이지는 마지막 id 를 before_id 로 넘기면 그보다 오래된 것을 준다.
    (offset 방식보다 데이터가 계속 쌓여도 중복/누락이 없고 빠르다)"""
    w = db.scalar(select(Wallet).where(Wallet.member_id == m.id))
    q = select(WalletTransaction).where(WalletTransaction.wallet_id == w.id)  # 반드시 '내 지갑'만
    if before_id:
        q = q.where(WalletTransaction.id < before_id)
    rows = db.scalars(q.order_by(WalletTransaction.id.desc()).limit(limit)).all()
    return [{"id": r.id, "type": r.type, "amount": r.amount, "balance_after": r.balance_after,
             "ref_no": r.ref_no, "description": r.description, "created_at": r.created_at.isoformat() + "Z"}
            for r in rows]  # 끝의 "Z" = UTC 표시


@router.post("/me/barcodes", status_code=201)
def issue_barcode(body: PinIn, m: Member = Depends(current_member), db: Session = Depends(get_db)):
    """앱의 결제 바코드 화면: PIN 확인 후 3분짜리 1회용 바코드 발급.
    응답의 barcode(원문 숫자)는 지금 한 번만 볼 수 있고, svg 는 화면에 그릴 바코드 이미지다."""
    ratelimit.hit(f"barcode:{m.id}", config.RATE_BARCODE_PER_MIN, 60)
    b, value = svc.issue_barcode(db, m, body.pin)
    return {"barcode_id": b.id, "barcode": value, "expires_at": b.expires_at.isoformat() + "Z",
            "svg": render_svg(value)}


@router.get("/me/barcodes/{barcode_id}")
def barcode_status(barcode_id: int, m: Member = Depends(current_member), db: Session = Depends(get_db)):
    """바코드 상태 조회. 앱이 2~3초마다 호출해 status 가 USED 로 바뀌면 '결제 완료' 화면을 띄운다.
    ISSUED 인데 만료시각이 지났다면 EXPIRED 로 보여준다(DB 값은 그대로 두고 계산만)."""
    b = db.get(Barcode, barcode_id)
    if not b or b.member_id != m.id:  # 남의 바코드는 '없음'으로 응답 (존재 여부도 노출하지 않음)
        raise err("NOT_FOUND", "바코드를 찾을 수 없습니다", 404)
    status = "EXPIRED" if b.status == "ISSUED" and b.expires_at <= utcnow() else b.status
    return {"barcode_id": b.id, "status": status, "expires_at": b.expires_at.isoformat() + "Z"}


def _wd(w: Withdrawal):
    return {"withdrawal_no": w.withdrawal_no, "amount": w.amount, "bank_code": w.bank_code,
            "account": w.account_masked, "status": w.status, "reject_reason": w.reject_reason,
            "requested_at": w.requested_at.isoformat() + "Z",
            "processed_at": w.processed_at.isoformat() + "Z" if w.processed_at else None}


@router.post("/me/withdrawals", status_code=201)
def request_withdrawal(body: WithdrawIn, response: Response, m: Member = Depends(current_member),
                       db: Session = Depends(get_db)):
    """출금 신청: 신청 즉시 잔액이 차감되고, 운영자가 송금을 마치면 COMPLETED, 불가하면 REJECTED + 환원.
    같은 client_request_id 재전송은 200 + 기존 결과(이중 출금 없음)."""
    ratelimit.hit(f"withdraw:{m.id}", config.RATE_WITHDRAW_PER_HOUR, 3600)
    w, created = wd_svc.request_withdrawal(db, m, body.pin, body.amount, body.bank_code, body.account_no,
                                           body.client_request_id)
    response.status_code = 201 if created else 200
    return _wd(w)


@router.get("/me/withdrawals")
def my_withdrawals(limit: int = Query(30, ge=1, le=100), m: Member = Depends(current_member),
                   db: Session = Depends(get_db)):
    """내 출금 내역(최신순)."""
    rows = db.scalars(select(Withdrawal).where(Withdrawal.member_id == m.id)
                      .order_by(Withdrawal.id.desc()).limit(limit)).all()
    return [_wd(w) for w in rows]


def _charge(o: ChargeOrder):
    return {"order_id": o.order_id, "amount": o.amount, "status": o.status, "method": o.method,
            "receipt_url": o.receipt_url, "fail_reason": o.fail_reason,
            "created_at": o.created_at.isoformat() + "Z",
            "approved_at": o.approved_at.isoformat() + "Z" if o.approved_at else None}


@router.post("/me/charges", status_code=201)
def create_charge(body: ChargeIn, m: Member = Depends(current_member), db: Session = Depends(get_db)):
    """충전 주문 생성. 앱은 응답의 client_key/customer_key/order_id/amount 로 PG 결제창(SDK)을 연다.
    금액은 이 시점에 서버가 확정하며, 이후 승인 단계에서 PG 가 알려주는 금액과 반드시 대조한다."""
    ratelimit.hit(f"charge:{m.id}", config.RATE_CHARGE_PER_HOUR, 3600)
    o = charge_svc.create_order(db, m, body.amount)
    return {"order_id": o.order_id, "amount": o.amount, "order_name": "MobilPay 충전", "pg": config.PG_PROVIDER,
            "client_key": config.TOSS_CLIENT_KEY, "customer_key": charge_svc.customer_key(m.id)}


@router.post("/me/charges/confirm")
def confirm_charge(body: ChargeConfirmIn, m: Member = Depends(current_member), db: Session = Depends(get_db)):
    """결제 승인. 같은 주문을 다시 호출해도 한 번만 충전된다. status=DONE 이면 잔액에 반영 완료.
    502 PG_UNCERTAIN 이면 승인 여부를 확인 중이라는 뜻(웹훅/조회로 곧 확정되니 GET /v1/me/charges 로 확인)."""
    ratelimit.hit(f"charge-confirm:{m.id}", config.RATE_CHARGE_PER_HOUR, 3600)
    return _charge(charge_svc.confirm(db, m, body.payment_key, body.order_id, body.amount))


@router.get("/me/charges")
def my_charges(limit: int = Query(30, ge=1, le=100), m: Member = Depends(current_member),
               db: Session = Depends(get_db)):
    """내 충전 내역(최신순)."""
    rows = db.scalars(select(ChargeOrder).where(ChargeOrder.member_id == m.id)
                      .order_by(ChargeOrder.id.desc()).limit(limit)).all()
    return [_charge(o) for o in rows]
