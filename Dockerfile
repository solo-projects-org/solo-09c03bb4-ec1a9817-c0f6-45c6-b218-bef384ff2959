FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/data/review.db

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再拷应用与可试跑样例/脚本
COPY app ./app
COPY examples ./examples

# 数据目录与非 root 运行用户；命名卷首次挂载会继承 /data 的属主
RUN mkdir -p /data \
    && groupadd -r app \
    && useradd -r -g app -d /app -s /usr/sbin/nologin app \
    && chown -R app:app /data /app
USER app

EXPOSE 8000

# 容器内直接跑 uvicorn；Compose 另配 /health 健康检查
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
