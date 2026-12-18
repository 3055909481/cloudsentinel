# ---------- 阶段 1：构建前端 ----------
FROM node:22-alpine AS frontend-builder
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---------- 阶段 2：Python 运行环境 ----------
FROM python:3.12-slim
# 注意：APP_VERSION 刻意放到文件末尾（见下方），不要声明在这里。
# 若在这里声明，每次 tag 值不同会让 apt/pip/playwright 层缓存全部失效，
# 反复下载 Chromium，构建从 1~2 分钟拖到 5 分钟以上。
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

# 版本号放最后：只在 tag 变化时重这一步，前面的 Chromium 等层继续命中缓存。
# 由 CI 通过 build-arg 注入 git tag；本地构建回退到 version.py 默认值。
ARG APP_VERSION=""
ENV APP_VERSION=${APP_VERSION}

RUN mkdir -p /app/data

EXPOSE 8899
VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8899/api/health')" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8899"]
