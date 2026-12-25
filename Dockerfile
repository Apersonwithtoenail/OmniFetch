FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg aria2 ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir --upgrade yt-dlp yt-dlp-ejs mutagen

WORKDIR /app
COPY omnifetch.py /app/omnifetch.py

ENV HOST=0.0.0.0
ENV PORT=8080
ENV OMNIFETCH_DIR=/tmp/omnifetch_downloads

EXPOSE 8080
CMD ["python3", "/app/omnifetch.py", "--no-browser"]
