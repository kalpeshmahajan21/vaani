FROM python:3.12-slim

# ffmpeg turns any uploaded audio into 16 kHz WAV; libportaudio2 lets transcribe.py import sounddevice
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libportaudio2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY transcribe.py udhaar.py app.py cleanup_prompt.py ./
COPY templates ./templates
COPY static ./static

ENV PYTHONUNBUFFERED=1 VAANI_DATA_DIR=/app/web_data
EXPOSE 3000
# one worker so the credit book file has a single writer; threads keep the page responsive
CMD ["gunicorn", "--bind", "0.0.0.0:3000", "--workers", "1", "--threads", "4", "--timeout", "180", "app:app"]
