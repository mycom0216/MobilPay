"""
[services/wallet.py] 지갑 충전(입금 확정)
=========================================================
은행/PG 로부터 "고객이 N원을 입금했다"는 통지를 받았을 때 지갑 잔액을 늘리는 로직입니다.

이 함수가 지키는 세 가지 원칙
  1) 멱등성(Idempotency): 같은 입금통지(ref_no)가 두 번 와도 한 번만 충전한다.
     → 네트워크 문제로 통지가 재전송되는 일은 흔하기 때문에 필수.
  2) 원자성(Atomicity): 잔액 증가 + 거래내역 + 장부 기록이 '전부 성공 또는 전부 취소'.
  3) 경합 안전: 동시에 여러 충전이 와도 보유 한도를 넘지 않는다(조건부 UPDATE).
"""
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..errors import err
from ..models import Member, Wallet, WalletTransaction
from . import ledger


def deposit(db: Session, wallet_id: int, amount: int, ref_no: str, source: str, cash_account: str = ledger.CASH,
            ref_type: str = "DEPOSIT") -> tuple[WalletTransaction, bool]:
    """입금 확정 처리. 반환값 = (거래내역, 이번에 새로 처리했는지 여부).
    cash_account: 차변 계정. 은행 입금은 CASH, PG 카드 승인은 PG_RECEIVABLE(PG 로부터 받을 돈)."""
    if amount <= 0:
        raise err("INVALID_AMOUNT", "금액은 1원 이상이어야 합니다")

    # [1단계] 이미 처리한 입금통지인지 확인 → 맞으면 새로 하지 않고 이전 결과를 그대로 돌려준다.
    dup = db.scalar(select(WalletTransaction).where(WalletTransaction.type == "CHARGE",
                                                    WalletTransaction.ref_no == ref_no))
    if dup:
        return dup, False

    w = db.get(Wallet, wallet_id)
    if not w:
        raise err("WALLET_NOT_FOUND", "지갑을 찾을 수 없습니다", 404)

    # 본인인증 여부에 따라 보유 한도가 다르다.
    m = db.get(Member, w.member_id)
    cap = config.MAX_BALANCE_VERIFIED if m.kyc_verified else config.MAX_BALANCE_UNVERIFIED

    try:
        # [2단계] '조건부 UPDATE' : 한도 검사와 잔액 증가를 SQL 한 문장으로 동시에 처리한다.
        #   UPDATE wallets SET balance = balance + :amt
        #    WHERE id = :id AND status = 'ACTIVE' AND balance + :amt <= :cap
        # '먼저 읽고(SELECT) → 파이썬에서 계산 → 저장' 방식은 동시에 두 요청이 오면
        # 둘 다 옛 잔액을 읽어 한도를 넘길 수 있다(경합). 한 문장으로 하면 DB가 순서대로 처리해 안전하다.
        r = db.execute(update(Wallet).where(Wallet.id == wallet_id, Wallet.status == "ACTIVE",
                                            Wallet.balance + amount <= cap)
                       .values(balance=Wallet.balance + amount))
        if r.rowcount != 1:  # 조건에 맞는 행이 없었다 = 한도 초과이거나 지갑 정지
            raise err("BALANCE_LIMIT_EXCEEDED", f"보유 한도({cap:,}원)를 초과하거나 지갑이 정지 상태입니다", 422)

        bal = db.scalar(select(Wallet.balance).where(Wallet.id == wallet_id))  # 증가 후 잔액 조회

        # [3단계] 회원에게 보이는 거래내역 + 회계용 장부(차변 현금 / 대변 회원지갑)
        tx = WalletTransaction(wallet_id=wallet_id, type="CHARGE", amount=amount, balance_after=bal,
                               ref_no=ref_no, description=f"충전({source})")
        db.add(tx)
        ledger.post(db, ref_type, ref_no, [(cash_account, amount, 0), (ledger.wallet_acct(wallet_id), 0, amount)])

        db.commit()  # 여기서 한꺼번에 확정. 위 어느 단계든 실패하면 아래 except 에서 전부 되돌린다.
        return tx, True

    except IntegrityError:
        # 1단계와 2단계 사이에 '똑같은 입금통지'가 동시에 들어온 경우:
        # 유니크 제약(type, ref_no)이 두 번째를 막아 여기로 온다 → 롤백 후 먼저 처리된 결과를 반환.
        db.rollback()
        return db.scalar(select(WalletTransaction).where(WalletTransaction.type == "CHARGE",
                                                         WalletTransaction.ref_no == ref_no)), False
    except Exception:
        db.rollback()  # 그 밖의 모든 오류: 변경 전부 취소 후 오류를 그대로 다시 던진다.
        raise
