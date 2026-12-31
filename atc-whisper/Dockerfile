FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

ENV WHISPER_MODEL=base.en \
    WHISPER_THREADS=4 \
    RADAR_URL=http://192.168.1.79:8080 \
    PORT=8090

EXPOSE 8090
CMD ["python3", "app.py"]
