"""
[errors.py] 업무 오류(예외) 정의
=========================================================
결제 서버에서 "잔액 부족", "만료된 바코드" 같은 '예상 가능한 실패'가 생기면
ApiError 를 raise(발생)시킵니다. main.py 의 예외 처리기가 이를 잡아서
아래와 같은 일정한 JSON 형식으로 응답합니다.

    { "error": { "code": "INSUFFICIENT_BALANCE", "message": "잔액이 부족합니다" } }

- code    : 프로그램(POS/앱)이 분기 처리에 쓰는 고정 문자열
- message : 사람이 읽는 한글 설명
- status  : HTTP 상태코드 (401 인증, 403 권한, 404 없음, 409 충돌, 422 업무규칙 위반 ...)
"""


class ApiError(Exception):
    """API 응답으로 바로 변환되는 업무 예외."""

    def __init__(self, code: str, message: str, status: int = 400, headers: dict | None = None):
        self.code, self.message, self.status = code, message, status
        self.headers = headers or {}  # 예) 429 응답의 Retry-After
        super().__init__(f"{code}: {message}")


def err(code: str, message: str, status: int = 400, headers: dict | None = None) -> ApiError:
    """ApiError 를 짧게 만드는 도우미. 사용법: raise err("CODE", "설명", 422)"""
    return ApiError(code, message, status, headers)
