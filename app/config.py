"""
[config.py] 환경설정 모음
=========================================================
이 파일은 "시스템 전체에서 쓰는 설정값"을 한곳에 모아둔 곳입니다.
 - 비밀키(JWT/MASTER/PEPPER/ADMIN)는 코드에 직접 쓰지 않고 '환경변수'로 받습니다.
   (코드에 비밀번호를 박아두면 GitHub 등에 올라가는 순간 유출되기 때문)
 - 한도(결제 한도, 보유 한도)와 바코드 유효시간 같은 '업무 정책 숫자'도 여기서 바꿉니다.

공부 포인트: 12-Factor App 원칙 → "설정은 환경변수로 분리한다"
"""
import os

# 실행 환경. "production"(운영)이면 아래 비밀키가 없을 때 서버가 아예 시작되지 않게 막는다.
ENV = os.getenv("MOBILPAY_ENV", "development")

# 개발 편의를 위한 임시 비밀값. 운영에서는 절대 쓰이면 안 되므로 _secret()에서 차단한다.
_DEV_DEFAULT = "dev-only-insecure-secret-change-me"


def _secret(name: str) -> str:
    """환경변수 name 을 읽어 반환한다.
    - 값이 있으면 그대로 사용
    - 값이 없는데 운영(production)이면 → 즉시 오류로 서버 시작 거부 (안전장치)
    - 값이 없는데 개발이면 → 개발용 임시값 사용
    """
    v = os.getenv(name)
    if v:
        return v
    if ENV == "production":
        raise RuntimeError(f"{name} 환경변수가 필요합니다 (production)")
    return _DEV_DEFAULT + ":" + name


# ---- 데이터베이스 -----------------------------------------------------------
# 기본은 파일형 SQLite(개발용). 운영에서는 예) postgresql+psycopg://user:pw@host/db
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./mobilpay.db")

# ---- 비밀키 4종 (용도가 다르므로 반드시 서로 다른 값을 쓴다) ------------------
JWT_SECRET = _secret("JWT_SECRET")              # 회원 로그인 토큰(JWT) 서명용
MASTER_KEY = _secret("MASTER_KEY")              # POS 단말별 서명키를 '파생'시키는 마스터 키
BARCODE_PEPPER = _secret("BARCODE_PEPPER")      # 바코드를 해시할 때 섞는 비밀값(페퍼)
ADMIN_API_KEY = _secret("ADMIN_API_KEY")        # 운영자 API 호출용 키

# ---- 시간/보안 정책 ---------------------------------------------------------
ACCESS_TOKEN_TTL_SEC = 3600          # 로그인 토큰 유효시간: 1시간
BARCODE_TTL_SEC = 180                # 결제 바코드 유효시간: 3분 (짧을수록 캡처 도용 위험↓)
POS_SIGNATURE_SKEW_SEC = 300         # POS 요청 시각 허용 오차: ±5분 (재전송 공격 방어)
LOGIN_MAX_FAILS = 5                  # 로그인 연속 실패 허용 횟수 → 초과 시 잠금
PIN_MAX_FAILS = 5                    # 결제 PIN 연속 실패 허용 횟수 → 초과 시 잠금
LOCK_MINUTES = 30                    # 잠금 지속 시간(분)

# ---- 금액 한도 정책 (선불전자지급수단 한도를 기본값으로 반영, 정책에 맞게 조정) --
MAX_BALANCE_UNVERIFIED = 500_000     # 본인인증 전 지갑에 보관 가능한 최대 잔액
MAX_BALANCE_VERIFIED = 2_000_000     # 본인인증 후 최대 잔액
PER_TXN_LIMIT = 500_000              # 1회 결제 한도
DAILY_PAY_LIMIT = 1_000_000          # 1일 결제 한도(취소분은 제외하고 계산)
