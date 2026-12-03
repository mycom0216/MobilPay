"""
[ratelimit.py] 속도 제한 (슬라이딩 윈도우)
=========================================================
로그인/가입/바코드 발급/출금 같은 민감 API 에 "짧은 시간에 너무 많이" 호출하는 것을 막는다.
계정 잠금(5회 실패 30분)과 별개의 방어선이다: 잠금은 '한 계정'을 지키고, 속도 제한은 '한 출처'를 막는다.

한계(솔직하게): 프로세스 메모리에 저장하므로 워커/서버가 여러 대면 각자 센다.
다중 인스턴스 운영에서는 Redis 같은 공유 저장소로 바꾸면 된다(hit() 한 곳만 교체).
"""
import threading
import time
from collections import deque

from fastapi import Request

from . import config
from .errors import err

_lock = threading.Lock()
_hits: dict[str, tuple[int, deque]] = {}  # 키 -> (윈도우 초, 호출 시각 목록)
_MAX_KEYS = 20_000                        # 키가 이만큼 쌓이면 오래된 키를 청소


def reset() -> None:
    """모든 카운터 초기화(테스트용)."""
    with _lock:
        _hits.clear()


def client_ip(request: Request) -> str:
    """호출자 IP. 리버스 프록시 뒤에서만 X-Forwarded-For 의 첫 값을 신뢰한다(헤더 위조 방지)."""
    if config.TRUST_PROXY_HEADERS:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def hit(key: str, limit: int, window_sec: int) -> None:
    """key 에 대해 최근 window_sec 초 동안 limit 회를 넘기면 429(Retry-After 포함)."""
    if not config.RATE_LIMIT_ENABLED or limit <= 0:
        return
    now = time.monotonic()
    with _lock:
        _, q = _hits.setdefault(key, (window_sec, deque()))
        while q and q[0] <= now - window_sec:
            q.popleft()
        if len(q) >= limit:
            retry = int(q[0] + window_sec - now) + 1
            raise err("RATE_LIMITED", "요청이 너무 많습니다. 잠시 후 다시 시도하세요", 429,
                      headers={"Retry-After": str(retry)})
        q.append(now)
        if len(_hits) > _MAX_KEYS:  # 메모리가 무한히 커지지 않게 만료된 키 제거
            for k in [k for k, (w, d) in _hits.items() if not d or d[-1] <= now - w]:
                del _hits[k]
