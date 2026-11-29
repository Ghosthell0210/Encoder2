FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg git p7zip-full unrar-free ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV DATA_DIR=/app/data \
    WORK_DIR=/app/temp_work \
    LINKS_DIR=/app/temp_links \
    WORKSPACE_DIR=/app/data/workspace

CMD ["python3", "supervisor.py"]
