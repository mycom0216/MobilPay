# MobilPay

[![CI](https://github.com/mycom0216/MobilPay/actions/workflows/ci.yml/badge.svg)](https://github.com/mycom0216/MobilPay/actions/workflows/ci.yml)

모바일 바코드 선불 결제 플랫폼 (회원 지갑 · 1회용 결제 바코드 · 가맹점 POS 승인/취소 · 일 정산 · 복식부기 원장).

```powershell
pip install -r requirements.txt
python -m pytest -q
python -m app.cli seed
uvicorn app.main:app --reload     # Swagger: http://localhost:8000/docs
```

## 테스트와 CI
- `python -m pytest -q` → 16 passed (결제·취소·정산·보안·한도·로그인 잠금·**승인/취소 동시성**·원장 불변식).
- 기본은 임시 SQLite 로 실행하고, `DATABASE_URL` 을 지정하면 같은 테스트를 그 DB 로 실행합니다.
  지정한 DB 는 비어 있어야 합니다(테스트가 고정 아이디로 가입).
  ```powershell
  $env:DATABASE_URL = "postgresql+psycopg://user:pw@localhost:5432/mobilpay_test"
  python -m pytest -q
  ```
- GitHub Actions(`.github/workflows/ci.yml`)가 push·PR 마다 **SQLite 와 PostgreSQL 16 양쪽**에서 테스트를 실행하고 서버 기동까지 확인합니다.

## 정산 수수료 규칙
수수료 = 승인 **건별** 수수료(승인액 × bp ÷ 10000, 원 단위 절사) − 취소분 환수(결제 수수료 × 누적 취소 비율의 증분).
취소를 여러 번에 나눠, 며칠에 걸쳐 해도 전액 취소되면 수수료는 정확히 0이 됩니다. 정산 후 취소는 취소일 정산에 음수(환수)로 반영됩니다.

## 운영 환경 변수
`MOBILPAY_ENV=production` 이면 아래가 없을 때 기동하지 않습니다.
`DATABASE_URL`(예: `postgresql+psycopg://…`), `JWT_SECRET`, `MASTER_KEY`, `BARCODE_PEPPER`, `ADMIN_API_KEY`

## 문서
[요구사항분석서](docs/01_요구사항분석서.md) · [요구사항명세서](docs/02_요구사항명세서.md) · [순서도](docs/03_순서도.md) · [데이터정의서](docs/04_데이터정의서.md) · [포트폴리오](docs/05_포트폴리오.md)

## 범위 고지
KG모빌리언스·카드사·은행·각 브랜드 POS와 연결되지 않은 독자 구현입니다. 실서비스에는 전자금융업 등록, 입금(은행/PG) 연동, 본인확인, POS 연동 계약, 정보보호 인증이 필요합니다 (분석서 §8).

## 실행 화면

### Swagger UI (`http://localhost:8000/docs`)
회원 · POS · 운영자 API 전체 20개 엔드포인트.

![Swagger UI](docs/images/swagger.jpg)

### 실제 서버 대상 통합 시나리오 실행 결과
`python scripts/demo_flow.py` 로 실행 중인 서버에 HTTP 호출: 가입 → 충전 → 바코드 발급 → 세븐일레븐 POS 결제 →
재전송(멱등) → 바코드 재사용 거부 → 서명 위조 거부 → 부분취소 → 취소 한도 초과 거부 → 잔액 검증(43,000원 일치).
자동 테스트 `python -m pytest -q` 는 16 passed.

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
