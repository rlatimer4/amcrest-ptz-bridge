FROM python:3.11-slim

ARG VERSION=dev
ARG SOURCE_URL=https://github.com/gaming09/amcrest-ptz-bridge

LABEL org.opencontainers.image.title="Amcrest PTZ Bridge" \
      org.opencontainers.image.description="Local ONVIF-to-DVRIP pan/tilt bridge for Amcrest SmartHome cameras" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.licenses="MIT"

RUN pip install --no-cache-dir PyYAML==6.0.2 \
    && groupadd --gid 10001 bridge \
    && useradd --uid 10001 --gid bridge --no-create-home --home-dir /nonexistent bridge

WORKDIR /app
COPY bridge.py /app/bridge.py
COPY dvrip.py /app/dvrip.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LISTEN_PORT=18880

EXPOSE 18880/tcp

USER 10001:10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,urllib.request,yaml; cfg=os.environ.get('BRIDGE_CONFIG'); p=str(yaml.safe_load(open(cfg,encoding='utf-8'))['cameras'][0]['listen_port']) if cfg else os.environ.get('LISTEN_PORT','18880'); urllib.request.urlopen('http://127.0.0.1:'+p+'/health',timeout=3).read()"

CMD ["python", "/app/bridge.py"]
