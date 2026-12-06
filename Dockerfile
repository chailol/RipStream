FROM python:3.12-slim

# Install deno (default JS runtime for yt-dlp YouTube extraction) and ffmpeg
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

ENV DOWNLOAD_DIR=/downloads \
    DATA_DIR=/app/data \
    PORT=5056 \
    PYTHONUNBUFFERED=1

RUN mkdir -p /downloads /app/data

VOLUME ["/downloads"]
EXPOSE 5056

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-5056}"]
