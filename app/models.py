"""
[models.py] 데이터베이스 테이블 정의 (SQLAlchemy ORM)
=========================================================
파이썬 클래스 1개 = DB 테이블 1개, 클래스 속성 1개 = 컬럼 1개 입니다.
(이 파일을 바탕으로 docs/04_데이터정의서.md 가 자동 생성됩니다. comment= 가 '컬럼 설명'이 됩니다.)

테이블 관계 한눈에 보기
  members 1 ─ 1 wallets 1 ─ N wallet_transactions      (회원 → 지갑 → 거래내역)
  members 1 ─ N barcodes                                (회원이 발급한 바코드)
  merchants 1 ─ N stores 1 ─ N terminals                (가맹점 본사 → 점포 → POS 단말)
  payments  N ─ 1 (회원/지갑/가맹점/점포/단말/바코드)    (결제는 위 모두를 참조)
  payments  1 ─ N payment_cancels                       (결제 1건에 부분취소 여러 번 가능)
  merchants 1 ─ N settlements                           (가맹점별 일 정산)
  ledger_entries / audit_logs / request_nonces          (원장·감사·재전송방지)

핵심 설계 포인트
  - 금액은 모두 '원' 단위 정수(BigInteger). 소수점(float)은 오차가 생겨 돈에는 쓰지 않는다.
  - CheckConstraint(체크 제약)로 "잔액 ≥ 0", "취소액 ≤ 승인액"을 DB가 직접 보장한다.
  - UniqueConstraint(유니크 제약)로 중복 결제/중복 정산을 DB가 직접 막는다.
"""
from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey,
                        Index, Integer, String, UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .db import utcnow

# SQLite 는 BIGINT 기본키의 자동증가를 지원하지 않아서, SQLite 일 때만 Integer 로 대체한다.
# (PostgreSQL 등 운영 DB 에서는 BIGINT 그대로 사용)
PK = BigInteger().with_variant(Integer, "sqlite")


class Base(DeclarativeBase):
    """모든 모델의 부모 클래스. Base.metadata 에 전체 테이블 정보가 모인다."""
    pass


def pk():
    """기본키(PK) 컬럼 정의 도우미: 자동 증가하는 정수 ID."""
    return mapped_column(PK, primary_key=True, autoincrement=True, comment="식별자(PK)")


def created():
    """생성일시 컬럼 도우미: 행이 만들어질 때 현재 UTC 시각을 자동 기록."""
    return mapped_column(DateTime, default=utcnow, nullable=False, comment="생성일시(UTC)")


# -----------------------------------------------------------------------------
# 회원 / 지갑
# -----------------------------------------------------------------------------
class Member(Base):
    __tablename__ = "members"
    __doc__ = "회원"
    id: Mapped[int] = pk()
    login_id: Mapped[str] = mapped_column(String(40), unique=True, comment="로그인 아이디")
    password_hash: Mapped[str] = mapped_column(String(200), comment="비밀번호 해시(scrypt)")
    pin_hash: Mapped[str] = mapped_column(String(200), comment="결제 비밀번호(6자리) 해시")
    name: Mapped[str] = mapped_column(String(50), comment="회원명")
    phone: Mapped[str] = mapped_column(String(20), comment="휴대전화번호")
    kyc_verified: Mapped[bool] = mapped_column(Boolean, default=False, comment="본인인증 완료 여부")
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", comment="상태: ACTIVE/LOCKED/WITHDRAWN")
    login_fail_count: Mapped[int] = mapped_column(Integer, default=0, comment="연속 로그인 실패 횟수")
    pin_fail_count: Mapped[int] = mapped_column(Integer, default=0, comment="연속 결제비밀번호 실패 횟수")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="잠금 해제 일시")
    created_at: Mapped[datetime] = created()
    # relationship: 'member.wallet' 처럼 객체로 바로 접근하게 해주는 파이썬 쪽 편의 기능(컬럼 아님)
    wallet: Mapped["Wallet"] = relationship(back_populates="member", uselist=False)


class Wallet(Base):
    __tablename__ = "wallets"
    __doc__ = "선불 지갑(머니)"
    id: Mapped[int] = pk()
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), unique=True, comment="회원 FK")  # unique → 회원당 지갑 1개
    balance: Mapped[int] = mapped_column(BigInteger, default=0, comment="잔액(원)")
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", comment="상태: ACTIVE/SUSPENDED")
    created_at: Mapped[datetime] = created()
    member: Mapped[Member] = relationship(back_populates="wallet")
    # DB 차원의 최후 방어선: 어떤 버그가 있어도 잔액이 음수가 되면 DB가 거부한다.
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_wallet_balance_nonneg"),)


