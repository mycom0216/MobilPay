"""
[routers/pg_api.py] PG 웹훅 수신
=========================================================
  POST /v1/webhooks/toss   토스페이먼츠 결제 상태 변경 통지(PAYMENT_STATUS_CHANGED 등)

보안: 웹훅 본문은 누구나 위조해 보낼 수 있으므로 '내용을 믿지 않는다'.
  - 본문에서는 paymentKey 만 꺼내 PG 조회 API(서버 비밀키로 호출)로 진짜 결제 상태를 확인한 뒤에만 반영한다.
  - 추가로 TOSS_WEBHOOK_TOKEN 이 설정돼 있으면 웹훅 URL 에 ?token=... 이 일치해야 받는다(스캔·남용 차단).
응답: 처리했거나 무시해도 되는 건 200. PG 조회 장애처럼 '다시 보내주면 처리할 수 있는' 건 503(PG 가 재전송).
"""
import hmac

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from .. import config
from ..db import get_db
from ..errors import err
from ..services import charges as charge_svc

router = APIRouter(prefix="/v1/webhooks")


@router.post("/toss")
async def toss_webhook(request: Request, token: str = "", db: Session = Depends(get_db)):
    if config.TOSS_WEBHOOK_TOKEN and not hmac.compare_digest(token, config.TOSS_WEBHOOK_TOKEN):
        raise err("FORBIDDEN", "허용되지 않은 요청입니다", 403)
    try:
        payload = await request.json()
    except ValueError:
        raise err("INVALID_REQUEST", "JSON 본문이 필요합니다", 400)
    if not isinstance(payload, dict):
        raise err("INVALID_REQUEST", "JSON 객체가 필요합니다", 400)
    result = charge_svc.handle_webhook(db, payload)
    return {"result": result}
