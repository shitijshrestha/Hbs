
FROM python:3.11-slim

# Install system dependencies: FFmpeg, rclone and build tools
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    rclone \
    gcc \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy bot files
COPY . .

ENV PORT=10000

# Run Telegram bot
CMD ["python", "js.py"]