class WalletTransaction(Base):
    __tablename__ = "wallet_transactions"
    __doc__ = "지갑 거래내역(회원 노출용 원장)"
    id: Mapped[int] = pk()
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True, comment="지갑 FK")
    type: Mapped[str] = mapped_column(String(10), comment="유형: CHARGE/PAY/REFUND/WITHDRAW/WD_REFUND/CHG_REFUND/CHG_REVERT")
    amount: Mapped[int] = mapped_column(BigInteger, comment="거래금액(원, 항상 양수)")
    balance_after: Mapped[int] = mapped_column(BigInteger, comment="거래 후 잔액")
    ref_no: Mapped[str] = mapped_column(String(64), comment="참조번호(입금참조/결제번호/취소번호)")
    description: Mapped[str] = mapped_column(String(100), default="", comment="적요")
    created_at: Mapped[datetime] = created()
    # (유형, 참조번호) 조합이 유일 → 같은 입금통지가 두 번 와도 충전이 두 번 되지 않는다(멱등).
    __table_args__ = (UniqueConstraint("type", "ref_no", name="uq_wallettx_type_ref"),)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __doc__ = "복식부기 원장. txn_id 단위로 차변합 = 대변합"
    id: Mapped[int] = pk()
    txn_id: Mapped[str] = mapped_column(String(36), index=True, comment="분개 묶음 ID(UUID)")
    account: Mapped[str] = mapped_column(String(40), index=True,
                                         comment="계정: CASH / WALLET:{id} / MERCHANT:{id} / FEE_REVENUE")
    debit: Mapped[int] = mapped_column(BigInteger, default=0, comment="차변(원)")
    credit: Mapped[int] = mapped_column(BigInteger, default=0, comment="대변(원)")
    ref_type: Mapped[str] = mapped_column(String(20), comment="참조유형: DEPOSIT/PAYMENT/CANCEL/SETTLEMENT")
    ref_id: Mapped[str] = mapped_column(String(64), comment="참조 식별자")
    created_at: Mapped[datetime] = created()


# -----------------------------------------------------------------------------
# 결제 바코드
# -----------------------------------------------------------------------------
class Barcode(Base):
    __tablename__ = "barcodes"
    __doc__ = "결제 바코드(1회용). 원문은 저장하지 않고 HMAC 해시만 저장"
    id: Mapped[int] = pk()
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True, comment="회원 FK")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, comment="바코드 HMAC-SHA256 해시")
    status: Mapped[str] = mapped_column(String(10), default="ISSUED", comment="상태: ISSUED/USED/REVOKED")
    issued_at: Mapped[datetime] = created()
    expires_at: Mapped[datetime] = mapped_column(DateTime, comment="만료일시(UTC)")
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="사용일시")


# -----------------------------------------------------------------------------
# 가맹점 계층: Merchant(본사/브랜드) → Store(점포) → Terminal(POS 단말)
#   예) 세븐일레븐(Merchant) → 강남점(Store) → 1번 POS(Terminal)
# -----------------------------------------------------------------------------
class Merchant(Base):
    __tablename__ = "merchants"
    __doc__ = "가맹점 본사/브랜드(예: 세븐일레븐)"
    id: Mapped[int] = pk()
    code: Mapped[str] = mapped_column(String(20), unique=True, comment="가맹점 코드")
    brand: Mapped[str] = mapped_column(String(50), comment="브랜드명")
    name: Mapped[str] = mapped_column(String(100), comment="상호(법인명)")
    category: Mapped[str] = mapped_column(String(20), comment="업종: CVS/CAFE/MART/FOOD/ETC")
    biz_reg_no: Mapped[str] = mapped_column(String(12), comment="사업자등록번호")
    fee_bps: Mapped[int] = mapped_column(Integer, comment="수수료율(bp, 1bp=0.01%)")  # 150bp = 1.5%
    payout_account_ref: Mapped[str] = mapped_column(String(64), default="", comment="정산계좌 참조토큰(실계좌번호 미보관)")
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", comment="상태: ACTIVE/SUSPENDED/CLOSED")
    created_at: Mapped[datetime] = created()
    stores: Mapped[list["Store"]] = relationship(back_populates="merchant")


class Store(Base):
    __tablename__ = "stores"
    __doc__ = "가맹점 점포"
    id: Mapped[int] = pk()
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True, comment="가맹점 FK")
    store_code: Mapped[str] = mapped_column(String(20), comment="점포 코드")
    name: Mapped[str] = mapped_column(String(100), comment="점포명")
    address: Mapped[str] = mapped_column(String(200), default="", comment="주소")
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", comment="상태: ACTIVE/SUSPENDED/CLOSED")
    created_at: Mapped[datetime] = created()
    merchant: Mapped[Merchant] = relationship(back_populates="stores")
    terminals: Mapped[list["Terminal"]] = relationship(back_populates="store")
    # 같은 가맹점 안에서 점포코드는 중복 불가
    __table_args__ = (UniqueConstraint("merchant_id", "store_code", name="uq_store_code"),)


