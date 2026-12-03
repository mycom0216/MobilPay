"""
[security.py] 보안 도구 모음 (표준 라이브러리만 사용)
=========================================================
다섯 가지 보안 기능이 들어 있습니다.

 1) 비밀번호/PIN 해시   : scrypt  → DB가 털려도 원문 복구가 사실상 불가능
 2) 로그인 토큰(JWT)    : HS256   → 앱이 API를 호출할 때 "나 로그인했어요" 증명
 3) 바코드 생성/해시    : 난수 + HMAC → 바코드 원문은 DB에 저장하지 않음
 4) POS 단말 비밀키     : 마스터키에서 '계산'으로 만들어냄 → DB에 키 저장 안 함
 5) POS 요청 서명       : HMAC-SHA256 → 요청이 위조/변조되지 않았음을 증명

용어:
 - 해시(hash)  : 한 방향 변환. 원문 → 해시는 쉽지만 해시 → 원문은 거의 불가능.
 - HMAC        : 비밀키를 섞은 해시. 키를 아는 사람만 같은 값을 만들 수 있다.
 - salt        : 해시 전에 섞는 무작위 값. 같은 비밀번호라도 결과가 달라지게 함.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

from . import config
from .errors import err


# =============================================================================
# 1) 비밀번호 / PIN 해시 (scrypt)
# =============================================================================
def hash_secret(plain: str) -> str:
    """평문(비밀번호/PIN)을 'scrypt$salt$해시' 문자열로 바꿔 저장용으로 만든다."""
    salt = secrets.token_bytes(16)  # 암호학적으로 안전한 무작위 16바이트
    # n=2**14 : 계산 비용(클수록 무차별 대입이 느려짐), r/p : 메모리·병렬 파라미터
    h = hashlib.scrypt(plain.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def verify_secret(plain: str, stored: str) -> bool:
    """입력값이 저장된 해시와 일치하는지 검사. 형식이 깨졌으면 False."""
    try:
        _, s, h = stored.split("$")
        calc = hashlib.scrypt(plain.encode(), salt=base64.b64decode(s), n=2 ** 14, r=8, p=1, dklen=32)
        # compare_digest: 문자열 비교 시간이 일정 → '타이밍 공격' 방어
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


# =============================================================================
# 2) 회원 액세스 토큰 (JWT, HS256)
#    구조: 헤더.페이로드.서명  (각각 base64url 인코딩)
# =============================================================================
def _b64(b: bytes) -> str:
    """바이트 → URL 안전 base64 문자열 (끝의 '=' 패딩 제거)."""
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    """_b64 의 반대. 제거했던 '=' 패딩을 다시 붙여 복원한다."""
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def create_token(member_id: int) -> str:
    """회원 ID를 담은 1시간짜리 토큰을 만든다. (sub=주체, iat=발급시각, exp=만료시각)"""
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    now = int(time.time())
    body = _b64(json.dumps({"sub": str(member_id), "iat": now, "exp": now + config.ACCESS_TOKEN_TTL_SEC}).encode())
    # 서명 = HMAC(비밀키, "헤더.페이로드") → 내용을 바꾸면 서명이 달라져 들통남
    sig = _b64(hmac.new(config.JWT_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def decode_token(token: str) -> int:
    """토큰을 검증하고 회원 ID를 반환. 서명 불일치/알고리즘 불일치/만료면 401."""
    try:
        head, body, sig = token.split(".")
        calc = _b64(hmac.new(config.JWT_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(calc, sig):
            raise ValueError  # 서명 위조
        # alg 를 HS256 으로 고정 검사 ("alg: none" 공격 방어)
        if json.loads(_unb64(head)).get("alg") != "HS256":
            raise ValueError
        payload = json.loads(_unb64(body))
        if payload["exp"] < time.time():
            raise ValueError  # 만료
        return int(payload["sub"])
    except Exception:
        # 어떤 이유로 실패했든 같은 메시지 → 공격자에게 단서를 주지 않는다
        raise err("UNAUTHORIZED", "유효하지 않거나 만료된 토큰입니다", 401)


# =============================================================================
# 3) 결제 바코드
# =============================================================================
BARCODE_PREFIX = "88"  # 결제 바코드임을 나타내는 앞 두 자리(스캐너가 종류를 구분하는 용도)


def new_barcode_value() -> str:
    """20자리 숫자 바코드 = '88' + 무작위 18자리.
    회원 정보가 전혀 들어있지 않은 순수 난수라서 바코드만 봐서는 누구 것인지 알 수 없다.
    """
    return BARCODE_PREFIX + str(secrets.randbelow(10 ** 18)).zfill(18)


def barcode_hash(value: str) -> str:
    """바코드 원문 → HMAC 해시. DB에는 이 해시만 저장하고, 결제 때 들어온 값을 같은 방식으로 해시해 비교한다."""
    return hmac.new(config.BARCODE_PEPPER.encode(), value.encode(), hashlib.sha256).hexdigest()


# =============================================================================
# 4) POS 단말 비밀키 (파생키)
# =============================================================================
def terminal_secret(terminal_id: int, key_version: int) -> str:
    """단말 ID와 키 버전으로부터 비밀키를 '계산'해 낸다.
    - DB에 키를 저장하지 않으므로 DB가 유출돼도 단말키는 안전.
    - 키가 유출되면 key_version 을 올리는 것만으로 이전 키가 즉시 무효화된다.
    """
    return hmac.new(config.MASTER_KEY.encode(), f"terminal:{terminal_id}:{key_version}".encode(),
                    hashlib.sha256).hexdigest()


# =============================================================================
# 5) POS 요청 서명
# =============================================================================
def sign_request(secret: str, ts: str, nonce: str, method: str, path: str, body: bytes) -> str:
    """서명 대상 문자열 = '시각.논스.메서드.경로.본문해시'
    - 시각(ts)  : 오래된 요청 재사용 방지
    - 논스(nonce): 같은 요청 재전송 방지 (한 번 쓴 값은 다시 못 씀)
    - 메서드/경로: 다른 API로 서명을 갖다 붙이는 공격 방지
    - 본문 해시 : 금액·바코드 등 내용 변조 방지
    POS(보내는 쪽)와 서버(받는 쪽)가 같은 함수로 계산해 비교한다.
    """
    msg = f"{ts}.{nonce}.{method.upper()}.{path}.{hashlib.sha256(body).hexdigest()}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


# =============================================================================
# 6) 민감정보 암호화 (출금 실계좌번호)
# =============================================================================
def _fernet() -> Fernet:
    """MASTER_KEY 에서 계좌 암호화 전용 키를 파생한다(Fernet = AES + HMAC 인증 암호화, 변조 시 복호화 실패)."""
    k = hmac.new(config.MASTER_KEY.encode(), b"account-encryption", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(k))


def encrypt_text(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt_text(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise err("DECRYPT_FAILED", "저장된 값을 복호화할 수 없습니다", 500)
