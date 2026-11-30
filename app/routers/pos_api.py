"""
[routers/pos_api.py] 가맹점 POS 단말용 API
=========================================================
세븐일레븐 같은 가맹점 POS 가 호출합니다. 모든 요청은 deps.pos_auth 의 HMAC 서명 검증을 통과해야 합니다.

엔드포인트
  POST /v1/pos/payments                    결제 승인 (바코드 + 금액 + 주문번호)
  POST /v1/pos/payments/{번호}/cancel      결제 취소 (전체/부분)
  GET  /v1/pos/payments/{번호}             결제 조회

HTTP 상태코드 약속
  201 Created : 이번 요청으로 새로 처리됨
  200 OK      : 같은 요청의 재전송 → 이전 결과를 그대로 반환 (멱등)
"""
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import PosContext, pos_auth
from ..errors import err
from ..models import Payment
from ..services import payments

router = APIRouter(prefix="/v1/pos")


class PayIn(BaseModel):
    """결제 요청 본문."""
    merchant_order_no: str = Field(min_length=1, max_length=64)  # 가맹점이 정한 주문번호(= 멱등키)
    barcode: str = Field(pattern=r"^\d{20}$")                    # 스캔한 20자리 숫자 바코드
    amount: int = Field(gt=0)                                    # 결제 금액(원), 0보다 커야 함


class CancelIn(BaseModel):
    """취소 요청 본문."""
    merchant_cancel_no: str = Field(min_length=1, max_length=64)  # 취소 멱등키
    amount: int | None = Field(default=None, gt=0)                # 생략하면 남은 금액 전부 취소
    reason: str = ""


def _pay(p: Payment):
    """Payment 객체 → 응답 JSON. 응답 형식을 한곳에서 관리한다."""
    return {"payment_no": p.payment_no, "merchant_order_no": p.merchant_order_no, "amount": p.amount,
            "canceled_amount": p.canceled_amount, "status": p.status,
            "approved_at": p.approved_at.isoformat() + "Z"}


@router.post("/payments")
def pay(body: PayIn, response: Response, ctx: PosContext = Depends(pos_auth), db: Session = Depends(get_db)):
    """결제 승인. ctx 는 인증된 POS 의 단말/점포/가맹점 정보."""
    p, created = payments.approve(db, ctx.terminal, ctx.store, ctx.merchant, body.merchant_order_no,
                                  body.barcode, body.amount)
    response.status_code = 201 if created else 200  # 새 결제 201, 재전송 200
    return _pay(p)


@router.post("/payments/{payment_no}/cancel")
def cancel(payment_no: str, body: CancelIn, response: Response, ctx: PosContext = Depends(pos_auth),
           db: Session = Depends(get_db)):
    """결제 취소. 인증된 가맹점(ctx.merchant)의 결제만 취소할 수 있다."""
    c, p, created = payments.cancel(db, ctx.merchant, payment_no, body.merchant_cancel_no, body.amount, body.reason)
    response.status_code = 201 if created else 200
    return {"cancel_no": c.cancel_no, "canceled": c.amount, "payment": _pay(p)}


@router.get("/payments/{payment_no}")
def inquiry(payment_no: str, ctx: PosContext = Depends(pos_auth), db: Session = Depends(get_db)):
    """결제 조회. 타 가맹점 결제는 보이지 않는다(merchant_id 조건)."""
    p = db.scalar(select(Payment).where(Payment.payment_no == payment_no, Payment.merchant_id == ctx.merchant.id))
    if not p:
        raise err("PAYMENT_NOT_FOUND", "결제내역을 찾을 수 없습니다", 404)
    return _pay(p)
