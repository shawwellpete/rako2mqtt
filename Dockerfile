FROM python:3.12-slim AS build

WORKDIR /build
COPY pyproject.toml ./
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip build \
 && python -m build --wheel \
 && ls dist/


FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/London

RUN groupadd -r app && useradd -r -g app -d /home/app -m app

COPY --from=build /build/dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm -f /tmp/*.whl

USER app
WORKDIR /home/app

# The bridge touches /tmp/rako2mqtt-heartbeat every 10s while an MQTT session
# is up (main.py beat()); a stale mtime means wedged or disconnected, not just
# "the process exists".
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import os,sys,time; sys.exit(0 if time.time()-os.stat('/tmp/rako2mqtt-heartbeat').st_mtime < 60 else 1)"]

ENTRYPOINT ["python", "-m", "rako2mqtt"]
CMD ["--config", "/config/rakomqtt.yaml"]
