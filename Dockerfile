FROM python:3.12-slim

LABEL org.opencontainers.image.authors="jscblack@china" \
      org.opencontainers.image.source="https://github.com/jscblack/mimotion" \
      org.opencontainers.image.description="Self-hosted Zepp Life (Mi Motion) daily step updater for Unraid / Docker"

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data \
    HEARTBEAT_PATH=/tmp/.mimotion_heartbeat

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime \
    && echo "${TZ}" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY main.py /app/main.py
COPY config.example.json /app/config.example.json
COPY util /app/util

VOLUME ["/app/data"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, time, sys; p=os.environ.get('HEARTBEAT_PATH', '/tmp/.mimotion_heartbeat'); sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<180 else 1)"

ENTRYPOINT ["python", "-u", "/app/main.py"]
CMD ["daemon"]
