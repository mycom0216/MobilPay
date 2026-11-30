"""
[scripts/demo_settlement.py] 일 정산 시연 (개발용 SQLite DB 대상)
=========================================================
정산은 '전일 이전' 거래만 대상이라, 방금 만든 데모 거래를 하루 전으로 옮겨 '하루가 지난 상황'을 재현한 뒤
실제 정산 API 를 호출한다.  사전 조건: 서버 실행 중 + scripts/demo_flow.py 실행 완료.
주의: payments / payment_cancels 의 시각을 직접 수정하므로 개발용 DB 에서만 사용할 것.
"""
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
db = sqlite3.connect(Path(__file__).resolve().parents[1] / "mobilpay.db", timeout=30)
db.execute("update payments set approved_at = datetime(approved_at, '-1 day')")
db.execute("update payment_cancels set canceled_at = datetime(canceled_at, '-1 day')")
db.commit()

kst_yesterday = (datetime.now(timezone.utc) + timedelta(hours=9) - timedelta(days=1)).date().isoformat()
H = {"X-Admin-Key": config.ADMIN_API_KEY}
c = httpx.Client(base_url=BASE)
print("정산 실행:", c.post("/v1/admin/settlements/run", headers=H, params={"settle_date": kst_yesterday}).json())
print("재실행(멱등):", c.post("/v1/admin/settlements/run", headers=H, params={"settle_date": kst_yesterday}).json())
print("목록:", c.get("/v1/admin/settlements", headers=H).json())
print("원장 합계(차변,대변):", db.execute("select sum(debit), sum(credit) from ledger_entries").fetchone())
