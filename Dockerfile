FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py bot.py ads.py terabox_resolver.py diskwala_resolver.py ./

ENV PORT=7860
EXPOSE 7860
CMD ["python", "app.py"]
