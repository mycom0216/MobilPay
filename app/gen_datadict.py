"""데이터정의서 자동 생성: SQLAlchemy 모델(실제 스키마)에서 docs/04_데이터정의서.md 를 만든다.
python -m app.gen_datadict   -> 문서와 코드가 어긋나지 않도록 스키마 변경 시 재생성"""
from pathlib import Path

from .models import Base

OUT = Path(__file__).resolve().parents[1] / "docs" / "04_데이터정의서.md"


def main():
    L = ["# 데이터정의서", "",
         "> 본 문서는 `app/models.py` 의 실제 스키마에서 자동 생성되었습니다 (`python -m app.gen_datadict`).",
         "> 금액은 모두 원(KRW) 정수, 일시는 UTC 저장(표시/정산 기준은 KST)입니다.", "",
         "## 1. 테이블 목록", "", "| No | 테이블 | 논리명 |", "|---|---|---|"]
    tables = list(Base.metadata.sorted_tables)
    cls = {m.class_.__tablename__: m.class_ for m in Base.registry.mappers}
    for i, t in enumerate(tables, 1):
        L.append(f"| {i} | `{t.name}` | {cls[t.name].__doc__} |")
    L += ["", "## 2. ERD", "", "```mermaid", "erDiagram"]
    for t in tables:
        for fk in t.foreign_keys:
            L.append(f"    {fk.column.table.name} ||--o{{ {t.name} : \"{fk.parent.name}\"")
    L += ["```", "", "## 3. 테이블 상세"]
    for t in tables:
        L += ["", f"### 3.{tables.index(t) + 1} `{t.name}` — {cls[t.name].__doc__}", "",
              "| 컬럼 | 타입 | Null | 키/제약 | 설명 |", "|---|---|---|---|---|"]
        uniq = {c.name for u in t.constraints if u.__class__.__name__ == "UniqueConstraint" for c in u.columns}
        for c in t.columns:
            keys = []
            if c.primary_key:
                keys.append("PK")
            if c.foreign_keys:
                keys.append("FK→" + next(iter(c.foreign_keys)).column.table.name)
            if c.unique or c.name in uniq:
                keys.append("UQ")
            if c.index:
                keys.append("IDX")
            typ = str(c.type.compile()) if hasattr(c.type, "compile") else str(c.type)
            typ = typ.replace("BIGINT", "BIGINT")
            L.append(f"| `{c.name}` | {typ} | {'Y' if c.nullable else 'N'} | {', '.join(keys)} | {c.comment or ''} |")
        extra = [f"`{c.name}`: {c.sqltext}" for c in t.constraints if c.__class__.__name__ == "CheckConstraint"]
        comp = [f"`{c.name}` ({', '.join(x.name for x in c.columns)})" for c in t.constraints
                if c.__class__.__name__ == "UniqueConstraint" and len(c.columns) > 1]
        if comp:
            L += ["", "**복합 유니크**: " + "; ".join(comp)]
        if extra:
            L += ["", "**체크 제약**: " + "; ".join(extra)]
    L += ["", "## 4. 코드값 정의", "",
          "| 구분 | 값 | 의미 |", "|---|---|---|",
          "| 회원상태 | ACTIVE / LOCKED / WITHDRAWN | 정상 / 잠김 / 탈퇴 |",
          "| 지갑상태 | ACTIVE / SUSPENDED | 정상 / 정지 |",
          "| 거래유형 | CHARGE / PAY / REFUND / WITHDRAW / WD_REFUND / CHG_REFUND / CHG_REVERT | 충전 / 결제 / 결제취소환불 / 출금신청 / 출금거절환원 / 충전환불 / 충전환불실패복원 |",
          "| 출금상태 | REQUESTED / COMPLETED / REJECTED | 신청 / 송금완료 / 거절 |",
          "| 바코드상태 | ISSUED / USED / REVOKED | 발급 / 사용 / 폐기(재발급) — 만료는 `expires_at` 로 판정 |",
          "| 결제상태 | APPROVED / PARTIAL_CANCELED / CANCELED | 승인 / 부분취소 / 전체취소 |",
          "| 가맹점·점포 상태 | ACTIVE / SUSPENDED / CLOSED | 정상 / 일시중지 / 해지 |",
          "| 업종 | CVS / CAFE / MART / FOOD / ETC | 편의점 / 카페 / 마트 / 외식 / 기타 |",
          "| 정산상태 | CREATED / PAID | 생성 / 지급완료 |",
          "| 원장 계정 | CASH, WALLET:{id}, MERCHANT:{id}, FEE_REVENUE, WITHDRAW_PAYABLE, PG_RECEIVABLE | 현금 / 회원 선수금 / 가맹점 미지급금 / 수수료수익 / 출금 지급예정금 / PG 정산 전 받을 돈 |", "",
          "## 5. 원장 분개 규칙", "",
          "| 이벤트 | 차변 | 대변 |", "|---|---|---|",
          "| 충전(은행 입금확정) | CASH | WALLET:{id} |",
          "| 충전(PG 카드 승인) | PG_RECEIVABLE | WALLET:{id} |",
          "| 충전 환불(PG 취소) | WALLET:{id} | PG_RECEIVABLE |",
          "| 결제 | WALLET:{id} | MERCHANT:{id} |",
          "| 결제취소 | MERCHANT:{id} | WALLET:{id} |",
          "| 일 정산 | MERCHANT:{id} (순매출) | FEE_REVENUE(수수료) + CASH(지급액) |",
          "| 출금 신청 | WALLET:{id} | WITHDRAW_PAYABLE |",
          "| 출금 송금완료 | WITHDRAW_PAYABLE | CASH |",
          "| 출금 거절(환원) | WITHDRAW_PAYABLE | WALLET:{id} |", "",
          "불변식: ① 모든 `txn_id` 에서 차변합 = 대변합 ② `wallets.balance` 합계 = 원장 `WALLET:*` 계정의 (대변-차변) 합계. 두 불변식은 자동화 테스트(`test_ledger_is_balanced`, `test_ledger_still_balances_with_withdrawals`)로 검증됩니다.", ""]
    OUT.write_text("\n".join(L), encoding="utf-8")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
