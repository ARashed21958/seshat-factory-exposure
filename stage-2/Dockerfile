FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PORT=8080 DATA_DIR=/data
WORKDIR /app
COPY app.py /app/app.py
RUN mkdir -p /data
CMD ["python", "-u", "/app/app.py"]
