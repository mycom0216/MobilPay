"""
[services/settlement.py] 가맹점 일 정산
=========================================================
"어제 가맹점이 얼마를 팔았고, 우리가 수수료를 얼마 떼고, 얼마를 입금해줘야 하는가"를 계산합니다.

계산식 (가맹점별, 한국시간 하루 기준)
    순매출  = 승인 합계 - 취소 합계
    수수료  = 순매출 × 수수료율(bp) ÷ 10000   (원 단위 절사)
    지급액  = 순매출 - 수수료

예) 승인 12,000 / 취소 5,000 / 수수료율 150bp(1.5%)
    순매출 7,000 → 수수료 105 → 지급액 6,895

정산 날짜 기준
  - 승인은 '승인일', 취소는 '취소일' 기준으로 집계한다.
    (어제 판매 → 오늘 취소라면 오늘 정산에서 차감 → 이미 지급한 돈을 자연스럽게 환수)
"""
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import kst_day_window, utcnow
from ..errors import err
from ..models import Merchant, Payment, PaymentCancel, Settlement
from . import ledger


def _fee(net: int, bps: int) -> int:
    """수수료 계산. 정수 나눗셈(//)으로 원 단위 이하는 버린다.
    순매출이 음수(예: 어제 매출을 오늘 취소해 오늘 순매출이 마이너스)면 수수료도 환수(음수)로 계산한다.
    """
    return net * bps // 10000 if net >= 0 else -((-net) * bps // 10000)


def run_daily(db: Session, settle_date: date) -> list[Settlement]:
    """한국 날짜 settle_date 하루치 정산을 모든 가맹점에 대해 생성한다.
    - 이미 정산된 가맹점은 건너뜀 → 여러 번 실행해도 안전(멱등)
    - 오늘/미래 날짜는 거래가 아직 끝나지 않았으므로 거부
    """
    today_kst = (utcnow() + timedelta(hours=9)).date()
    if settle_date >= today_kst:
        raise err("SETTLE_DATE_INVALID", "정산은 전일 이전 날짜만 가능합니다", 422)

    s, e = kst_day_window(settle_date)  # 한국 하루를 UTC 구간으로 변환

    # 가맹점별 승인 합계/건수 → {가맹점ID: (합계, 건수)}
    sales = {r[0]: (r[1], r[2]) for r in db.execute(
        select(Payment.merchant_id, func.sum(Payment.amount), func.count())
        .where(Payment.approved_at >= s, Payment.approved_at < e).group_by(Payment.merchant_id))}
    # 가맹점별 취소 합계/건수 (취소 테이블에는 가맹점 정보가 없어 Payment 와 조인한다)
    cancels = {r[0]: (r[1], r[2]) for r in db.execute(
        select(Payment.merchant_id, func.sum(PaymentCancel.amount), func.count())
        .join(Payment, Payment.id == PaymentCancel.payment_id)
        .where(PaymentCancel.canceled_at >= s, PaymentCancel.canceled_at < e).group_by(Payment.merchant_id))}

    out = []
    # 승인 또는 취소가 하나라도 있었던 가맹점만 순회
    for mid in sorted(set(sales) | set(cancels)):
        # 이미 이 날짜 정산이 있으면 건너뜀
        if db.scalar(select(Settlement.id).where(Settlement.merchant_id == mid, Settlement.settle_date == settle_date)):
            continue
        m = db.get(Merchant, mid)
        sa, sc = sales.get(mid, (0, 0))   # 승인 금액, 건수
        ca, cc = cancels.get(mid, (0, 0))  # 취소 금액, 건수
        net = sa - ca
        fee = _fee(net, m.fee_bps)
        st = Settlement(merchant_id=mid, settle_date=settle_date, sales_count=sc, cancel_count=cc,
                        sales_amount=sa, cancel_amount=ca, net_amount=net, fee_amount=fee, payout_amount=net - fee)
        try:
            db.add(st)
            db.flush()  # 유니크 제약 위반(동시 실행으로 중복 생성)을 commit 전에 미리 감지

            # 장부 정리: 쌓여 있던 '가맹점 미지급금'을 없애고 → 수수료 수익 + 현금 지급으로 바꾼다.
            #   정상(순매출 ≥ 0):  차변 가맹점 net  /  대변 수수료수익 fee + 대변 현금 (net-fee)
            #   음수(순매출 < 0):  가맹점이 오히려 갚을 돈 → 같은 분개를 반대 방향으로
            ma = ledger.merchant_acct(mid)
            if net >= 0:
                lines = [(ma, net, 0), (ledger.FEE_REVENUE, 0, fee), (ledger.CASH, 0, net - fee)]
            else:
                lines = [(ma, 0, -net), (ledger.FEE_REVENUE, -fee, 0), (ledger.CASH, -(net - fee), 0)]
            ledger.post(db, "SETTLEMENT", f"{mid}:{settle_date}", lines)
            db.commit()
            out.append(st)
        except IntegrityError:  # 다른 프로세스가 먼저 같은 정산을 만들었다 → 이 가맹점은 건너뜀
            db.rollback()
    return out


def mark_paid(db: Session, settlement_id: int) -> Settlement:
    """은행 송금이 끝난 정산건을 '지급완료(PAID)'로 표시. 이미 PAID 면 아무것도 하지 않는다(멱등)."""
    st = db.get(Settlement, settlement_id)
    if not st:
        raise err("SETTLEMENT_NOT_FOUND", "정산내역이 없습니다", 404)
    if st.status != "PAID":
        st.status, st.paid_at = "PAID", utcnow()
        db.commit()
    return st
