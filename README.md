# MobilPay

모바일 바코드 선불 결제 플랫폼 (회원 지갑 · 1회용 결제 바코드 · 가맹점 POS 승인/취소 · 일 정산 · 복식부기 원장).

```powershell
pip install -r requirements.txt
python -m pytest -q
python -m app.cli seed
uvicorn app.main:app --reload     # Swagger: http://localhost:8000/docs
```

## 운영 환경 변수
`MOBILPAY_ENV=production` 이면 아래가 없을 때 기동하지 않습니다.
`DATABASE_URL`(예: `postgresql+psycopg://…`), `JWT_SECRET`, `MASTER_KEY`, `BARCODE_PEPPER`, `ADMIN_API_KEY`

## 문서
[요구사항분석서](docs/01_요구사항분석서.md) · [요구사항명세서](docs/02_요구사항명세서.md) · [순서도](docs/03_순서도.md) · [데이터정의서](docs/04_데이터정의서.md) · [포트폴리오](docs/05_포트폴리오.md)

## 범위 고지
KG모빌리언스·카드사·은행·각 브랜드 POS와 연결되지 않은 독자 구현입니다. 실서비스에는 전자금융업 등록, 입금(은행/PG) 연동, 본인확인, POS 연동 계약, 정보보호 인증이 필요합니다 (분석서 §8).
