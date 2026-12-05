"""
[deps.py] 인증/인가 의존성 (FastAPI Depends)
=========================================================
FastAPI 의 '의존성 주입': API 함수 인자에 `Depends(함수)` 를 쓰면
본 로직이 실행되기 전에 그 함수가 먼저 실행되어 검사/준비를 해줍니다.
검사에 실패하면 예외가 발생해 본 로직은 아예 실행되지 않습니다.

여기에는 서로 다른 세 종류의 '출입증 검사'가 있습니다.
  current_member : 앱 사용자  → Authorization: Bearer <로그인 토큰>
  require_admin  : 운영자     → X-Admin-Key 헤더
  pos_auth       : POS 단말   → HMAC 서명 헤더 4종 (가장 엄격)
"""
import hmac
import time
from datetime import timedelta

from fastapi import Depends, Header, Request
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import config
from .db import get_db, utcnow
from .errors import err
from .models import Member, Merchant, RequestNonce, Store, Terminal
from .security import decode_token, sign_request, terminal_secret


def current_member(authorization: str = Header(default=""), db: Session = Depends(get_db)) -> Member:
    """'Authorization: Bearer xxx' 헤더의 토큰을 검증하고 로그인한 회원 객체를 돌려준다."""
    if not authorization.startswith("Bearer "):
        raise err("UNAUTHORIZED", "인증이 필요합니다", 401)
    m = db.get(Member, decode_token(authorization[7:]))  # "Bearer " 7글자 이후가 토큰
    if not m or m.status == "WITHDRAWN":
        raise err("UNAUTHORIZED", "유효하지 않은 회원입니다", 401)
    return m


def admin_keys() -> dict[str, str]:
    """ADMIN_API_KEY 환경변수를 {키: 운영자이름} 으로 해석한다.
    - 키 하나:                `abc123`                → 이름 'admin'
    - 운영자별 키(쉼표 구분): `kim=abc123,lee=def456`  → 감사로그에 누가 했는지 남는다
    - 키 교체(로테이션): 새 키를 추가해 둘 다 허용 → 모든 클라이언트가 옮겨 가면 옛 키 삭제."""
    out: dict[str, str] = {}
    for part in config.ADMIN_API_KEY.split(","):
        part = part.strip()
        if not part:
            continue
        name, key = part.split("=", 1) if "=" in part else ("admin", part)
        out[key] = name.strip() or "admin"
    return out


def require_admin(x_admin_key: str = Header(default="")) -> str:
    """운영자 API 키 확인 후 운영자 이름을 돌려준다(감사로그 행위자).
    compare_digest 는 비교 시간이 일정해 키를 추측하는 타이밍 공격을 막는다."""
    who = None
    for key, name in admin_keys().items():  # 일치해도 끝까지 돌아 비교 시간을 일정하게 유지
        if hmac.compare_digest(x_admin_key.encode(), key.encode()):
            who = name
    if who is None:
        raise err("FORBIDDEN", "운영자 권한이 필요합니다", 403)
    return who


class PosContext:
    """인증을 통과한 POS 요청이 '누구(단말/점포/가맹점)'인지 담아 API 함수에 전달하는 꾸러미."""

    def __init__(self, terminal: Terminal, store: Store, merchant: Merchant):
        self.terminal, self.store, self.merchant = terminal, store, merchant


async def pos_auth(request: Request, db: Session = Depends(get_db),
                   x_terminal_id: str = Header(default=""), x_timestamp: str = Header(default=""),
                   x_nonce: str = Header(default=""), x_signature: str = Header(default="")) -> PosContext:
    """POS 요청 인증 (5단계).

      1) 헤더 형식 확인
      2) 단말 조회 → 서버가 같은 방식으로 서명을 계산해 POS가 보낸 서명과 비교 (위·변조 방지)
      3) 요청 시각이 현재와 ±5분 이내인지 (오래된 요청 재사용 방지)
      4) 단말/점포/가맹점이 모두 정상(ACTIVE)인지
      5) Nonce(1회용 번호)가 처음 쓰이는 값인지 (같은 요청 재전송 방지)
    실패 시 어떤 단계에서 틀렸는지 구체적으로 알려주지 않는 메시지가 많은 이유: 공격자에게 단서 제공 금지.
    """
    # [1] 헤더 형식
    if not (x_terminal_id.isdigit() and x_timestamp.isdigit() and 8 <= len(x_nonce) <= 64 and x_signature):
        raise err("POS_AUTH_FAILED", "인증 헤더가 올바르지 않습니다", 401)
    t = db.get(Terminal, int(x_terminal_id))
    if not t:
        raise err("POS_AUTH_FAILED", "인증에 실패했습니다", 401)

    # [2] 서명 검증: 서버도 (단말키, 시각, nonce, 메서드, 경로, 본문)으로 서명을 만들어 비교한다.
    body = await request.body()  # 서명에 본문 해시가 포함되므로 원본 바이트가 필요
    expect = sign_request(terminal_secret(t.id, t.key_version), x_timestamp, x_nonce, request.method,
                          request.url.path, body)
    if not hmac.compare_digest(expect, x_signature):
        raise err("POS_AUTH_FAILED", "인증에 실패했습니다", 401)

    # [3] 시간창 (서명이 맞은 뒤에 검사해야 시각 정보로 서명 유무를 추측하지 못한다)
    if abs(time.time() - int(x_timestamp)) > config.POS_SIGNATURE_SKEW_SEC:
        raise err("POS_TIMESTAMP_EXPIRED", "요청 시각이 허용 범위를 벗어났습니다", 401)

    # [4] 단말·점포·가맹점 상태 (하나라도 중지면 승인 불가)
    store = db.get(Store, t.store_id)
    merchant = db.get(Merchant, store.merchant_id)
    if "ACTIVE" != t.status or store.status != "ACTIVE" or merchant.status != "ACTIVE":
        raise err("TERMINAL_INACTIVE", "중지된 단말/점포/가맹점입니다", 403)

    # [5] Nonce 기록: (단말ID, nonce)가 기본키라서 같은 값을 두 번 넣으면 IntegrityError → 재전송 거부
    try:
        db.add(RequestNonce(terminal_id=t.id, nonce=x_nonce))
        # 허용 시간창의 2배보다 오래된 nonce 는 이제 쓸 일이 없으니 청소(테이블이 무한히 커지지 않게)
        db.execute(delete(RequestNonce).where(
            RequestNonce.created_at < utcnow() - timedelta(seconds=2 * config.POS_SIGNATURE_SKEW_SEC)))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise err("POS_REPLAY", "이미 사용된 요청(Nonce)입니다", 401)

    return PosContext(t, store, merchant)
