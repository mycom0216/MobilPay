"""
[services/ledger.py] 복식부기 원장
=========================================================
회계의 '복식부기' 원칙을 코드로 옮긴 모듈입니다.

복식부기란?
  모든 돈의 이동을 "어디서(차변, Debit) 어디로(대변, Credit)" 두 줄 이상으로 기록하고,
  한 거래 안에서 차변 합계 = 대변 합계 가 되도록 강제하는 방식입니다.
  → 어디선가 돈이 사라지거나 생기면 합계가 안 맞아서 즉시 발견됩니다.

이 시스템의 계정(account)
  CASH            : 회사가 가진 현금(은행)
  WALLET:{id}     : 회원 지갑 잔액  (회사 입장에서 '돌려줘야 할 돈' = 부채/선수금)
  MERCHANT:{id}   : 가맹점에 줘야 할 돈 (미지급금)
  FEE_REVENUE     : 수수료 수익
  WITHDRAW_PAYABLE: 출금 신청 후 송금 완료 전의 '지급 예정금'
  PG_RECEIVABLE   : PG(카드) 충전 승인액 중 PG 정산 입금 전의 '받을 돈'

대표 분개 예시 (결제 12,000원)
  차변 WALLET:1     12,000   (회원에게 갚을 돈이 줄어듦)
  대변 MERCHANT:7   12,000   (가맹점에 줄 돈이 늘어남)
"""
import uuid

from sqlalchemy.orm import Session

from ..models import LedgerEntry

CASH = "CASH"
FEE_REVENUE = "FEE_REVENUE"
WITHDRAW_PAYABLE = "WITHDRAW_PAYABLE"  # 출금 신청 후 송금 전, 회원에게 줄 돈
PG_RECEIVABLE = "PG_RECEIVABLE"      # PG 가 승인한 충전금 중 아직 정산 입금되지 않은 받을 돈


def wallet_acct(wallet_id: int) -> str:
    """회원 지갑 계정명. 예) WALLET:3"""
    return f"WALLET:{wallet_id}"


def merchant_acct(merchant_id: int) -> str:
    """가맹점 미지급금 계정명. 예) MERCHANT:7"""
    return f"MERCHANT:{merchant_id}"


def post(db: Session, ref_type: str, ref_id: str, lines: list[tuple[str, int, int]]) -> str:
    """분개(거래 기록)를 저장한다.

    lines = [(계정, 차변금액, 대변금액), ...]
    - 차변 합 != 대변 합 이면 ValueError 로 거부 (장부가 틀어지는 것을 코드 수준에서 차단)
    - 같은 거래의 줄들은 같은 txn_id(UUID)로 묶는다.
    - 금액이 0인 줄은 저장하지 않는다.
    - 여기서는 commit 하지 않는다 → 호출한 쪽(결제/충전 등)의 트랜잭션에 함께 묶여
      '결제는 됐는데 장부는 없음' 같은 불일치가 생기지 않는다.
    """
    # 장부를 쓰기 전에 차변·대변의 합이 일치하는지 검사한다. 이 검사가 실패하면 호출자의 충전·결제 트랜잭션도 완료되지 않아야 한다.
    if sum(d for _, d, _ in lines) != sum(c for _, _, c in lines):
        raise ValueError("분개 차대 불일치")
    txn = str(uuid.uuid4())
    for acct, d, c in lines:
        if d or c:
            db.add(LedgerEntry(txn_id=txn, account=acct, debit=d, credit=c, ref_type=ref_type, ref_id=ref_id))
    return txn
