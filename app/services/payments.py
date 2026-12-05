"""
[services/payments.py] 결제 승인 / 결제 취소  ← 이 시스템의 심장
=========================================================
POS가 "이 바코드로 12,000원 결제해줘"라고 요청했을 때 실제로 돈을 움직이는 코드입니다.

반드시 이해해야 할 세 가지 개념
 (1) 트랜잭션: 여러 DB 변경을 '전부 성공 or 전부 취소'로 묶는 것.
     승인 과정(바코드 소비 → 잔액 차감 → 결제기록 → 장부)이 한 묶음이라
     중간에 실패하면 바코드 소비까지 원상복구된다.
 (2) 조건부 UPDATE: "읽고 → 계산하고 → 쓰기"가 아니라, 조건을 SQL 한 문장에 넣어
     DB가 동시 요청을 줄 세워 처리하게 한다. 동시에 결제해도 잔액이 음수가 될 수 없다.
 (3) 멱등성: 같은 요청을 여러 번 보내도 결과가 한 번 처리한 것과 같다.
     POS가 응답을 못 받아 재전송해도 이중 결제가 일어나지 않는다.
"""
import secrets
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..db import kst_day_window, utcnow
from ..errors import err
from ..models import Barcode, Member, Merchant, Payment, PaymentCancel, Store, Terminal, Wallet, WalletTransaction
from ..security import barcode_hash
from . import ledger


def _no(prefix: str) -> str:
    """결제번호/취소번호 생성: 접두문자 + 시각(yyMMddHHmmss) + 무작위 6자리 16진수. 예) P261130101010AB12CD"""
    return f"{prefix}{utcnow():%y%m%d%H%M%S}{secrets.token_hex(3).upper()}"


def _existing(db: Session, merchant_id: int, order_no: str) -> Payment | None:
    """같은 가맹점이 같은 주문번호로 이미 결제를 만든 적이 있는지 조회."""
    return db.scalar(select(Payment).where(Payment.merchant_id == merchant_id,
                                           Payment.merchant_order_no == order_no))


def _replay_or_conflict(db: Session, p: Payment, bhash: str, amount: int) -> Payment:
    """이미 있는 결제와 '이번 요청'을 비교한다.
    - 바코드·금액이 같다  → 재전송으로 보고 기존 결과를 그대로 반환(멱등)
    - 하나라도 다르다     → 같은 주문번호로 다른 결제를 시도한 것이므로 409 거부
    """
    b = db.get(Barcode, p.barcode_id)
    # 가맹점의 같은 주문 번호라도 입력 내용까지 같아야 재시도다. 다르면 두 요청을 같은 승인으로 처리하지 않는다.
    if b.token_hash == bhash and p.amount == amount:
        return p
    raise err("DUPLICATE_ORDER_NO", "동일 주문번호로 다른 내용의 결제가 이미 존재합니다", 409)


