# MobilPay

[![CI](https://github.com/mycom0216/MobilPay/actions/workflows/ci.yml/badge.svg)](https://github.com/mycom0216/MobilPay/actions/workflows/ci.yml)

모바일 바코드 선불 결제 플랫폼 (회원 지갑 · 1회용 결제 바코드 · 가맹점 POS 승인/취소 · 일 정산 · 출금 · 복식부기 원장 · 운영자 콘솔).

## 빠른 시작

### 로컬 개발 (SQLite)
```powershell
pip install -r requirements-dev.txt
python -m pytest -q
python -m app.cli seed
uvicorn app.main:app --reload     # Swagger: http://localhost:8000/docs  ·  운영 콘솔: http://localhost:8000/console
```

### 운영과 같은 구성 (Docker + PostgreSQL)
```powershell
Copy-Item .env.example .env       # 비밀키 4종·DB 비밀번호를 채운다 (생성: python -c "import secrets; print(secrets.token_hex(32))")
docker compose up --build         # db → migrate(alembic upgrade head) → api 순서로 기동
docker compose run --rm api python -m app.cli seed
```
API 이미지는 비루트 계정으로 실행되고 `/healthz` 헬스체크를 내장합니다. 스키마는 운영에서 Alembic 으로만 바뀝니다(`MOBILPAY_ENV=production` 이면 `create_all` 을 하지 않음).

## 기능 한눈에 보기
| 영역 | 내용 |
|---|---|
| 회원 | 가입(PIN·비밀번호 scrypt), 로그인(5회 실패 30분 잠금), 본인인증 시 한도 상향 |
| 지갑 | **카드 충전(토스페이먼츠 실결제: 주문 생성→결제창→서버 승인·금액 대조→웹훅 확정→환불)**, 거래내역(커서 페이징), **출금**(신청 즉시 차감, 계좌 암호화 보관 → 송금완료/거절 시 환원) |
| 결제 | 1회용 20자리 Code128 바코드(3분, 해시만 저장), POS HMAC 서명 승인·부분취소·조회, 멱등, 동시 이중결제 불가 |
| 정산 | KST 일 정산, 건별 수수료 − 취소분 비례 환수, 정산 후 취소는 음수 정산, 지급완료 처리 |
| 회계 | 복식부기 원장(충전·결제·취소·정산·출금·환불 모두 분개), 지갑 잔액 합 = 원장 지갑 계정 합 |
| 운영 | **운영자 웹 콘솔**, 운영자별 관리자 키(로테이션 가능)·감사로그, 만료 데이터 정리 |
| 안정성 | 속도 제한(429), 요청 ID·JSON 접근 로그·보안 헤더, `/healthz`·`/readyz`, 예상 못 한 오류의 내부 정보 비노출 |

## 테스트와 CI
- `python -m pytest -q` → 54 passed (PG 연동은 가짜 토스 서버로 위변조·시간 초과·중복·외부 취소까지 검증) (결제·취소·정산·보안·한도·로그인 잠금·**승인/취소/출금 동시성**·원장 불변식·속도 제한·정리 작업·마이그레이션).
- 기본은 임시 SQLite 로 실행하고, `DATABASE_URL` 을 지정하면 같은 테스트를 그 DB 로 실행합니다.
  지정한 DB 는 비어 있어야 합니다(테스트가 고정 아이디로 가입).
  ```powershell
  $env:DATABASE_URL = "postgresql+psycopg://user:pw@localhost:5432/mobilpay_test"
  python -m pytest -q
  ```
- GitHub Actions(`.github/workflows/ci.yml`)가 push·PR 마다 ① SQLite 테스트와 서버 기동 ② **PostgreSQL 16**(Alembic 으로 스키마 생성 후 같은 테스트) ③ **운영 Docker 이미지** 빌드·마이그레이션·기동·헬스체크를 검증합니다.

## 정산 수수료 규칙
수수료 = 승인 **건별** 수수료(승인액 × bp ÷ 10000, 원 단위 절사) − 취소분 환수(결제 수수료 × 누적 취소 비율의 증분).
취소를 여러 번에 나눠, 며칠에 걸쳐 해도 전액 취소되면 수수료는 정확히 0이 됩니다. 정산 후 취소는 취소일 정산에 음수(환수)로 반영됩니다.

## 운영 환경 변수
`MOBILPAY_ENV=production` 이면 필수 값이 없을 때 기동하지 않습니다.

| 변수 | 설명 |
|---|---|
| `DATABASE_URL` (필수) | 예: `postgresql+psycopg://user:pw@host/db` |
| `JWT_SECRET`, `MASTER_KEY`, `BARCODE_PEPPER` (필수) | 서로 다른 무작위 값. 용도: 로그인 토큰 / POS 단말키 파생 / 바코드 해시 |
| `ADMIN_API_KEY` (필수) | 단일 키 `abc` 또는 운영자별 `kim=abc,lee=def`. 키 교체는 새 키를 추가 → 전환 → 옛 키 삭제 |
| `TRUST_PROXY_HEADERS` | 리버스 프록시 뒤에서만 `true` (속도 제한이 `X-Forwarded-For` 의 실제 IP 를 쓰게 함) |
| `LOG_LEVEL`, `LOG_JSON` | 기본 `INFO`, JSON 한 줄 로그 |
| `CLEANUP_INTERVAL_SEC`, `BARCODE_RETENTION_HOURS` | 정리 작업 주기(기본 3600초, 0=끔) / 만료 바코드 보관(기본 24시간) |
| `RATE_LIMIT_ENABLED`, `RATE_LOGIN_PER_MIN` 등 | 속도 제한 on/off 와 한도 (`app/config.py` 참조) |
| `PG_PROVIDER`, `TOSS_CLIENT_KEY`, `TOSS_SECRET_KEY` | 카드 충전. `toss` + 토스페이먼츠 키(`test_` 키는 실제 청구 없음, `live_` 키는 실결제). 비밀키는 서버 전용 |
| `TOSS_WEBHOOK_TOKEN` | 웹훅 주소 `…/v1/webhooks/toss?token=값` 을 토스 콘솔에 등록(선택, 본문은 어차피 PG 조회로 재확인) |
| `ALLOW_MANUAL_DEPOSIT` | 운영자 수기 입금 확정 허용(운영 기본 `false`: 입금 근거 없이 잔액이 생기는 경로 차단) |
| `CHARGE_MIN`, `CHARGE_MAX` | 1회 충전 최소/최대(기본 1,000 / 500,000원) |
| `WITHDRAW_MIN`, `WITHDRAW_DAILY_LIMIT` | 출금 최소액(1,000원) / 1일 한도(100만원) |

## 운영 명령
```powershell
alembic upgrade head                         # 스키마 적용 (compose 의 migrate 서비스가 자동 실행)
python -m app.cli seed                       # 가맹점 초기 적재
python -m app.cli settle 2026-12-02          # 일 정산 (크론/스케줄러에 등록, 멱등)
python -m app.cli cleanup                    # 만료 바코드·Nonce 정리 (서버가 주기 실행하지만 수동도 가능)
```
정산은 매일 새벽에 `settle <어제 날짜>` 를 스케줄러로 호출하는 것을 권장합니다(자동 실행은 두지 않았습니다: 정산 시점은 운영 정책입니다).

## 실결제 연동 체크리스트
1. 토스페이먼츠 가입 후 **테스트 키**를 `.env` 에 넣고 `PG_PROVIDER=toss` 로 기동 (`docker compose up --build`).
2. 로그인 토큰을 받아 브라우저로 `http://localhost:8000/checkout#token=<access_token>` 접속 → 테스트 카드로 결제 → 잔액 반영 확인.
3. 토스 콘솔의 웹훅에 `https://내도메인/v1/webhooks/toss?token=<TOSS_WEBHOOK_TOKEN>` 등록, 이벤트 `PAYMENT_STATUS_CHANGED` 선택(HTTPS 필수).
4. 운영 콘솔 `충전·환불` 탭에서 환불을 눌러 PG 취소와 잔액 차감이 함께 되는지 확인.
5. 라이브 키로 교체하기 전에 `NEEDS_REFUND`·`REVIEW` 상태 알림(로그 `charge_needs_refund` 등)을 모니터링에 연결.

## 알려진 한계 (솔직하게)
- 속도 제한 카운터는 프로세스 메모리입니다. 서버를 여러 대 두면 각자 세므로, 그때는 Redis 등 공유 저장소로 `app/ratelimit.py` 의 `hit()` 만 교체하면 됩니다.
- 관리자 인증은 API 키(운영자별 이름 부여)입니다. 사내 SSO·2FA 연동은 포함하지 않았습니다.
- **카드 충전은 토스페이먼츠 결제 API 연동 코드입니다.** 다만 이 저장소에는 가맹 계약·키가 없으므로 PG 서버 응답은 가짜 서버로 테스트했습니다. 실결제 전에 반드시 `test_` 키로 `/checkout` 에서 end-to-end 를 확인하세요(체크리스트는 아래).
- 출금은 신청·상태 관리·회계·계좌 암호화 보관까지 구현했고, 실제 은행 송금은 운영자가 (암호화 해제 조회 → 은행 송금 → 완료 처리) 하는 방식입니다. 펌뱅킹/지급대행 계약 후 이 단계를 자동화하면 됩니다. 예금주 실명 대조도 미포함입니다.
- 전자금융업 등록(선불전자지급수단 발행업), PG 정산 입금 대사(PG_RECEIVABLE → CASH), PG 수수료 회계는 포함하지 않았습니다.
- JWT 는 만료 1시간 단일 토큰(리프레시 토큰·서버측 폐기 목록 없음).

## 문서
[요구사항분석서](docs/01_요구사항분석서.md) · [요구사항명세서](docs/02_요구사항명세서.md) · [순서도](docs/03_순서도.md) · [데이터정의서](docs/04_데이터정의서.md) · [포트폴리오](docs/05_포트폴리오.md)

## 범위 고지
KG모빌리언스·카드사·은행·각 브랜드 POS와 연결되지 않은 독자 구현입니다. 실서비스에는 전자금융업 등록, 입금(은행/PG) 연동, 본인확인, POS 연동 계약, 정보보호 인증이 필요합니다 (분석서 §8).

## 실행 화면

### Swagger UI (`http://localhost:8000/docs`)
회원 · POS · 운영자 · PG 웹훅 API 전체 34개 엔드포인트.

![Swagger UI](docs/images/swagger.jpg)

### 실제 서버 대상 통합 시나리오 실행 결과
`python scripts/demo_flow.py` 로 실행 중인 서버에 HTTP 호출: 가입 → 충전 → 바코드 발급 → 세븐일레븐 POS 결제 →
재전송(멱등) → 바코드 재사용 거부 → 서명 위조 거부 → 부분취소 → 취소 한도 초과 거부 → 잔액 검증(43,000원 일치).
자동 테스트 `python -m pytest -q` 는 54 passed.

![실행 결과](docs/images/test_result.jpg)

(스크립트는 같은 결과를 `docs/images/test_report.html` 로도 저장합니다.)

## 일 정산 실행 화면

`python scripts/demo_settlement.py` — 데모 거래를 전일로 옮긴 뒤 실제 정산 API 를 호출합니다.
세븐일레븐 2026-11-29: 승인 12,000 − 취소 5,000 = 순매출 7,000 → 수수료(1.5%) 105 → **지급액 6,895원**.

Swagger 에서 `POST /v1/admin/settlements/run` 실행 (200):

![정산 Swagger 실행](docs/images/settlement_swagger.jpg)

검증 결과 — 재실행 멱등, 당일 정산 거부, 지급완료 처리, 원장 차변=대변 일치, 가맹점 미지급금 0원:

![정산 검증 결과 1](docs/images/settlement_result.jpg)
![정산 검증 결과 2](docs/images/settlement_result_2.jpg)
