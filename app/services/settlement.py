"""
[services/settlement.py] 가맹점 일 정산
=========================================================
"어제 가맹점이 얼마를 팔았고, 우리가 수수료를 얼마 떼고, 얼마를 입금해줘야 하는가"를 계산합니다.

계산식 (가맹점별, 한국시간 하루 기준)
    순매출  = 승인 합계 - 취소 합계
    수수료  = 승인 건별 수수료 합계 - 취소분 수수료 환수 합계
    지급액  = 순매출 - 수수료

    · 승인 건별 수수료 = 승인액 × 수수료율(bp) ÷ 10000 (원 단위 절사)
    · 취소분 환수액   = 그 결제 수수료 × (누적 취소액 ÷ 승인액) 의 '증분'
      → 취소를 몇 번에 나눠, 며칠에 걸쳐 해도 전액 취소되면 환수 합계가 정확히 결제 수수료와 같다
        (절사 오차가 쌓여 1원씩 남는 문제 방지)

예) 승인 12,000 / 취소 5,000 / 수수료율 150bp(1.5%)
    승인 수수료 180 - 환수 75 = 수수료 105, 순매출 7,000 → 지급액 6,895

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


def _refund_fee(pay_amount: int, bps: int, cum_before: int, cancel_amount: int) -> int:
    """이번 취소로 환수할 수수료 = 결제 수수료 중 '누적 취소 비율'만큼의 증분.
    누적 기준으로 절사하므로 마지막 취소에서 (결제 수수료 - 이미 환수한 합계)가 정확히 맞춰진다."""
    f = _fee(pay_amount, bps)
    # 부분 취소마다 따로 반올림하면 원 단위 오차가 누적된다. 누적 환급액의 전후 차이를 사용해 여러 번 취소해도 최종 합을 맞춘다.
    return f * (cum_before + cancel_amount) // pay_amount - f * cum_before // pay_amount


def _journal_lines(ma: str, net: int, fee: int) -> list[tuple[str, int, int]]:
    """정산 분개. 순매출 = 수수료 + 지급액 이므로 부호만 맞춰 같은 구조를 양/음 어느 쪽에도 쓴다.
      양수: 차변 가맹점 미지급금 / 대변 수수료수익·현금      (가맹점에 지급)
      음수: 대변 가맹점 미지급금 / 차변 수수료수익·현금      (가맹점에서 환수)"""
    payout = net - fee

    def side(acct: str, v: int) -> tuple[str, int, int]:
        return (acct, v, 0) if v >= 0 else (acct, 0, -v)   # 미지급금: 양수=차변

    def rev(acct: str, v: int) -> tuple[str, int, int]:
        return (acct, 0, v) if v >= 0 else (acct, -v, 0)   # 수익/현금: 양수=대변

    return [side(ma, net), rev(ledger.FEE_REVENUE, fee), rev(ledger.CASH, payout)]


def run_daily(db: Session, settle_date: date) -> list[Settlement]:
    """한국 날짜 settle_date 하루치 정산을 모든 가맹점에 대해 생성한다.
    - 이미 정산된 가맹점은 건너뜀 → 여러 번 실행해도 안전(멱등)
    - 오늘/미래 날짜는 거래가 아직 끝나지 않았으므로 거부
    """
    today_kst = (utcnow() + timedelta(hours=9)).date()
    # 정산 일자는 한국 날짜 기준이다. 아직 거래가 진행 중인 오늘이나 미래 일자는 마감하지 않는다.
    if settle_date >= today_kst:
        raise err("SETTLE_DATE_INVALID", "정산은 전일 이전 날짜만 가능합니다", 422)

    s, e = kst_day_window(settle_date)  # 한국 하루를 UTC 구간으로 변환

    # 가맹점별 승인 합계/건수/건별 수수료 합 → {가맹점ID: (합계, 건수, 수수료)}
    sales = {r[0]: (int(r[1]), r[2], int(r[3])) for r in db.execute(
        select(Payment.merchant_id, func.sum(Payment.amount), func.count(),
               func.sum(Payment.amount * Merchant.fee_bps // 10000))   # 정수 나눗셈 = 건별 절사
        .join(Merchant, Merchant.id == Payment.merchant_id)
        .where(Payment.approved_at >= s, Payment.approved_at < e).group_by(Payment.merchant_id))}
    # 가맹점별 취소 합계/건수/수수료 환수 합 (취소 테이블에는 가맹점 정보가 없어 Payment 와 조인한다)
    cancels: dict[int, tuple[int, int, int]] = {}
    for cid, pid, camt, mid, pamt, bps in db.execute(
            select(PaymentCancel.id, PaymentCancel.payment_id, PaymentCancel.amount, Payment.merchant_id,
                   Payment.amount, Merchant.fee_bps)
            .join(Payment, Payment.id == PaymentCancel.payment_id)
            .join(Merchant, Merchant.id == Payment.merchant_id)
            .where(PaymentCancel.canceled_at >= s, PaymentCancel.canceled_at < e).order_by(PaymentCancel.id)).all():
        # 같은 결제의 '이 취소 이전' 누적 취소액 (이전 날짜에 한 취소 포함)
        before = db.scalar(select(func.coalesce(func.sum(PaymentCancel.amount), 0))
                           .where(PaymentCancel.payment_id == pid, PaymentCancel.id < cid))
        a, c, f = cancels.get(mid, (0, 0, 0))
        cancels[mid] = (a + camt, c + 1, f + _refund_fee(pamt, bps, before, camt))

    out = []
    # 승인 또는 취소가 하나라도 있었던 가맹점만 순회
    # 승인 집합과 취소 집합의 합집합을 사용한다. 오늘 새 승인이 없고 이전 거래를 취소한 가맹점도 일 정산에 포함된다.
    for mid in sorted(set(sales) | set(cancels)):
        # 이미 이 날짜 정산이 있으면 건너뜀
        if db.scalar(select(Settlement.id).where(Settlement.merchant_id == mid, Settlement.settle_date == settle_date)):
            continue
        m = db.get(Merchant, mid)
        sa, sc, sf = sales.get(mid, (0, 0, 0))   # 승인 금액, 건수, 건별 수수료 합
        ca, cc, cf = cancels.get(mid, (0, 0, 0))  # 취소 금액, 건수, 수수료 환수 합
        net = sa - ca
        fee = sf - cf
        st = Settlement(merchant_id=mid, settle_date=settle_date, sales_count=sc, cancel_count=cc,
                        sales_amount=sa, cancel_amount=ca, net_amount=net, fee_amount=fee, payout_amount=net - fee)
        try:
            db.add(st)
            db.flush()  # 유니크 제약 위반(동시 실행으로 중복 생성)을 commit 전에 미리 감지

            # 장부 정리: 쌓여 있던 '가맹점 미지급금'을 없애고 → 수수료 수익 + 현금 지급으로 바꾼다.
            #   (순매출이 음수면 같은 분개가 반대 방향: 가맹점에서 환수)
            ma = ledger.merchant_acct(mid)
            lines = _journal_lines(ma, net, fee)
            ledger.post(db, "SETTLEMENT", f"{mid}:{settle_date}", lines)
            db.commit()
            out.append(st)
        # 정산 행과 대응 원장 분개는 같은 트랜잭션이다. 현재 가맹점 실패 시 둘 다 되돌리되 이미 커밋한 다른 가맹점은 건드리지 않는다.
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
