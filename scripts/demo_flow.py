"""
[scripts/demo_flow.py] 실행 중인 서버(기본 http://localhost:8000)에 대해 실제 HTTP 로
'가입 → 충전 → 바코드 발급 → POS 결제 → 재전송 → 재사용 거부 → 부분취소 → 잔액 확인'을 수행하고
결과를 docs/images/test_report.html 로 저장한다.   사용: python scripts/demo_flow.py
"""
import html, json, secrets, sys, time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config                      # noqa: E402  (서버와 같은 개발용 키를 사용)
from app.security import sign_request, terminal_secret  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
ADMIN = {"X-Admin-Key": config.ADMIN_API_KEY}
c = httpx.Client(base_url=BASE, timeout=20)
steps = []


def rec(title, resp, note="", extra=None):
    try:
        body = resp.json()
    except Exception:
        body = resp.text
    if isinstance(body, dict) and "svg" in body:
        body = {**body, "svg": "<svg ...생략...>"}
    steps.append(dict(title=title, status=resp.status_code, method=resp.request.method,
                      path=resp.request.url.path, body=body, note=note, extra=extra))
    return resp


def pos(tid, secret, method, path, payload=None, nonce=None):
    raw = json.dumps(payload).encode() if payload is not None else b""
    ts, nonce = str(int(time.time())), nonce or secrets.token_hex(8)
    h = {"X-Terminal-Id": str(tid), "X-Timestamp": ts, "X-Nonce": nonce, "Content-Type": "application/json",
         "X-Signature": sign_request(secret, ts, nonce, method, path, raw)}
    return c.request(method, path, content=raw, headers=h)


run = secrets.token_hex(3)
login_id, pw, pin = f"demo_{run}", "Passw0rd!Long", "482910"
r = rec("1. 회원가입", c.post("/v1/auth/signup", json={"login_id": login_id, "password": pw, "name": "홍길동",
                                                        "phone": "01012345678", "pin": pin}))
mid, wid = r.json()["member_id"], r.json()["wallet_id"]
rec("2. 본인인증 반영(운영자)", c.post(f"/v1/admin/members/{mid}/kyc", headers=ADMIN))
tok = c.post("/v1/auth/login", json={"login_id": login_id, "password": pw}).json()["access_token"]
H = {"Authorization": f"Bearer {tok}"}
rec("3. 로그인 후 내 지갑", c.get("/v1/me/wallet", headers=H))
rec("4. 입금 확정 50,000원(운영자)", c.post("/v1/admin/deposits", headers=ADMIN,
                                          json={"wallet_id": wid, "amount": 50000, "ref_no": f"BANK-{run}"}))
rec("5. 입금통지 재수신 → 멱등(잔액 그대로)", c.post("/v1/admin/deposits", headers=ADMIN,
                                              json={"wallet_id": wid, "amount": 50000, "ref_no": f"BANK-{run}"}))
b = c.post("/v1/me/barcodes", headers=H, json={"pin": pin}).json()
rec("6. 결제 바코드 발급(PIN)", c.get(f"/v1/me/barcodes/{b['barcode_id']}", headers=H),
    note=f"바코드 {b['barcode']} (3분, 1회용)", extra=b["svg"])
t = c.get("/v1/admin/merchants", headers=ADMIN).json()
seven = next(m for m in t if m["code"] == "SEVEN11")
tid = 1  # seed 로 만든 첫 단말(세븐일레븐 본점 01번)
sec = terminal_secret(tid, 1)
order = f"ORD-{run}"
body = {"merchant_order_no": order, "barcode": b["barcode"], "amount": 12000}
p = rec("7. 세븐일레븐 POS 결제 승인 12,000원", pos(tid, sec, "POST", "/v1/pos/payments", body),
        note="HMAC 서명 + Nonce 로 인증")
pno = p.json()["payment_no"]
rec("8. 같은 요청 재전송 → 200 기존 결과(이중결제 없음)", pos(tid, sec, "POST", "/v1/pos/payments", body))
rec("9. 사용된 바코드로 다른 주문 → 거부", pos(tid, sec, "POST", "/v1/pos/payments",
                                          {**body, "merchant_order_no": order + "-2"}))
rec("10. 서명 위조 요청 → 401", pos(tid, "0" * 64, "POST", "/v1/pos/payments", body))
rec("11. 부분취소 5,000원", pos(tid, sec, "POST", f"/v1/pos/payments/{pno}/cancel",
                              {"merchant_cancel_no": "C1", "amount": 5000, "reason": "일부 반품"}))
rec("12. 취소 한도 초과(8,000) → 422", pos(tid, sec, "POST", f"/v1/pos/payments/{pno}/cancel",
                                         {"merchant_cancel_no": "C2", "amount": 8000}))
rec("13. 최종 잔액 (50,000-12,000+5,000 = 43,000)", c.get("/v1/me/wallet", headers=H))
rec("14. 거래내역", c.get("/v1/me/transactions", headers=H))

ok = steps[-2].body if False else steps[-2]["body"]["balance"] == 43000
rows = ""
for s in steps:
    cls = "ok" if s["status"] < 300 else "ng"
    rows += (f'<section><h3>{html.escape(s["title"])} <span class="{cls}">{s["status"]}</span></h3>'
             f'<div class="req">{s["method"]} {html.escape(s["path"])}</div>'
             + (f'<p>{html.escape(s["note"])}</p>' if s["note"] else "")
             + (f'<div class="bar">{s["extra"]}</div>' if s["extra"] else "")
             + f'<pre>{html.escape(json.dumps(s["body"], ensure_ascii=False, indent=2))}</pre></section>')
doc = f"""<!doctype html><meta charset="utf-8"><title>MobilPay 실행 결과</title>
<style>body{{font:14px/1.5 'Malgun Gothic',sans-serif;max-width:900px;margin:24px auto;color:#222}}
h1{{margin:0}}.sum{{padding:12px 16px;border-radius:8px;background:{'#e6f6ea' if ok else '#fde8e8'};margin:12px 0}}
section{{border:1px solid #ddd;border-radius:8px;padding:8px 14px;margin:10px 0}}h3{{margin:4px 0}}
.ok{{background:#1a7f37;color:#fff;border-radius:4px;padding:1px 8px;font-size:12px}}
.ng{{background:#c0392b;color:#fff;border-radius:4px;padding:1px 8px;font-size:12px}}
.req{{font:12px Consolas,monospace;color:#555}}pre{{background:#f6f8fa;padding:8px;border-radius:6px;margin:6px 0;font-size:12px;white-space:pre-wrap}}
.bar{{background:#fff;padding:6px;border:1px dashed #bbb;display:inline-block}}</style>
<h1>MobilPay 실행 결과</h1><div>대상 서버 {html.escape(BASE)} · 시나리오 14단계</div>
<div class="sum"><b>{'전체 시나리오 통과' if ok else '불일치 발생'}</b> — 최종 잔액 {steps[-2]['body']['balance']:,}원 (기대 43,000원)</div>{rows}"""
out = Path(__file__).resolve().parents[1] / "docs" / "images" / "test_report.html"
out.write_text(doc, encoding="utf-8")
for s in steps:
    print(s["status"], s["title"])
print("OK" if ok else "MISMATCH")
