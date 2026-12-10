FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend ./backend
ENV PORT=8080
# one process: every night's state lives in memory
CMD exec uvicorn backend.main:app --host 0.0.0.0 --port ${PORT} --workers 1