class Terminal(Base):
    __tablename__ = "terminals"
    __doc__ = "POS 단말. 서명키는 MASTER_KEY 로 파생(DB 미저장)"
    id: Mapped[int] = pk()
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), index=True, comment="점포 FK")
    terminal_no: Mapped[str] = mapped_column(String(20), comment="단말 번호(점포 내)")
    key_version: Mapped[int] = mapped_column(Integer, default=1, comment="서명키 버전(키 폐기 시 증가)")
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", comment="상태: ACTIVE/SUSPENDED")
    created_at: Mapped[datetime] = created()
    store: Mapped[Store] = relationship(back_populates="terminals")
    __table_args__ = (UniqueConstraint("store_id", "terminal_no", name="uq_terminal_no"),)


# -----------------------------------------------------------------------------
# 결제 / 취소 / 정산
# -----------------------------------------------------------------------------
class Payment(Base):
    __tablename__ = "payments"
    __doc__ = "결제(승인) 거래"
    id: Mapped[int] = pk()
    payment_no: Mapped[str] = mapped_column(String(24), unique=True, comment="결제번호")
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True, comment="회원 FK")
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True, comment="지갑 FK")
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True, comment="가맹점 FK")
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), comment="점포 FK")
    terminal_id: Mapped[int] = mapped_column(ForeignKey("terminals.id"), comment="단말 FK")
    barcode_id: Mapped[int] = mapped_column(ForeignKey("barcodes.id"), comment="사용된 바코드 FK")
    merchant_order_no: Mapped[str] = mapped_column(String(64), comment="가맹점 주문번호(멱등키)")
    amount: Mapped[int] = mapped_column(BigInteger, comment="승인금액")
    canceled_amount: Mapped[int] = mapped_column(BigInteger, default=0, comment="누적 취소금액")
    status: Mapped[str] = mapped_column(String(16), default="APPROVED",
                                        comment="상태: APPROVED/PARTIAL_CANCELED/CANCELED")
    approved_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, comment="승인일시(UTC)")
    __table_args__ = (
        # (가맹점, 주문번호)가 유일 → 같은 주문이 두 번 승인되는 것을 DB가 막는다(이중결제 방지 최후 방어선)
        UniqueConstraint("merchant_id", "merchant_order_no", name="uq_payment_merchant_order"),
        # 누적 취소액은 0 이상이고 승인액을 넘을 수 없다
        CheckConstraint("canceled_amount >= 0 AND canceled_amount <= amount", name="ck_payment_cancel_range"),
        CheckConstraint("amount > 0", name="ck_payment_amount_pos"),
    )


class PaymentCancel(Base):
    __tablename__ = "payment_cancels"
    __doc__ = "결제 취소(전체/부분)"
    id: Mapped[int] = pk()
    cancel_no: Mapped[str] = mapped_column(String(24), unique=True, comment="취소번호")
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"), index=True, comment="원 결제 FK")
    merchant_cancel_no: Mapped[str] = mapped_column(String(64), comment="가맹점 취소번호(멱등키)")
    amount: Mapped[int] = mapped_column(BigInteger, comment="취소금액")
    reason: Mapped[str] = mapped_column(String(100), default="", comment="취소사유")
    canceled_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, comment="취소일시(UTC)")
    __table_args__ = (UniqueConstraint("payment_id", "merchant_cancel_no", name="uq_cancel_idem"),
                      CheckConstraint("amount > 0", name="ck_cancel_amount_pos"))


class Settlement(Base):
    __tablename__ = "settlements"
    __doc__ = "가맹점 일 정산"
    id: Mapped[int] = pk()
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True, comment="가맹점 FK")
    settle_date: Mapped[datetime] = mapped_column(Date, comment="정산 대상일(KST)")
    sales_count: Mapped[int] = mapped_column(Integer, comment="승인 건수")
    cancel_count: Mapped[int] = mapped_column(Integer, comment="취소 건수")
    sales_amount: Mapped[int] = mapped_column(BigInteger, comment="승인 합계")
    cancel_amount: Mapped[int] = mapped_column(BigInteger, comment="취소 합계")
    net_amount: Mapped[int] = mapped_column(BigInteger, comment="순매출(승인-취소)")
    fee_amount: Mapped[int] = mapped_column(BigInteger, comment="수수료(순매출×수수료율, 원 단위 절사)")
    payout_amount: Mapped[int] = mapped_column(BigInteger, comment="지급액(순매출-수수료)")
    status: Mapped[str] = mapped_column(String(10), default="CREATED", comment="상태: CREATED/PAID")
    created_at: Mapped[datetime] = created()
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="지급완료일시")
    # 가맹점 + 날짜당 정산은 1건만 → 정산을 두 번 돌려도 중복 생성되지 않는다
    __table_args__ = (UniqueConstraint("merchant_id", "settle_date", name="uq_settlement_day"),)


