"""
[observability.py] 운영 관측성: 구조화 로그 + 요청 ID + 보안 헤더
=========================================================
- 모든 요청에 X-Request-ID 를 붙이고(들어온 값이 형식에 맞으면 유지) 응답 헤더로 돌려준다.
  장애 문의가 오면 이 ID 하나로 로그를 추적할 수 있다.
- 요청마다 한 줄 JSON 접근 로그: 메서드·경로·상태코드·소요시간(ms)·IP.
  (요청 본문/헤더/쿼리스트링은 남기지 않는다 → 바코드·서명·토큰이 로그로 새지 않게)
- 모든 응답에 기본 보안 헤더를 붙인다. API 응답은 캐시하지 않는다.
순수 ASGI 미들웨어로 만든 이유: 본문을 읽는 POS 인증(deps.pos_auth)과 충돌하지 않게 하려는 것.
"""
import contextvars
import json
import logging
import re
import sys
import time
import uuid
from datetime import datetime, timezone

from . import config

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
log = logging.getLogger("mobilpay")
_RID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")  # 외부에서 받은 ID 는 형식을 제한(로그 위·변조 방지)

SECURITY_HEADERS = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"referrer-policy": b"no-referrer",
    b"cache-control": b"no-store",
}


class JsonFormatter(logging.Formatter):
    """로그 한 줄 = JSON 한 개. 로그 수집기(ELK, CloudWatch 등)가 바로 파싱할 수 있다."""

    def format(self, record: logging.LogRecord) -> str:
        d = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "level": record.levelname,
             "logger": record.name, "msg": record.getMessage(), "request_id": request_id_var.get()}
        d.update(getattr(record, "extra_fields", {}))
        if record.exc_info:
            d["exc"] = self.formatException(record.exc_info)
        return json.dumps(d, ensure_ascii=False)


def setup_logging() -> None:
    """앱 로거 설정. 여러 번 불러도 핸들러가 중복되지 않는다."""
    if log.handlers:
        return
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFormatter() if config.LOG_JSON else logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(config.LOG_LEVEL.upper())
    log.propagate = False


def event(msg: str, level: int = logging.INFO, **fields) -> None:
    """업무 이벤트 로그(예: 정산 실행, 정리 작업). fields 는 JSON 필드로 들어간다."""
    log.log(level, msg, extra={"extra_fields": fields})


class ObservabilityMiddleware:
    """요청 ID 부여 + 접근 로그 + 보안 헤더. (ASGI 미들웨어)"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        incoming = headers.get(b"x-request-id", b"").decode("latin-1")
        rid = incoming if _RID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status = {"code": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                hdrs = list(message.get("headers", []))
                present = {k.lower() for k, _ in hdrs}
                hdrs.append((b"x-request-id", rid.encode()))
                hdrs += [(k, v) for k, v in SECURITY_HEADERS.items() if k not in present]
                message["headers"] = hdrs
            await send(message)

        started_response = {"v": False}

        async def tracking_send(message):
            if message["type"] == "http.response.start":
                started_response["v"] = True
            await send_wrapper(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as e:  # noqa: BLE001
            # 예상 못 한 오류: 스택은 로그에만 남기고, 응답에는 내부 정보 없이 추적용 요청 ID 만 알려준다.
            log.error("unhandled", exc_info=e)
            if started_response["v"]:
                raise  # 이미 응답을 보내기 시작했다면 되돌릴 수 없다
            body = json.dumps({"error": {"code": "INTERNAL_ERROR", "message": "서버 오류가 발생했습니다",
                                         "request_id": rid}}, ensure_ascii=False).encode()
            await tracking_send({"type": "http.response.start", "status": 500,
                                 "headers": [(b"content-type", b"application/json"),
                                             (b"content-length", str(len(body)).encode())]})
            await tracking_send({"type": "http.response.body", "body": body})
        finally:
            ms = round((time.perf_counter() - started) * 1000, 1)
            client = scope.get("client") or ("-", 0)
            event("http", method=scope["method"], path=scope["path"], status=status["code"], ms=ms, ip=client[0])
            request_id_var.reset(token)
