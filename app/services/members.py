"""
[services/members.py] 회원 업무: 가입 / 로그인 / 결제 바코드 발급 / 감사로그
=========================================================
"""
import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..db import utcnow
from ..errors import err
from ..models import AuditLog, Barcode, Member, Wallet
from ..security import (create_token, hash_secret, new_barcode_value, barcode_hash, verify_secret)


def audit(db: Session, actor: str, action: str, target: str = "", detail: str = ""):
    """감사로그 한 줄 추가. (commit 은 호출한 쪽에서) 누가·언제·무엇을 했는지 나중에 추적하기 위함."""
    db.add(AuditLog(actor=actor, action=action, target=target, detail=detail[:500]))


def signup(db: Session, login_id: str, password: str, name: str, phone: str, pin: str) -> Member:
    """회원가입 + 지갑 자동 생성. 입력값 형식을 먼저 엄격히 검사한다."""
    if not re.fullmatch(r"[a-z0-9_]{4,40}", login_id):
        raise err("INVALID_LOGIN_ID", "아이디는 영소문자/숫자/_ 4~40자")
    if len(password) < 10:
        raise err("WEAK_PASSWORD", "비밀번호는 10자 이상이어야 합니다")
    # PIN 은 6자리 숫자이면서 '111111' 같은 반복, '123456' 같은 연속 숫자는 금지(추측하기 쉬움)
    if not re.fullmatch(r"\d{6}", pin) or len(set(pin)) == 1 or pin in ("123456", "654321"):
        raise err("WEAK_PIN", "결제 비밀번호는 단순하지 않은 6자리 숫자여야 합니다")
    if not re.fullmatch(r"01\d{8,9}", phone):
        raise err("INVALID_PHONE", "휴대전화번호 형식이 올바르지 않습니다")

    # 비밀번호/PIN 은 평문으로 저장하지 않고 해시로 저장한다.
    m = Member(login_id=login_id, password_hash=hash_secret(password), pin_hash=hash_secret(pin),
               name=name, phone=phone)
    m.wallet = Wallet()  # 가입과 동시에 지갑 생성(잔액 0원)
    db.add(m)
    try:
        db.commit()
    except IntegrityError:  # login_id 유니크 제약 위반 = 이미 있는 아이디
        db.rollback()
        raise err("DUPLICATE_LOGIN_ID", "이미 사용 중인 아이디입니다", 409)
    return m


def _check_lock(m: Member):
    """탈퇴/잠금 상태면 예외. 로그인과 바코드 발급에서 공통으로 사용."""
    if m.status == "WITHDRAWN":
        raise err("MEMBER_WITHDRAWN", "탈퇴한 회원입니다", 403)
    if m.locked_until and m.locked_until > utcnow():
        raise err("MEMBER_LOCKED", "계정이 잠겨 있습니다. 잠시 후 다시 시도하세요", 423)


def login(db: Session, login_id: str, password: str) -> str:
    """로그인 성공 시 액세스 토큰 반환. 연속 5회 실패하면 30분 잠금."""
    m = db.scalar(select(Member).where(Member.login_id == login_id))
    if not m:
        # 아이디가 없든 비밀번호가 틀리든 '같은 메시지' → 어떤 아이디가 존재하는지 알려주지 않는다.
        raise err("LOGIN_FAILED", "아이디 또는 비밀번호가 올바르지 않습니다", 401)
    _check_lock(m)
    if not verify_secret(password, m.password_hash):
        m.login_fail_count += 1
        if m.login_fail_count >= config.LOGIN_MAX_FAILS:
            m.locked_until = utcnow() + timedelta(minutes=config.LOCK_MINUTES)
            m.login_fail_count = 0
            audit(db, f"member:{m.id}", "LOGIN_LOCKED")
        db.commit()  # 실패 횟수도 반드시 저장(예외를 던지기 전에 commit)
        raise err("LOGIN_FAILED", "아이디 또는 비밀번호가 올바르지 않습니다", 401)
    m.login_fail_count = 0  # 성공하면 실패 횟수 초기화
    db.commit()
    return create_token(m.id)


def verify_pin(db: Session, member: Member, pin: str) -> None:
    """결제 PIN 확인. 틀리면 실패 횟수를 저장하고(5회면 30분 잠금) 401, 맞으면 횟수 초기화.
    바코드 발급과 출금처럼 '돈이 나가는' 모든 동작이 같은 규칙으로 PIN 을 확인한다."""
    if not verify_secret(pin, member.pin_hash):
        member.pin_fail_count += 1
        if member.pin_fail_count >= config.PIN_MAX_FAILS:  # 5회 틀리면 30분 잠금
            member.locked_until = utcnow() + timedelta(minutes=config.LOCK_MINUTES)
            member.pin_fail_count = 0
            audit(db, f"member:{member.id}", "PIN_LOCKED")
        db.commit()
        raise err("PIN_MISMATCH", "결제 비밀번호가 올바르지 않습니다", 401)
    member.pin_fail_count = 0


def issue_barcode(db: Session, member: Member, pin: str):
    """결제 PIN 을 확인한 뒤 1회용 바코드를 발급한다.
    - 반환: (Barcode 행, 바코드 원문). 원문은 이때 단 한 번만 알 수 있다(DB에는 해시만 저장).
    - 회원당 동시에 유효한 바코드는 1개: 새로 발급하면 이전 미사용 바코드는 즉시 폐기.
    """
    _check_lock(member)
    if member.status != "ACTIVE":
        raise err("MEMBER_INACTIVE", "이용할 수 없는 회원입니다", 403)

    verify_pin(db, member, pin)

    now = utcnow()
    # 이전에 발급됐지만 아직 쓰지 않은 바코드를 모두 폐기
    for old in db.scalars(select(Barcode).where(Barcode.member_id == member.id, Barcode.status == "ISSUED")):
        old.status = "REVOKED"

    value = new_barcode_value()  # 20자리 난수
    b = Barcode(member_id=member.id, token_hash=barcode_hash(value),  # 해시만 저장!
                expires_at=now + timedelta(seconds=config.BARCODE_TTL_SEC))
    db.add(b)
    db.commit()
    return b, value
