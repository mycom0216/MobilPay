"""
[main.py] 애플리케이션 진입점
=========================================================
서버를 켤 때 가장 먼저 읽히는 파일입니다.   실행: uvicorn app.main:app --reload
  1) FastAPI 앱 생성 (Swagger 문서는 /docs 에 자동 생성)
  2) DB 테이블 생성
  3) 오류 → JSON 응답 변환기 등록
  4) 라우터(회원/POS/운영자) 연결
"""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .db import engine
from .errors import ApiError
from .models import Base
from .routers import admin_api, member_api, pos_api

app = FastAPI(title="MobilPay 결제 플랫폼", version="1.0.0")

# 없는 테이블만 생성한다(있는 테이블은 건드리지 않음). 운영에서는 Alembic 같은
# '마이그레이션 도구'로 스키마 변경 이력을 관리하는 것이 안전하다.
Base.metadata.create_all(engine)


@app.exception_handler(ApiError)
async def api_error(_: Request, e: ApiError):
    """서비스에서 raise err(...) 한 업무 오류를 { "error": {code, message} } 형식으로 응답."""
    return JSONResponse(status_code=e.status, content={"error": {"code": e.code, "message": e.message}})


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, e: RequestValidationError):
    """요청 형식 오류(필수값 누락, 타입 불일치 등)도 같은 오류 형식으로 통일한다.
    상세 원인은 응답에 싣지 않는다(내부 구조 노출 방지)."""
    return JSONResponse(status_code=422, content={"error": {"code": "VALIDATION_ERROR",
                                                            "message": "요청 값이 올바르지 않습니다"}})


@app.get("/healthz")
def healthz():
    """상태 점검용. 로드밸런서/모니터링이 서버가 살아있는지 확인할 때 호출한다."""
    return {"status": "ok"}


# 라우터 연결: 각 파일의 엔드포인트가 앱에 등록된다.
app.include_router(member_api.router)  # 앱(회원)
app.include_router(pos_api.router)     # POS 단말
app.include_router(admin_api.router)   # 운영자
