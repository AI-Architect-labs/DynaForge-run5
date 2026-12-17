FROM python:3.12-slim
WORKDIR /app
COPY server.py /app/server.py
RUN mkdir -p /data
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
CMD ["python", "/app/server.py"]
