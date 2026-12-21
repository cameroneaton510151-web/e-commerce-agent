FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Shanghai PYTHONPATH=/app/01_项目源码
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* && useradd -m -u 10001 shop
COPY 01_项目源码/requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check
COPY 01_项目源码/ /app/01_项目源码/
COPY 03_数据/seed_products.py /app/03_数据/seed_products.py
COPY 05_前端页面/ /app/05_前端页面/
RUN mkdir -p /app/logs && chown shop:shop /app/logs /app/03_数据
USER shop
WORKDIR /app/01_项目源码
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=25s --retries=5 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=4).close()"]
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