class Withdrawal(Base):
    __tablename__ = "withdrawals"
    __doc__ = "출금(지갑 잔액 → 회원 계좌 송금) 요청. 신청 즉시 잔액이 차감되고, 거절되면 환원"
    id: Mapped[int] = pk()
    withdrawal_no: Mapped[str] = mapped_column(String(24), unique=True, comment="출금번호")
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True, comment="회원 FK")
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True, comment="지갑 FK")
    amount: Mapped[int] = mapped_column(BigInteger, comment="출금금액(원)")
    bank_code: Mapped[str] = mapped_column(String(3), comment="은행 코드(금융결제원 3자리)")
    account_masked: Mapped[str] = mapped_column(String(30), comment="마스킹된 계좌번호(실계좌번호 미보관, 끝 4자리만)")
    client_request_id: Mapped[str] = mapped_column(String(64), comment="앱이 만든 요청 ID(멱등키)")
    status: Mapped[str] = mapped_column(String(10), default="REQUESTED", comment="상태: REQUESTED/COMPLETED/REJECTED")
    reject_reason: Mapped[str] = mapped_column(String(100), default="", comment="거절 사유")
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, comment="신청일시(UTC)")
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="처리(완료/거절)일시")
    account_enc: Mapped[str] = mapped_column(String(300), default="",
                                             comment="암호화된 실계좌번호(송금 처리용, 완료/거절되면 즉시 삭제)")
    __table_args__ = (UniqueConstraint("wallet_id", "client_request_id", name="uq_withdrawal_idem"),
                      CheckConstraint("amount > 0", name="ck_withdrawal_amount_pos"))


class ChargeOrder(Base):
    __tablename__ = "charge_orders"
    __doc__ = "PG 충전 주문. 주문 생성 → PG 결제창 → 서버 승인(금액 대조) → 지갑 반영"
    id: Mapped[int] = pk()
    order_id: Mapped[str] = mapped_column(String(64), unique=True, comment="주문번호(PG orderId, 서버 발급)")
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True, comment="회원 FK")
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"), index=True, comment="지갑 FK")
    amount: Mapped[int] = mapped_column(BigInteger, comment="충전금액(원, 서버가 정한 값 - 승인 때 PG 금액과 대조)")
    status: Mapped[str] = mapped_column(String(14), default="READY", index=True,
                                        comment="상태: READY/DONE/FAILED/CANCELING/CANCELED/NEEDS_REFUND/REVIEW")
    payment_key: Mapped[str | None] = mapped_column(String(200), unique=True, nullable=True, comment="PG 결제키")
    method: Mapped[str] = mapped_column(String(30), default="", comment="결제수단(카드/간편결제 등)")
    receipt_url: Mapped[str] = mapped_column(String(300), default="", comment="매출전표 URL")
    fail_reason: Mapped[str] = mapped_column(String(200), default="", comment="실패/보류 사유")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, comment="주문일시(UTC)")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="PG 승인일시(UTC)")
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="환불일시(UTC)")
    __table_args__ = (CheckConstraint("amount > 0", name="ck_charge_amount_pos"),)


# -----------------------------------------------------------------------------
# 보안 보조 테이블
# -----------------------------------------------------------------------------
class RequestNonce(Base):
    __tablename__ = "request_nonces"
    __doc__ = "POS 요청 재전송 방지용 Nonce"
    # 복합 기본키(단말ID + nonce): 같은 단말이 같은 nonce 를 두 번 쓰면 INSERT 가 실패한다.
    terminal_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, comment="단말 ID")
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True, comment="요청 Nonce")
    created_at: Mapped[datetime] = created()
    __table_args__ = (Index("ix_nonce_created", "created_at"),)  # 오래된 nonce 청소 쿼리를 빠르게


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __doc__ = "감사로그(운영자/보안 이벤트)"
    id: Mapped[int] = pk()
    actor: Mapped[str] = mapped_column(String(60), comment="행위자(admin/member:{id}/terminal:{id})")
    action: Mapped[str] = mapped_column(String(40), index=True, comment="행위")
    target: Mapped[str] = mapped_column(String(60), default="", comment="대상")
    detail: Mapped[str] = mapped_column(String(500), default="", comment="상세")
    created_at: Mapped[datetime] = created()
