"""
[services/withdrawals.py] 출금(지갑 잔액을 회원 계좌로 돌려받기)
=========================================================
선불 잔액은 회원 돈이므로 언제든 돌려받을 수 있어야 한다. 흐름은 3단계다.

  1) 신청 (회원, PIN 필요)  잔액 즉시 차감 → 출금 '지급 예정금'으로 옮김   [REQUESTED]
        차변 WALLET:{id}   / 대변 WITHDRAW_PAYABLE
  2-a) 송금 완료 (운영자)   은행 송금이 끝났음을 반영                      [COMPLETED]
        차변 WITHDRAW_PAYABLE / 대변 CASH
  2-b) 거절 (운영자)        송금 불가(계좌 오류 등) → 잔액 환원            [REJECTED]
        차변 WITHDRAW_PAYABLE / 대변 WALLET:{id}

설계 포인트
  - 신청 때 바로 차감하므로 '출금 신청 후 같은 돈으로 결제'하는 이중 사용이 불가능하다.
  - 상태 전이는 조건부 UPDATE(`WHERE status='REQUESTED'`) 한 문장 → 운영자 둘이 동시에 완료/거절을 눌러도 한쪽만 성공.
  - 앱이 만든 client_request_id 로 멱등: 응답을 못 받고 재전송해도 이중 출금되지 않는다.
  - 실계좌번호는 송금 처리에 꼭 필요하므로 '암호화'해 저장하고(MASTER_KEY 파생키), 완료/거절되는 즉시 삭제한다.
    평소 화면·API 에는 끝 4자리 마스킹만 나가며, 운영자가 원문을 볼 때는 감사로그가 남는다.
  - 본인인증(KYC) 완료 회원만 출금 가능. 1회 최소/1일 한도 적용(거절 건은 한도에서 제외).
"""
import re
import secrets
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..db import kst_day_window, utcnow
from ..errors import err
from ..models import Member, Wallet, WalletTransaction, Withdrawal
from ..security import decrypt_text, encrypt_text
from . import ledger, members


def _no() -> str:
    """출금번호: W + 시각(yyMMddHHmmss) + 무작위 6자리 16진수."""
    return f"W{utcnow():%y%m%d%H%M%S}{secrets.token_hex(3).upper()}"


def mask_account(account_no: str) -> str:
    """계좌번호 마스킹: 끝 4자리만 남긴다. 예) 110123456789 → ********6789"""
    return "*" * (len(account_no) - 4) + account_no[-4:]


def _same_request(w: Withdrawal, amount: int, bank_code: str, masked: str) -> bool:
    return w.amount == amount and w.bank_code == bank_code and w.account_masked == masked


def request_withdrawal(db: Session, member: Member, pin: str, amount: int, bank_code: str, account_no: str,
                       client_request_id: str) -> tuple[Withdrawal, bool]:
    """출금 신청. 반환 = (출금, 이번에 새로 만들었는지)."""
    if not re.fullmatch(r"\d{3}", bank_code):
        raise err("INVALID_BANK", "은행 코드는 3자리 숫자입니다", 422)
    if not re.fullmatch(r"\d{8,16}", account_no):
        raise err("INVALID_ACCOUNT", "계좌번호는 숫자 8~16자리입니다", 422)
    if amount < config.WITHDRAW_MIN:
        raise err("INVALID_AMOUNT", f"최소 출금액은 {config.WITHDRAW_MIN:,}원입니다", 422)

    members._check_lock(member)
    if member.status != "ACTIVE":
        raise err("MEMBER_INACTIVE", "이용할 수 없는 회원입니다", 403)
    wallet = db.scalar(select(Wallet).where(Wallet.member_id == member.id))
    masked = mask_account(account_no)

    # 멱등: 같은 요청 ID 가 이미 있으면 PIN 을 다시 묻지 않고 이전 결과를 돌려준다(내용이 다르면 409).
    dup = db.scalar(select(Withdrawal).where(Withdrawal.wallet_id == wallet.id,
                                             Withdrawal.client_request_id == client_request_id))
    if dup:
        if _same_request(dup, amount, bank_code, masked):
            return dup, False
        raise err("DUPLICATE_REQUEST", "동일 요청 ID 로 다른 내용의 출금이 이미 있습니다", 409)

    if not member.kyc_verified:
        raise err("KYC_REQUIRED", "출금은 본인인증 후 이용할 수 있습니다", 403)
    members.verify_pin(db, member, pin)  # 돈이 나가는 동작: PIN 필수(틀리면 횟수 누적·잠금)

    try:
        # 1일(KST) 출금 한도: 거절된 건은 제외하고 합산
        s, e = kst_day_window((utcnow() + timedelta(hours=9)).date())
        used = db.scalar(select(func.coalesce(func.sum(Withdrawal.amount), 0)).where(
            Withdrawal.wallet_id == wallet.id, Withdrawal.status != "REJECTED",
            Withdrawal.requested_at >= s, Withdrawal.requested_at < e))
        if used + amount > config.WITHDRAW_DAILY_LIMIT:
            raise err("DAILY_LIMIT_EXCEEDED", f"1일 출금한도({config.WITHDRAW_DAILY_LIMIT:,}원)를 초과합니다", 422)

        # 잔액 차감 - 조건부 UPDATE (정지 지갑이거나 잔액 부족이면 0행)
        r = db.execute(update(Wallet).where(Wallet.id == wallet.id, Wallet.status == "ACTIVE",
                                            Wallet.balance >= amount).values(balance=Wallet.balance - amount))
        if r.rowcount != 1:
            raise err("INSUFFICIENT_BALANCE", "잔액이 부족하거나 지갑이 정지 상태입니다", 422)
        bal = db.scalar(select(Wallet.balance).where(Wallet.id == wallet.id))

        w = Withdrawal(withdrawal_no=_no(), member_id=member.id, wallet_id=wallet.id, amount=amount,
                       bank_code=bank_code, account_masked=masked, client_request_id=client_request_id,
                       account_enc=encrypt_text(account_no))
        db.add(w)
        db.add(WalletTransaction(wallet_id=wallet.id, type="WITHDRAW", amount=amount, balance_after=bal,
                                 ref_no=w.withdrawal_no, description=f"출금신청 {bank_code} {masked}"))
        ledger.post(db, "WITHDRAW", w.withdrawal_no, [(ledger.wallet_acct(wallet.id), amount, 0),
                                                      (ledger.WITHDRAW_PAYABLE, 0, amount)])
        db.commit()
        return w, True
    except IntegrityError:  # 같은 요청 ID 가 동시에 두 번 들어온 경우 → 먼저 성공한 것을 반환
        db.rollback()
        dup = db.scalar(select(Withdrawal).where(Withdrawal.wallet_id == wallet.id,
                                                 Withdrawal.client_request_id == client_request_id))
        if dup and _same_request(dup, amount, bank_code, masked):
            return dup, False
        raise err("DUPLICATE_REQUEST", "동일 요청 ID 로 다른 내용의 출금이 이미 있습니다", 409)
    except Exception:
        db.rollback()
        raise


