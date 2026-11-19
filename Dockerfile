FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y \
    build-essential \
    gcc \
    g++ \
    pkg-config \
    ffmpeg \
    libcairo2-dev \
    libpango1.0-dev \
    fonts-dejavu-core \
    cm-super \
    dvisvgm \
    texlive-fonts-recommended \
    texlive-latex-base \
    texlive-latex-extra \
    texlive-science \
    wget \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py job_queue.py bytelearn_kit.py entrypoint.sh ./

# Renderer must run as a single process/container because the FIFO queue is in-process.
RUN useradd --create-home --home-dir /home/renderer --uid 1000 --shell /usr/sbin/nologin renderer \
    && mkdir -p /app/media /app/job_queue /home/renderer/.texlive \
    && chown -R renderer:renderer /app /home/renderer \
    && chmod +x entrypoint.sh

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app
ENV PORT=8000
ENV HOME=/home/renderer
ENV TEXMFVAR=/home/renderer/.texlive
ENV TMPDIR=/tmp

USER renderer

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=5 \
    CMD python -c "import os, urllib.request; port=os.getenv('PORT','8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health').read()"

ENTRYPOINT ["./entrypoint.sh"]
