"""
[db.py] 데이터베이스 연결과 시간 도우미
=========================================================
- engine       : DB와의 연결 통로(커넥션 풀). 프로그램 전체에서 1개만 만든다.
- SessionLocal : 요청 하나당 '세션(작업 단위)'을 만드는 공장. 세션 = 트랜잭션 단위.
- get_db()     : FastAPI 의존성. 요청 시작 시 세션을 열고, 끝나면 반드시 닫는다.

시간 규칙(중요):
  DB에는 항상 "UTC 기준, 시간대 정보 없는(naive) datetime" 으로 저장한다.
  사람이 보는 날짜(정산일 등)는 한국시간(KST = UTC+9)으로 변환해서 계산한다.
  → 서버가 어느 나라에 있든 같은 결과가 나오게 하기 위함.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from . import config

_is_sqlite = config.DATABASE_URL.startswith("sqlite")

engine = create_engine(
    config.DATABASE_URL,
    # SQLite 전용 옵션: 여러 스레드에서 쓰는 것을 허용하고, 잠겨 있으면 최대 30초 기다린다.
    connect_args={"check_same_thread": False, "timeout": 30} if _is_sqlite else {},
    # PostgreSQL 등: 오래 놀던 연결이 끊겼는지 사용 전에 확인
    pool_pre_ping=not _is_sqlite,
)

if _is_sqlite:
    # SQLite 는 기본값이 느슨해서, 연결할 때마다 안전 설정을 켜준다.
    @event.listens_for(engine, "connect")
    def _pragma(conn, _):
        cur = conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")   # 외래키(FK) 제약을 실제로 검사
        cur.execute("PRAGMA journal_mode=WAL")  # 읽기/쓰기 동시성 향상
        cur.close()

# expire_on_commit=False : commit 뒤에도 객체 값을 그대로 읽을 수 있게(응답 만들 때 편함)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

# 한국 표준시(UTC+9)
KST = timezone(timedelta(hours=9))


def utcnow() -> datetime:
    """현재 시각(UTC, naive). DB 저장/비교는 항상 이 함수를 쓴다."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def kst_day_window(d) -> tuple[datetime, datetime]:
    """한국 날짜 d 의 하루 구간 [시작, 끝) 을 UTC 로 환산해 돌려준다.
    예) 2026-11-30(KST) → 2026-11-29 15:00:00 ~ 2026-11-30 15:00:00 (UTC)
    정산·일 한도 계산이 '한국 기준 하루'가 되도록 하는 핵심 함수.
    """
    start = datetime(d.year, d.month, d.day) - timedelta(hours=9)
    return start, start + timedelta(days=1)


def get_db():
    """FastAPI 의존성: 요청마다 세션을 열고, 응답 후 finally 에서 반드시 닫는다."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
