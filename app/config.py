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


def _bool(name: str, default: bool) -> bool:
    """환경변수를 true/false 로 읽는다(1, true, yes, on = 참)."""
    v = os.getenv(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    """환경변수를 정수로 읽는다. 없으면 기본값."""
    return int(os.getenv(name, default))


APP_VERSION = "1.1.0"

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

# ---- 출금(환불 송금) 정책 ----------------------------------------------------
WITHDRAW_MIN = _int("WITHDRAW_MIN", 1_000)                      # 1회 최소 출금액
WITHDRAW_DAILY_LIMIT = _int("WITHDRAW_DAILY_LIMIT", 1_000_000)  # 1일 출금 한도(거절 건 제외)

# ---- 실결제(PG) 연동 ---------------------------------------------------------
# 지갑 충전은 PG(결제대행사) 승인으로 이뤄진다. 현재 지원: toss(토스페이먼츠 결제 승인 API v1).
#   PG_PROVIDER=toss  TOSS_CLIENT_KEY=live_ck_...  TOSS_SECRET_KEY=live_sk_...
# 테스트 키(test_ck_/test_sk_)로는 실제 돈이 움직이지 않고, 라이브 키로는 실제 카드가 승인된다.
PG_PROVIDER = os.getenv("PG_PROVIDER", "none").strip().lower()    # none | toss
TOSS_CLIENT_KEY = os.getenv("TOSS_CLIENT_KEY", "")                # 브라우저/앱 SDK 용 공개 키
TOSS_SECRET_KEY = os.getenv("TOSS_SECRET_KEY", "")                # 서버 전용 비밀 키(승인·취소·조회)
TOSS_API_BASE = os.getenv("TOSS_API_BASE", "https://api.tosspayments.com")
TOSS_WEBHOOK_TOKEN = os.getenv("TOSS_WEBHOOK_TOKEN", "")          # 웹훅 URL 의 ?token= 값(선택, 심층 방어)
PG_TIMEOUT_SEC = _int("PG_TIMEOUT_SEC", 10)
if PG_PROVIDER not in ("none", "toss"):
    raise RuntimeError("PG_PROVIDER 는 none 또는 toss 여야 합니다")
if PG_PROVIDER == "toss" and ENV == "production" and not (TOSS_SECRET_KEY and TOSS_CLIENT_KEY):
    raise RuntimeError("TOSS_CLIENT_KEY / TOSS_SECRET_KEY 환경변수가 필요합니다 (production)")
CHARGE_MIN = _int("CHARGE_MIN", 1_000)                            # 1회 최소 충전액
CHARGE_MAX = _int("CHARGE_MAX", 500_000)                          # 1회 최대 충전액
# 운영자의 수기 입금 확정(/v1/admin/deposits): 운영에서는 기본 차단(실제 입금 근거 없이 잔액이 생기는 경로)
ALLOW_MANUAL_DEPOSIT = _bool("ALLOW_MANUAL_DEPOSIT", ENV != "production")

# ---- 운영 ------------------------------------------------------------------
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_JSON = _bool("LOG_JSON", True)                              # 운영 로그는 한 줄 JSON(수집 도구 친화)
TRUST_PROXY_HEADERS = _bool("TRUST_PROXY_HEADERS", False)       # 리버스 프록시 뒤에서만 X-Forwarded-For 신뢰
CLEANUP_INTERVAL_SEC = _int("CLEANUP_INTERVAL_SEC", 3600)       # 정리 작업 주기(0 이면 끔)
BARCODE_RETENTION_HOURS = _int("BARCODE_RETENTION_HOURS", 24)   # 만료/폐기 바코드 보관 시간

# ---- 속도 제한(무차별 대입·남용 방어) -----------------------------------------
RATE_LIMIT_ENABLED = _bool("RATE_LIMIT_ENABLED", True)
RATE_LOGIN_PER_MIN = _int("RATE_LOGIN_PER_MIN", 10)             # 같은 IP+아이디 조합, 분당
RATE_LOGIN_IP_PER_MIN = _int("RATE_LOGIN_IP_PER_MIN", 60)       # 같은 IP, 분당 (여러 아이디를 돌려 대입하는 공격 방어)
RATE_SIGNUP_PER_HOUR = _int("RATE_SIGNUP_PER_HOUR", 20)         # 같은 IP, 시간당
RATE_BARCODE_PER_MIN = _int("RATE_BARCODE_PER_MIN", 30)         # 같은 회원, 분당
RATE_WITHDRAW_PER_HOUR = _int("RATE_WITHDRAW_PER_HOUR", 10)     # 같은 회원, 시간당
RATE_CHARGE_PER_HOUR = _int("RATE_CHARGE_PER_HOUR", 30)         # 같은 회원, 시간당(주문 생성·승인 각각)
