"""
[cli.py] 운영 명령행 도구
=========================================================
사용법
  python -m app.cli seed                 가맹점 초기 데이터 적재 (세븐일레븐, GS25, CU ...)
  python -m app.cli terminal-secret 1    1번 단말의 서명키 출력 (POS 개발/점검용)
  python -m app.cli cleanup              만료 바코드·오래된 Nonce 정리 (서버가 주기 실행하지만 수동/크론용)
  python -m app.cli settle 2026-12-02    해당 한국 날짜(전일 이전)의 일 정산 실행 (크론 등록용, 멱등)

주의: seed 의 수수료율·사업자번호는 '예시값'이다. 실제 운영에서는 계약 정보로 교체해야 한다.
"""
import sys

from sqlalchemy import select

from . import config, maintenance
from .db import SessionLocal, engine
from .observability import setup_logging
from .models import Base, Merchant, Store, Terminal
from .security import terminal_secret

# (코드, 브랜드, 법인명, 업종, 사업자번호, 수수료율 bp)  150bp = 1.5%
MERCHANTS = [
    ("SEVEN11", "세븐일레븐", "코리아세븐", "CVS", "110-81-12345", 150),
    ("GS25", "GS25", "GS리테일", "CVS", "117-81-12345", 150),
    ("CU", "CU", "BGF리테일", "CVS", "202-81-12345", 150),
    ("EMART24", "이마트24", "이마트24", "CVS", "120-87-12345", 150),
    ("EMART", "이마트", "이마트", "MART", "104-81-12345", 180),
    ("STARBUCKS", "스타벅스", "스타벅스코리아", "CAFE", "201-81-12345", 200),
    ("OLIVEYOUNG", "올리브영", "CJ올리브영", "ETC", "809-81-12345", 200),
]


def seed():
    """가맹점마다 (가맹점 → 본점 1개 → 단말 1대)를 만든다. 이미 있으면 건너뛰므로 여러 번 실행해도 안전."""
    if config.ENV != "production":  # 운영 스키마는 Alembic 으로만 만든다(alembic upgrade head)
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        for code, brand, name, cat, biz, bps in MERCHANTS:
            m = db.scalar(select(Merchant).where(Merchant.code == code))
            if not m:
                m = Merchant(code=code, brand=brand, name=name, category=cat, biz_reg_no=biz, fee_bps=bps)
                db.add(m)
                db.flush()  # INSERT 를 먼저 보내 m.id 를 얻는다(아래 점포가 참조)
            if not db.scalar(select(Store).where(Store.merchant_id == m.id, Store.store_code == "0001")):
                s = Store(merchant_id=m.id, store_code="0001", name=f"{brand} 본점", address="")
                db.add(s)
                db.flush()
                db.add(Terminal(store_id=s.id, terminal_no="01"))
        db.commit()
        print("seeded:", [m.code for m in db.scalars(select(Merchant))])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "seed":
        seed()
    elif cmd == "terminal-secret" and len(sys.argv) == 3:
        with SessionLocal() as db:
            t = db.get(Terminal, int(sys.argv[2]))
            print(terminal_secret(t.id, t.key_version) if t else "terminal not found")
    elif cmd == "cleanup":
        setup_logging()
        print(maintenance.run_once())
    elif cmd == "settle" and len(sys.argv) == 3:
        from datetime import date

        from .services import settlement
        setup_logging()
        with SessionLocal() as db:
            rows = settlement.run_daily(db, date.fromisoformat(sys.argv[2]))
            print(f"settled {len(rows)} merchants:", [(r.merchant_id, r.net_amount, r.fee_amount) for r in rows])
    else:
        print(__doc__)