def _transition(db: Session, wd_id: int, to_status: str, reason: str = "") -> Withdrawal:
    """REQUESTED → to_status 로 '딱 한 번만' 바꾼다(조건부 UPDATE). 이미 처리됐으면 현재 상태를 돌려준다."""
    w = db.get(Withdrawal, wd_id)
    if not w:
        raise err("WITHDRAWAL_NOT_FOUND", "출금 내역이 없습니다", 404)
    if w.status == to_status:
        return w  # 멱등: 이미 같은 상태
    if w.status != "REQUESTED":
        raise err("INVALID_STATE", f"이미 {w.status} 처리된 출금입니다", 409)
    try:
        r = db.execute(update(Withdrawal).where(Withdrawal.id == wd_id, Withdrawal.status == "REQUESTED")
                       .values(status=to_status, reject_reason=reason[:100], processed_at=utcnow(),
                                account_enc=""))  # 처리 끝났으니 실계좌번호 삭제
        if r.rowcount != 1:  # 동시에 다른 운영자가 먼저 처리함
            db.rollback()
            db.expire_all()
            return _transition(db, wd_id, to_status, reason)

        if to_status == "COMPLETED":
            ledger.post(db, "WITHDRAW_DONE", w.withdrawal_no, [(ledger.WITHDRAW_PAYABLE, w.amount, 0),
                                                               (ledger.CASH, 0, w.amount)])
        else:  # REJECTED: 잔액 환원(보유한도 검사 없음 - 내 돈을 되돌려주는 것이므로 항상 성공해야 한다)
            db.execute(update(Wallet).where(Wallet.id == w.wallet_id).values(balance=Wallet.balance + w.amount))
            bal = db.scalar(select(Wallet.balance).where(Wallet.id == w.wallet_id))
            db.add(WalletTransaction(wallet_id=w.wallet_id, type="WD_REFUND", amount=w.amount, balance_after=bal,
                                     ref_no=w.withdrawal_no, description=f"출금거절 환원: {reason[:60]}"))
            ledger.post(db, "WITHDRAW_REJECT", w.withdrawal_no, [(ledger.WITHDRAW_PAYABLE, w.amount, 0),
                                                                 (ledger.wallet_acct(w.wallet_id), 0, w.amount)])
        db.commit()
        db.refresh(w)
        return w
    except Exception:
        db.rollback()
        raise


def complete(db: Session, wd_id: int) -> Withdrawal:
    """은행 송금 완료 반영."""
    return _transition(db, wd_id, "COMPLETED")


def reject(db: Session, wd_id: int, reason: str) -> Withdrawal:
    """송금 불가 → 거절하고 잔액 환원."""
    return _transition(db, wd_id, "REJECTED", reason or "운영자 거절")


def reveal_account(db: Session, wd_id: int) -> tuple[Withdrawal, str, str]:
    """송금 처리용 계좌 원문 조회(처리 대기 건만). 반환 = (출금, 계좌번호, 예금주 확인용 회원 실명).
    호출하는 쪽(관리자 API)이 반드시 감사로그를 남긴다."""
    w = db.get(Withdrawal, wd_id)
    if not w:
        raise err("WITHDRAWAL_NOT_FOUND", "출금 내역이 없습니다", 404)
    if w.status != "REQUESTED" or not w.account_enc:
        raise err("INVALID_STATE", "처리 대기 중인 출금만 계좌를 조회할 수 있습니다", 409)
    return w, decrypt_text(w.account_enc), db.get(Member, w.member_id).name
