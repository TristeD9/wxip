# BASE_REGISTRY 包含官方 Python 镜像的 library 命名空间。
ARG BASE_REGISTRY=docker.io/library
FROM ${BASE_REGISTRY}/python:3.12-slim

# 国内构建可用 --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX_URL=https://pypi.org/simple

LABEL org.opencontainers.image.title="wecom-trusted-ip" \
      org.opencontainers.image.description="自动把 iKuai 的公网 IP 覆盖到所有企业微信自建应用的可信 IP" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_DATA_DIR=/data \
    APP_FRONTEND_DIR=/app/frontend \
    PYTHONPATH=/app/backend \
    # 浏览器装到固定路径，运行期靠同一个变量找到它
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY backend/requirements.txt ./backend/requirements.txt
# 各层可单独缓存和下载；apt 索引必须在安装系统库的同一层清理。
RUN python -m pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" -r backend/requirements.txt
RUN python -m playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/*
# 容器以无头模式运行，扫码和短信验证均通过页面截图交互。
RUN python -m playwright install --only-shell chromium

COPY backend/app/ ./backend/app/
COPY frontend/index.html ./frontend/
COPY frontend/src/ ./frontend/src/
COPY frontend/styles/ ./frontend/styles/

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health').read()"

CMD ["python", "-m", "uvicorn", "app.main:app", "--app-dir", "/app/backend", "--host", "0.0.0.0", "--port", "8000"]
