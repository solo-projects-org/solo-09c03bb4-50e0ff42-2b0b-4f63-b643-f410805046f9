FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATUM_DB=/data/datum.db \
    SAMPLE_CSV=/app/samples/comparisons_sample.csv \
    SAMPLE_DIR=/app/samples \
    UNIFIED_DATUM=1985国家高程基准 \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# 先装依赖以利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用与样例（样例用于首次启动自动播种与页面下载）
COPY app ./app
COPY templates ./templates
COPY static ./static
COPY samples ./samples
COPY wsgi.py .

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 容器内直接运行 Flask（单进程多线程，适配档案台内部使用）
CMD ["python", "wsgi.py"]
