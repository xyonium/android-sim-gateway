# syntax=docker/dockerfile:1.7
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/data \
    PORT=8787

WORKDIR /app

# libportaudio2 → `import sounddevice` works inside the container (host audio
# bridge / Bluetooth HFP). The image ships no sound card and no /dev/snd, so the
# bridge still defaults to `loopback` or `disabled`; PortAudio only has to load.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libportaudio2 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
# Runtime deps only (requirements.txt tail is test-only; installed separately below)
RUN pip install --no-cache-dir \
        "fastapi==0.162.5" \
        "uvicorn[standard]==0.54.0" \
        "httpx==0.29.0" \
        "pydantic==2.14.4" \
        "aiortc==1.15.0" \
        "numpy==2.2.6" \
        "sounddevice==0.5.6"

COPY app ./app
COPY static ./static

# Non-root runtime user; /data is the only writable path (mounted volume)
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin gateway \
    && mkdir -p /data \
    && chown -R gateway:gateway /data /app

USER gateway
VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/api/v1/health', timeout=4).status == 200 else 1)"]

CMD ["python", "-m", "app"]
