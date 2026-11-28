FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    KODISTREAM_HOME=/data \
    KODISTREAM_DOWNLOAD_DIR=/downloads

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt pyproject.toml README.md ./
RUN pip install --no-cache-dir -r requirements.txt

COPY kodistream ./kodistream
COPY examples ./examples
RUN pip install --no-cache-dir --no-deps .

RUN mkdir -p /data /downloads

EXPOSE 8765

VOLUME ["/data", "/downloads"]

CMD ["kodistream", "serve", "--host", "0.0.0.0", "--port", "8765", "--no-browser"]
