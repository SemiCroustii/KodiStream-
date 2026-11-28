FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    KODI_DOWNLOADER_HOME=/data \
    KODI_DOWNLOADER_DOWNLOAD_DIR=/downloads

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt pyproject.toml README.md ./
RUN pip install --no-cache-dir -r requirements.txt

COPY kodi_downloader ./kodi_downloader
COPY examples ./examples
RUN pip install --no-cache-dir --no-deps .

RUN mkdir -p /data /downloads

EXPOSE 8765

VOLUME ["/data", "/downloads"]

CMD ["kodi-downloader", "serve", "--host", "0.0.0.0", "--port", "8765", "--no-browser"]
