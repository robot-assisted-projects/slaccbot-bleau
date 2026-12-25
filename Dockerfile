FROM node:24-bookworm-slim AS node
FROM python:3.13-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app

FROM node AS pi-install
RUN npm install --prefix /opt/pi --global --ignore-scripts --no-fund --no-audit @earendil-works/pi-coding-agent@1.10.0

FROM base AS pi
COPY --from=pi-install /opt/pi/ /opt/pi/
COPY --from=node /usr/local/bin/node /usr/local/bin/node
ENV PATH=/opt/pi/bin:$PATH
COPY bleau/proposal_limits.py bleau/
COPY workers/pi.py workers/http_worker.py workers/
USER 10001:10001
CMD ["python", "-m", "workers.pi"]

FROM base AS media
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY requirements-media.txt .
RUN pip install --no-cache-dir -r requirements-media.txt
COPY workers/media.py workers/threads_video.py workers/http_worker.py workers/
COPY bleau/links.py bleau/media_limits.py bleau/threads_media.py bleau/
USER 10001:10001
CMD ["python", "-m", "workers.media"]

FROM base AS proxy
COPY bleau/media_limits.py bleau/proposal_limits.py bleau/
COPY workers/proxy.py ./
USER 10001:10001
CMD ["python", "proxy.py"]

FROM base AS bot
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && install -d -o 10001 -g 10001 /state
COPY bleau/ bleau/
COPY listeners.toml .
USER 10001:10001
CMD ["python", "-m", "bleau"]
