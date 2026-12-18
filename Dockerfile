# ---------- 阶段 1：构建前端 ----------
FROM node:22-alpine AS frontend-builder
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---------- 阶段 2：Python 运行环境 ----------
FROM python:3.12-slim
# 由 CI 注入 git tag 版本号；本地构建回退到 version.py 默认值
ARG APP_VERSION=""
ENV APP_VERSION=${APP_VERSION}
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/app/data \
    TZ=Asia/Shanghai

WORKDIR /app

# 系统依赖：Playwright 浏览器所需库
RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    libglib2.0-0 libnss3 libnspr4 libdbus-1-3 libatk1.0-0 \
    libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 libxcomposite1 \
    libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2 libpango-1.0-0 \
    libcairo2 && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt \
    && playwright install chromium

COPY backend/ /app/
COPY --from=frontend-builder /build/backend/app/static /app/app/static

RUN mkdir -p /app/data

EXPOSE 8899
VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8899/api/health')" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8899"]
