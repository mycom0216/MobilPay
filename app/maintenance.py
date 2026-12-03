"""
[maintenance.py] 주기 정리 작업
=========================================================
테이블이 무한히 커지지 않게 쓸모없어진 행을 지운다. 서버가 켜져 있는 동안 일정 주기로 돌고,
`python -m app.cli cleanup` 으로 수동 실행도 가능하다. 여러 워커가 동시에 돌려도 안전하다(삭제는 멱등).

지우는 것
  - 바코드: 만료됐거나 폐기(REVOKED)된 지 보관시간(기본 24시간)이 지난 것.
    ※ 결제에 쓰인(USED) 바코드는 결제 기록이 참조하므로 지우지 않는다.
  - 요청 Nonce: 허용 시간창(±5분)의 2배보다 오래된 것(재전송 방지에 더는 필요 없음).
"""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete

from . import config
from .db import SessionLocal, utcnow
from .models import Barcode, RequestNonce
from .observability import event


def purge_barcodes(retention_hours: int | None = None) -> int:
    """만료/폐기 후 보관시간이 지난 바코드 삭제. 삭제 건수 반환."""
    hours = config.BARCODE_RETENTION_HOURS if retention_hours is None else retention_hours
    cutoff = utcnow() - timedelta(hours=hours)
    with SessionLocal() as db:
        # 사용되지 않은(ISSUED/REVOKED) 바코드 중 만료시각이 cutoff 보다 오래된 것
        r = db.execute(delete(Barcode).where(Barcode.status.in_(("ISSUED", "REVOKED")), Barcode.expires_at < cutoff))
        db.commit()
        return r.rowcount


def purge_nonces() -> int:
    """오래된 Nonce 삭제. 삭제 건수 반환."""
    cutoff = utcnow() - timedelta(seconds=2 * config.POS_SIGNATURE_SKEW_SEC)
    with SessionLocal() as db:
        r = db.execute(delete(RequestNonce).where(RequestNonce.created_at < cutoff))
        db.commit()
        return r.rowcount


def run_once() -> dict:
    """정리 작업 1회 실행. 결과(삭제 건수)를 로그로 남기고 반환."""
    out = {"barcodes": purge_barcodes(), "nonces": purge_nonces()}
    event("cleanup", **out)
    return out


async def loop(interval_sec: int) -> None:
    """서버 안에서 interval_sec 마다 run_once 를 실행. 한 번 실패해도 루프는 계속된다."""
    while True:
        await asyncio.sleep(interval_sec)
        try:
            await asyncio.to_thread(run_once)
        except Exception:  # noqa: BLE001
            logging.getLogger("mobilpay").error("cleanup failed", exc_info=True)
