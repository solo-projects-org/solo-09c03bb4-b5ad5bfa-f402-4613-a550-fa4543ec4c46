FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_DB_PATH=/data/app.sqlite3

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY samples ./samples

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 5000

# 单 worker + 线程池：SQLite 文件库在此规模下足够；
# 多 worker 会各自持有连接，写事务由 SQLite 串行化，单 worker 可避免锁竞争。
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "8", "--timeout", "60", "app.web:app"]
