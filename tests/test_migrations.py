"""
[tests/test_migrations.py] Alembic 마이그레이션 검증
=========================================================
 - 빈 DB 에 `upgrade head` 하면 모델과 '완전히 같은' 스키마가 만들어지는가(모델만 고치고 마이그레이션을
   빼먹는 사고를 CI 에서 잡는다)
 - `downgrade base` 로 전부 되돌릴 수 있는가
DATABASE_URL 이 PostgreSQL 이면(CI) 별도 스키마 대신 같은 DB 를 쓰지 않고, 임시 SQLite 로 검증한다.
"""
import tempfile
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app.models import Base

ROOT = Path(__file__).resolve().parents[1]


def _cfg(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def test_upgrade_matches_models_and_downgrade_clears():
    with tempfile.TemporaryDirectory() as d:
        url = f"sqlite:///{Path(d, 'mig.db').as_posix()}"
        command.upgrade(_cfg(url), "head")
        eng = create_engine(url)
        try:
            tables = set(inspect(eng).get_table_names())
            assert set(Base.metadata.tables) <= tables and "alembic_version" in tables
            with eng.connect() as conn:
                diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
            assert diff == [], f"모델과 마이그레이션이 어긋남: {diff}"

            command.downgrade(_cfg(url), "base")
            assert set(inspect(eng).get_table_names()) <= {"alembic_version"}
        finally:
            eng.dispose()
