# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/services/api \
    VALUATION_ENV=prod \
    VALUATION_DB_PATH=/data/valuation.db \
    VALUATION_CLEAN_DIR=/app/data/clean \
    VALUATION_REPORTS_DIR=/data/reports \
    VALUATION_OBJECT_STORE_DIR=/data/objects

WORKDIR /app

# 先装依赖再拷源码，最大化层缓存复用
COPY packages/engine /app/packages/engine
COPY services/api /app/services/api
RUN pip install --no-cache-dir "fastapi>=0.110" "uvicorn[standard]>=0.29" "pydantic>=2.6" \
    && pip install --no-cache-dir -e /app/packages/engine \
    && pip install --no-cache-dir -e "/app/services/api[postgres,redis,observability,auth,s3]"

# 参数层（引擎唯一消费的只读数据）
COPY data/clean /app/data/clean
# L2 反思交叉核验的独立参考实现（纯标准库，不依赖引擎；运行期 reflect_check 需加载）
COPY scripts/generate_golden_cases.py /app/scripts/generate_golden_cases.py

RUN useradd --create-home --uid 10001 appuser && mkdir -p /data && chown -R appuser:appuser /data
USER appuser

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
