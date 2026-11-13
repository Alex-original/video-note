FROM python:3.13-slim

# 用阿里云 Debian 源加速 apt（国内直连 deb.debian.org 超慢）
RUN sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/*.sources /etc/apt/sources.list 2>/dev/null; \
    apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先装依赖（利用 Docker 缓存层）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# Playwright + Chromium：抖音的内容接口要求带真实浏览器生成的 cookie，
# 无头浏览器只在 cookie 失效时跑一次，不常驻。
# 注意：Chromium 从 Microsoft CDN 下载，国内直连极慢或超时，走 npmmirror 镜像。
ENV PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*

# 复制代码
COPY video_to_note.py douyin.py extract_charts.py analyze_charts.py integrate_charts.py db.py payment.py sms.py metrics.py service.py main.py stats.py ./
COPY docs/ ./docs/
COPY static/ ./static/

# 数据目录（docker-compose 挂载卷）
ENV DATA_DIR=/data

EXPOSE 7860

CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860"]
