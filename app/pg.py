"""
[pg.py] PG(결제대행사) 클라이언트 - 토스페이먼츠 결제 API v1
=========================================================
서버가 PG 와 직접 통신하는 유일한 모듈이다. 비밀 키는 서버에만 있고 앱/브라우저에는 가지 않는다.

  confirm  결제 승인   POST /v1/payments/confirm          (결제창 인증 후 '서버가' 승인해야 돈이 움직인다)
  get      결제 조회   GET  /v1/payments/{paymentKey}     (웹훅·장애 복구 때 '진짜 상태'를 PG 에서 직접 확인)
  cancel   결제 취소   POST /v1/payments/{paymentKey}/cancel

실패를 두 종류로 구분하는 것이 핵심이다.
  - 확정 실패(definitive=True): PG 가 응답했고 "거절/잘못된 요청"이다 → 돈이 움직이지 않았다고 확신할 수 있다.
  - 불확실(definitive=False): 시간 초과·연결 오류·5xx → 승인됐는지 모른다.
    이때 주문을 실패로 확정하면 '돈은 빠졌는데 충전 안 됨'이 생기므로, 상태를 보존하고 조회/웹훅으로 확정한다.
"""
import base64
from dataclasses import dataclass

import httpx

from . import config
from .errors import err


@dataclass
class PgError(Exception):
    code: str
    message: str
    definitive: bool          # True: PG 가 명확히 거절함 / False: 결과를 알 수 없음
    http_status: int = 0

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class TossClient:
    def __init__(self, secret_key: str, base_url: str, timeout: float, transport: httpx.BaseTransport | None = None):
        self._auth = "Basic " + base64.b64encode(f"{secret_key}:".encode()).decode()  # 비밀키 + ':' 를 Basic 인증으로
        self._base, self._timeout, self._transport = base_url.rstrip("/"), timeout, transport

    def _call(self, method: str, path: str, body: dict | None = None, idem: str | None = None) -> dict:
        headers = {"Authorization": self._auth, "Content-Type": "application/json"}
        if idem:
            headers["Idempotency-Key"] = idem  # 같은 키의 재요청은 PG 가 같은 결과를 돌려준다(이중 승인/취소 방지)
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as c:
                r = c.request(method, self._base + path, json=body, headers=headers)
        except httpx.HTTPError as e:  # 시간 초과·연결 실패: 승인됐는지 알 수 없다
            raise PgError("PG_NETWORK", f"PG 통신 오류({type(e).__name__})", False) from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code == 200:
            return data
        code = str(data.get("code") or f"HTTP_{r.status_code}")
        msg = str(data.get("message") or "PG 오류")[:200]
        # 4xx 는 PG 가 요청을 명확히 거절한 것. 단, 인증 문제(키 오류)·과호출은 우리 쪽 설정/상황 문제라 '불확실'로 취급.
        definitive = 400 <= r.status_code < 500 and r.status_code not in (401, 403, 429)
        raise PgError(code, msg, definitive, r.status_code)

    def confirm(self, payment_key: str, order_id: str, amount: int) -> dict:
        return self._call("POST", "/v1/payments/confirm",
                          {"paymentKey": payment_key, "orderId": order_id, "amount": amount}, idem=f"confirm-{order_id}")

    def get(self, payment_key: str) -> dict:
        return self._call("GET", f"/v1/payments/{payment_key}")

    def cancel(self, payment_key: str, reason: str, idem: str) -> dict:
        return self._call("POST", f"/v1/payments/{payment_key}/cancel", {"cancelReason": reason[:200]}, idem=idem)


def enabled() -> bool:
    return config.PG_PROVIDER == "toss" and bool(config.TOSS_SECRET_KEY)


def get_client() -> TossClient:
    """설정된 PG 클라이언트. 미설정이면 503. (테스트는 이 함수를 대체해 가짜 PG 를 끼운다)"""
    if not enabled():
        raise err("PG_DISABLED", "결제(PG) 연동이 설정되지 않았습니다", 503)
    return TossClient(config.TOSS_SECRET_KEY, config.TOSS_API_BASE, config.PG_TIMEOUT_SEC)
