"""
[tests/conftest.py] 테스트 공통 준비물 (pytest 가 테스트 실행 전에 자동으로 읽는 파일)
=========================================================
- 기본값: 임시 폴더에 테스트 전용 SQLite DB 를 만들어 '진짜 DB 파일'을 건드리지 않는다.
  (DATABASE_URL 환경변수를 주면 PostgreSQL 등 다른 DB 로도 같은 테스트를 돌릴 수 있다)
  (환경변수는 app 을 import 하기 '전에' 설정해야 config 가 읽는다 → 순서 중요)
- Pos 클래스: 실제 POS 단말처럼 HMAC 서명 헤더를 붙여 요청하는 시뮬레이터.
  서버의 인증 규약(서명·시각·nonce)을 그대로 따르므로 보안 로직까지 함께 검증된다.
- make_member / make_pos / deposit / new_barcode: 시나리오를 짧게 쓰기 위한 도우미.
"""
import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp()
# 기본은 임시 SQLite. CI 의 PostgreSQL 잡처럼 DATABASE_URL 이 미리 지정돼 있으면 그 DB 를 쓴다.
# (지정한 DB 는 비어 있어야 한다: 테스트가 고정 아이디로 가입하므로 재실행 시 중복 오류가 난다)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/test.db")
os.environ["ADMIN_API_KEY"] = "test-admin-key"
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")    # 테스트는 한 IP 로 수십 번 로그인하므로 기본은 끔(전용 테스트에서 켬)
os.environ.setdefault("CLEANUP_INTERVAL_SEC", "0")  # 백그라운드 정리 루프는 테스트에서 돌리지 않는다
os.environ.setdefault("LOG_LEVEL", "WARNING")       # 접근 로그가 테스트 출력에 쏟아지지 않게
os.environ.setdefault("PG_PROVIDER", "toss")        # PG 연동은 가짜 토스 서버(tests/test_pg_charge.py)로 검증한다
os.environ.setdefault("TOSS_CLIENT_KEY", "test_ck_dummy")
os.environ.setdefault("TOSS_SECRET_KEY", "test_sk_dummy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json  # noqa: E402
import secrets  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.security import sign_request  # noqa: E402

ADMIN = {"X-Admin-Key": "test-admin-key"}


@pytest.fixture(scope="session")
def client():
    return TestClient(app)


class Pos:
    """POS 단말 시뮬레이터: 실제 단말과 동일한 서명 규약으로 호출한다."""

    def __init__(self, client, terminal_id, secret):
        self.c, self.tid, self.secret = client, terminal_id, secret

    def call(self, method, path, payload=None, ts=None, nonce=None, secret=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        ts = str(ts or int(time.time()))
        nonce = nonce or secrets.token_hex(8)
        sig = sign_request(secret or self.secret, ts, nonce, method, path, body)
        h = {"X-Terminal-Id": str(self.tid), "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sig,
             "Content-Type": "application/json"}
        return self.c.request(method, path, content=body, headers=h)


def make_member(client, login, pin="482910", kyc=True):
    r = client.post("/v1/auth/signup", json={"login_id": login, "password": "Passw0rd!Long", "name": "홍길동",
                                             "phone": "01012345678", "pin": pin})
    assert r.status_code == 201, r.text
    mid, wid = r.json()["member_id"], r.json()["wallet_id"]
    if kyc:
        assert client.post(f"/v1/admin/members/{mid}/kyc", headers=ADMIN).status_code == 200
    tok = client.post("/v1/auth/login", json={"login_id": login, "password": "Passw0rd!Long"}).json()["access_token"]
    return {"id": mid, "wallet": wid, "h": {"Authorization": f"Bearer {tok}"}, "pin": pin}


def make_pos(client, code, fee_bps=150, biz="123-45-67890"):
    mid = client.post("/v1/admin/merchants", headers=ADMIN, json={
        "code": code, "brand": "세븐일레븐", "name": "코리아세븐", "category": "CVS",
        "biz_reg_no": biz, "fee_bps": fee_bps}).json()["merchant_id"]
    sid = client.post(f"/v1/admin/merchants/{mid}/stores", headers=ADMIN,
                      json={"store_code": "0001", "name": "강남점"}).json()["store_id"]
    t = client.post(f"/v1/admin/stores/{sid}/terminals", headers=ADMIN, params={"terminal_no": "01"}).json()
    return mid, Pos(client, t["terminal_id"], t["secret"])


def deposit(client, wallet, amount, ref):
    return client.post("/v1/admin/deposits", headers=ADMIN, json={"wallet_id": wallet, "amount": amount, "ref_no": ref})


def new_barcode(client, m):
    r = client.post("/v1/me/barcodes", headers=m["h"], json={"pin": m["pin"]})
    assert r.status_code == 201, r.text
    return r.json()
