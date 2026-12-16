FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs tor curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["python", "bot.py"]