def approve(db: Session, terminal: Terminal, store: Store, merchant: Merchant,
            order_no: str, barcode_value: str, amount: int) -> tuple[Payment, bool]:
    """바코드 결제 승인.  반환 = (결제, 이번에 새로 승인했는지).

    처리 순서(모두 한 트랜잭션):
      0. 금액 형식/1회 한도 확인
      1. 같은 주문번호가 이미 있으면 멱등 처리 후 종료
      2. 바코드 찾기 → 3. 바코드 1회용 소비(조건부 UPDATE)
      4. 회원/지갑 상태 확인 → 5. 일 한도 확인
      6. 잔액 차감(조건부 UPDATE)
      7. 결제·거래내역·장부 기록 → 8. commit
    어느 단계에서든 예외가 나면 rollback 되어 3번에서 소비한 바코드도 되살아난다.
    """
    # [0] 1원 이상 ~ 1회 한도(50만원) 이하만 허용
    if amount <= 0 or amount > config.PER_TXN_LIMIT:
        raise err("INVALID_AMOUNT", f"1회 결제한도는 {config.PER_TXN_LIMIT:,}원입니다", 422)

    bhash = barcode_hash(barcode_value)  # 들어온 바코드를 같은 방식으로 해시해 DB 값과 비교

    # [1] 멱등 처리: 이미 처리된 주문번호라면 새로 만들지 않는다.
    dup = _existing(db, merchant.id, order_no)
    if dup:
        return _replay_or_conflict(db, dup, bhash, amount), False

    try:
        now = utcnow()

        # [2] 바코드 조회 (해시로 찾는다 - 원문은 DB에 없다)
        b = db.scalar(select(Barcode).where(Barcode.token_hash == bhash))
        if not b:
            raise err("BARCODE_INVALID", "유효하지 않은 바코드입니다", 422)

        # [3] 바코드 1회용 소비 - 이중 결제 방지의 핵심!
        #   UPDATE barcodes SET status='USED' WHERE id=? AND status='ISSUED' AND expires_at > 지금
        #   두 POS가 같은 바코드를 동시에 긁어도 DB가 UPDATE 를 한 줄씩 처리하므로
        #   첫 번째만 rowcount=1, 두 번째는 이미 USED 라 rowcount=0 → 거부된다.
        r = db.execute(update(Barcode).where(Barcode.id == b.id, Barcode.status == "ISSUED",
                                             Barcode.expires_at > now).values(status="USED", used_at=now))
        if r.rowcount != 1:
            raise err("BARCODE_EXPIRED_OR_USED", "만료되었거나 이미 사용된 바코드입니다", 422)

        # [4] 회원·지갑 상태 확인
        member = db.get(Member, b.member_id)
        if member.status != "ACTIVE":
            raise err("MEMBER_INACTIVE", "이용할 수 없는 회원입니다", 403)
        wallet = db.scalar(select(Wallet).where(Wallet.member_id == member.id))
        if wallet.status != "ACTIVE":
            raise err("WALLET_SUSPENDED", "정지된 지갑입니다", 403)

        # [5] 일 결제 한도: '한국 시간 기준 오늘' 구간의 (승인액 - 취소액) 합계 + 이번 금액
        s, e = kst_day_window((now + timedelta(hours=9)).date())  # UTC → KST 날짜
        used = db.scalar(select(func.coalesce(func.sum(Payment.amount - Payment.canceled_amount), 0))
                         .where(Payment.wallet_id == wallet.id, Payment.approved_at >= s, Payment.approved_at < e))
        if used + amount > config.DAILY_PAY_LIMIT:
            raise err("DAILY_LIMIT_EXCEEDED", f"일 결제한도({config.DAILY_PAY_LIMIT:,}원)를 초과합니다", 422)

        # [6] 잔액 차감 - 조건부 UPDATE (balance >= amount 일 때만 차감, 아니면 0행 → 잔액 부족)
        # 조회와 차감 사이에 다른 요청이 들어올 수 있다. UPDATE 자체에 잔액 조건을 걸고 갱신 행 수를 확인해 음수 잔액을 방어한다.
        r = db.execute(update(Wallet).where(Wallet.id == wallet.id, Wallet.balance >= amount)
                       .values(balance=Wallet.balance - amount))
        if r.rowcount != 1:
            raise err("INSUFFICIENT_BALANCE", "잔액이 부족합니다", 422)
        bal = db.scalar(select(Wallet.balance).where(Wallet.id == wallet.id))  # 차감 후 잔액

        # [7] 결제 기록 + 회원용 거래내역 + 회계 장부
        p = Payment(payment_no=_no("P"), member_id=member.id, wallet_id=wallet.id, merchant_id=merchant.id,
                    store_id=store.id, terminal_id=terminal.id, barcode_id=b.id, merchant_order_no=order_no,
                    amount=amount, approved_at=now)
        db.add(p)
        db.add(WalletTransaction(wallet_id=wallet.id, type="PAY", amount=amount, balance_after=bal,
                                 ref_no=p.payment_no, description=f"{merchant.brand} {store.name}"))
        # 장부: 회원 지갑(부채)이 줄고(차변) 가맹점 미지급금이 늘어난다(대변)
        ledger.post(db, "PAYMENT", p.payment_no, [(ledger.wallet_acct(wallet.id), amount, 0),
                                                  (ledger.merchant_acct(merchant.id), 0, amount)])

        # [8] 모든 변경을 한꺼번에 확정
        db.commit()
        return p, True

    except IntegrityError:
        # 같은 주문번호로 '동시에' 두 요청이 들어와 [1]을 둘 다 통과한 경우:
        # DB 유니크 제약(가맹점+주문번호)이 두 번째 INSERT 를 막아 여기로 온다.
        # → 롤백하고, 먼저 성공한 결제를 찾아 멱등 응답한다.
        db.rollback()
        dup = _existing(db, merchant.id, order_no)
        if dup:
            return _replay_or_conflict(db, dup, bhash, amount), False
        raise
    except Exception:
        db.rollback()  # 모든 실패는 전체 되돌리기 (바코드 소비, 잔액 차감 모두 원상복구)
        raise


