"""
[migrations/env.py] Alembic 실행 환경
=========================================================
- DB 주소: 호출자가 sqlalchemy.url 을 지정했으면 그것, 아니면 앱 설정(DATABASE_URL 환경변수)을 쓴다.
- 대상 스키마: app.models.Base.metadata  (모델을 바꾸고 `alembic revision --autogenerate` 하면 변경분이 만들어진다)
- 운영 배포 순서: alembic upgrade head → 앱 기동 (docker-compose 의 migrate 서비스가 이 순서를 보장)
"""
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app import config as app_config
from app.models import Base

cfg = context.config
if cfg.config_file_name is not None:
    fileConfig(cfg.config_file_name, disable_existing_loggers=False)

url = cfg.get_main_option("sqlalchemy.url") or app_config.DATABASE_URL
cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """DB 에 연결하지 않고 SQL 스크립트만 출력(alembic upgrade head --sql)."""
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True, compare_type=True,
                      render_as_batch=url.startswith("sqlite"))
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = engine_from_config(cfg.get_section(cfg.config_ini_section, {}), prefix="sqlalchemy.",
                                poolclass=pool.NullPool)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, compare_type=True,
                          render_as_batch=url.startswith("sqlite"))
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
