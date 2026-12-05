"""
[main.py] 애플리케이션 진입점
=========================================================
서버를 켤 때 가장 먼저 읽히는 파일입니다.   실행: uvicorn app.main:app --reload
  1) FastAPI 앱 생성 (Swagger 문서는 /docs 에 자동 생성)
  2) DB 스키마 준비 (개발: create_all / 운영: Alembic 마이그레이션)
  3) 오류 → JSON 응답 변환기 등록 (업무 오류·입력 오류·예상 못 한 오류)
  4) 미들웨어(요청 ID·접근 로그·보안 헤더), 라우터(회원/POS/운영자), 관리자 콘솔 연결
  5) 백그라운드 정리 작업(만료 바코드 등) 시작
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text

from . import config, maintenance
from .db import engine
from .errors import ApiError
from .models import Base
from .observability import ObservabilityMiddleware, event, setup_logging
from .routers import admin_api, member_api, pg_api, pos_api

setup_logging()

# 개발/테스트에서는 없는 테이블을 바로 만든다. 운영(production)에서는 스키마를 Alembic 으로만 바꾼다:
#   alembic upgrade head   (docker-compose 의 migrate 단계가 실행)
if config.ENV != "production":
    Base.metadata.create_all(engine)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """서버 시작/종료 훅: 시작하면 정리 작업 루프를 띄우고, 종료하면 멈춘다."""
    task = None
    if config.CLEANUP_INTERVAL_SEC > 0:
        task = asyncio.create_task(maintenance.loop(config.CLEANUP_INTERVAL_SEC))
    event("startup", version=config.APP_VERSION, env=config.ENV)
    yield
    if task:
        task.cancel()
    event("shutdown")


app = FastAPI(title="MobilPay 결제 플랫폼", version=config.APP_VERSION, lifespan=lifespan)
app.add_middleware(ObservabilityMiddleware)


@app.exception_handler(ApiError)
async def api_error(_: Request, e: ApiError):
    """서비스에서 raise err(...) 한 업무 오류를 { "error": {code, message} } 형식으로 응답."""
    return JSONResponse(status_code=e.status, headers=e.headers,
                        content={"error": {"code": e.code, "message": e.message}})


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, e: RequestValidationError):
    """요청 형식 오류(필수값 누락, 타입 불일치 등)도 같은 오류 형식으로 통일한다.
    상세 원인은 응답에 싣지 않는다(내부 구조 노출 방지)."""
    return JSONResponse(status_code=422, content={"error": {"code": "VALIDATION_ERROR",
                                                            "message": "요청 값이 올바르지 않습니다"}})


@app.get("/healthz", tags=["ops"])
def healthz():
    """생존 점검(liveness): 프로세스가 떠 있는지만 본다. 쿠버네티스/로드밸런서가 호출."""
    return {"status": "ok", "version": config.APP_VERSION}


@app.get("/readyz", tags=["ops"])
def readyz():
    """준비 점검(readiness): DB 에 실제로 질의할 수 있는지 확인. 실패하면 503 → 트래픽에서 제외."""
    try:
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    return {"status": "ready"}


CONSOLE = Path(__file__).parent / "static" / "console.html"


@app.get("/console", include_in_schema=False)
def console():
    """운영자 웹 콘솔(단일 HTML). 화면 자체는 공개돼도 안전하다: 모든 데이터는 관리자 키가 있어야 받아온다."""
    return FileResponse(CONSOLE, media_type="text/html", headers={
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'"})


CHECKOUT = Path(__file__).parent / "static" / "checkout.html"


@app.get("/checkout", include_in_schema=False)
def checkout():
    """충전 결제 페이지(앱 WebView/브라우저용). 토스 결제창 SDK 만 외부 스크립트로 허용한다."""
    return FileResponse(CHECKOUT, media_type="text/html", headers={
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline' https://js.tosspayments.com; "
                                   "frame-src https://*.tosspayments.com; connect-src 'self' https://*.tosspayments.com; "
                                   "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:"})


# 라우터 연결: 각 파일의 엔드포인트가 앱에 등록된다.
app.include_router(member_api.router)  # 앱(회원)
app.include_router(pos_api.router)     # POS 단말
app.include_router(admin_api.router)   # 운영자
app.include_router(pg_api.router)      # PG 웹훅