def cancel(db: Session, merchant: Merchant, payment_no: str, merchant_cancel_no: str,
           amount: int | None, reason: str) -> tuple[PaymentCancel, Payment, bool]:
    """결제 취소(전체/부분). amount=None 이면 '남은 금액 전부' 취소.  반환 = (취소, 결제, 신규여부).

    - 부분취소를 여러 번 할 수 있고, 누적 취소액은 승인액을 넘을 수 없다.
    - 취소된 금액은 회원 지갑으로 돌려준다(환원).
    - merchant_cancel_no 가 멱등키: 같은 취소번호로 다시 요청하면 이전 결과를 돌려준다.
    """
    # 내 가맹점의 결제만 취소 가능 (다른 가맹점 결제번호를 넣으면 '없음' 처리 → 존재 여부도 숨김)
    p = db.scalar(select(Payment).where(Payment.payment_no == payment_no, Payment.merchant_id == merchant.id))
    if not p:
        raise err("PAYMENT_NOT_FOUND", "결제내역을 찾을 수 없습니다", 404)

    # 이미 처리한 취소번호면 멱등 응답
    dup = db.scalar(select(PaymentCancel).where(PaymentCancel.payment_id == p.id,
                                                PaymentCancel.merchant_cancel_no == merchant_cancel_no))
    if dup:
        if amount is not None and dup.amount != amount:
            raise err("DUPLICATE_CANCEL_NO", "동일 취소번호로 다른 금액의 취소가 존재합니다", 409)
        return dup, p, False

    if amount is None:
        amount = p.amount - p.canceled_amount  # 남은 전액
    if amount <= 0:
        raise err("NOTHING_TO_CANCEL", "취소 가능한 금액이 없습니다", 422)

    try:
        # 조건부 UPDATE: (승인액 - 이미 취소한 금액) >= 이번 취소액 일 때만 누적 취소액을 늘린다.
        # 동시에 두 취소가 들어와도 합계가 승인액을 초과할 수 없다.
        r = db.execute(update(Payment).where(Payment.id == p.id, Payment.amount - Payment.canceled_amount >= amount)
                       .values(canceled_amount=Payment.canceled_amount + amount))
        if r.rowcount != 1:
            raise err("CANCEL_AMOUNT_EXCEEDED", "취소 가능 금액을 초과했습니다", 422)

        db.refresh(p)  # UPDATE 로 바뀐 최신 값을 다시 읽어온다
        # 누적 취소액이 승인 원금과 같아졌을 때만 완전 취소다. 그전에는 아직 취소 가능한 금액이 남아 있다.
        p.status = "CANCELED" if p.canceled_amount == p.amount else "PARTIAL_CANCELED"

        # 취소금을 회원 지갑에 환원
        db.execute(update(Wallet).where(Wallet.id == p.wallet_id).values(balance=Wallet.balance + amount))
        bal = db.scalar(select(Wallet.balance).where(Wallet.id == p.wallet_id))

        c = PaymentCancel(cancel_no=_no("C"), payment_id=p.id, merchant_cancel_no=merchant_cancel_no,
                          amount=amount, reason=reason[:100])
        db.add(c)
        db.add(WalletTransaction(wallet_id=p.wallet_id, type="REFUND", amount=amount, balance_after=bal,
                                 ref_no=c.cancel_no, description=f"결제취소 {p.payment_no}"))
        # 장부: 결제의 정반대 분개 (가맹점 미지급금 감소 / 회원 지갑 증가)
        ledger.post(db, "CANCEL", c.cancel_no, [(ledger.merchant_acct(merchant.id), amount, 0),
                                                (ledger.wallet_acct(p.wallet_id), 0, amount)])
        db.commit()
        return c, p, True

    except IntegrityError:  # 같은 취소번호가 동시에 들어온 경우 → 먼저 성공한 취소를 반환
        db.rollback()
        dup = db.scalar(select(PaymentCancel).where(PaymentCancel.payment_id == p.id,
                                                    PaymentCancel.merchant_cancel_no == merchant_cancel_no))
        if dup:
            return dup, db.get(Payment, p.id), False
        raise
    except Exception:
        db.rollback()
        raise
