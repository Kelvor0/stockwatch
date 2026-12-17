FROM python:3.12-slim
WORKDIR /app
COPY . .
ENV HOST=0.0.0.0 PORT=8080 DB_PATH=/data/stockwatch.db
VOLUME /data
EXPOSE 8080
CMD ["python", "run.py"]
