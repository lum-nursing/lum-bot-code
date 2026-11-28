FROM python:3.11-slim
WORKDIR /app
ENV HF_HUB_DISABLE_PROGRESS_BARS=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["python", "bot.py"]
