# MobilPay API 이미지 (운영용: 개발/테스트 의존성은 넣지 않는다)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MOBILPAY_ENV=production

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini .
COPY migrations migrations
COPY app app

# root 가 아닌 전용 계정으로 실행 (컨테이너 탈취 시 피해 최소화)
RUN useradd --system --uid 10001 --no-create-home mobilpay
USER mobilpay

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

# 스키마 변경은 이 이미지의 `alembic upgrade head` 로 먼저 적용한다(docker-compose 의 migrate 서비스).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
