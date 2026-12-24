import json
import logging
import os
import socket
import uuid
from datetime import datetime, timezone

import boto3
import psycopg2
import redis
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, jsonify, request
from psycopg2.extras import RealDictCursor

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024

INSTANCE_ID = os.getenv("INSTANCE_ID", socket.gethostname())
SERVICE_NAME = os.getenv("SERVICE_NAME", "boardgame-catalog")
DB_CONFIG = {
    "dbname": os.getenv("POSTGRES_DB", "boardgames"),
    "user": os.getenv("POSTGRES_USER", "boardgame_user"),
    "password": os.getenv("POSTGRES_PASSWORD", ""),
    "host": os.getenv("POSTGRES_HOST", "db"),
    "port": int(os.getenv("POSTGRES_PORT", "5432")),
}
S3_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://minio:9000")
S3_ACCESS_KEY = os.getenv("MINIO_ROOT_USER", "")
S3_SECRET_KEY = os.getenv("MINIO_ROOT_PASSWORD", "")
S3_BUCKET = os.getenv("MINIO_BUCKET", "boardgame-files")
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_QUEUE = os.getenv("REDIS_QUEUE", "catalog_jobs")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(message)s")
logger = logging.getLogger("boardgame-catalog")

s3 = boto3.client(
    "s3",
    endpoint_url=S3_ENDPOINT,
    aws_access_key_id=S3_ACCESS_KEY,
    aws_secret_access_key=S3_SECRET_KEY,
    region_name="us-east-1",
)
queue = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)


def log_event(level, message, **extra):
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "instance": INSTANCE_ID,
        "service": SERVICE_NAME,
        "msg": message,
        **extra,
    }
    getattr(logger, level.lower(), logger.info)(json.dumps(record, ensure_ascii=False))


def db_connection():
    return psycopg2.connect(**DB_CONFIG)


def init_db():
    with db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS entries (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    file_key TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)
        conn.commit()


@app.get("/health")
def health():
    try:
        with db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        s3.head_bucket(Bucket=S3_BUCKET)
        queue.ping()
        return jsonify({"status": "ok", "service": SERVICE_NAME, "instance": INSTANCE_ID}), 200
    except Exception as exc:
        log_event("warning", "health_check_failed", error_type=type(exc).__name__)
        return jsonify({"status": "unavailable", "instance": INSTANCE_ID}), 503


@app.get("/entries")
def list_entries():
    init_db()
    with db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id, title, category, description, file_key, file_name,
                       status, created_at
                FROM entries ORDER BY id DESC
            """)
            rows = cur.fetchall()
    for row in rows:
        row["created_at"] = row["created_at"].isoformat()
    return jsonify({"instance": INSTANCE_ID, "entries": rows})


@app.post("/entries")
def create_entry():
    title = request.form.get("title", "").strip()
    category = request.form.get("category", "").strip()
    description = request.form.get("description", "").strip()
    uploaded = request.files.get("file")

    if not title or not category or uploaded is None or not uploaded.filename:
        return jsonify({"error": "Нужны title, category и файл в поле file"}), 400

    original_name = os.path.basename(uploaded.filename)
    object_key = f"{uuid.uuid4().hex}_{original_name}"

    try:
        s3.upload_fileobj(uploaded, S3_BUCKET, object_key)
        init_db()
        with db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO entries (title, category, description, file_key, file_name)
                    VALUES (%s, %s, %s, %s, %s) RETURNING id
                """, (title, category, description, object_key, original_name))
                entry_id = cur.fetchone()[0]
            conn.commit()

        job = {"entry_id": entry_id, "title": title, "file_key": object_key}
        queue.lpush(REDIS_QUEUE, json.dumps(job, ensure_ascii=False))
        log_event("info", "entry_created", entry_id=entry_id)
        return jsonify({
            "id": entry_id,
            "instance": INSTANCE_ID,
            "status": "queued",
            "file_key": object_key,
        }), 201
    except (BotoCoreError, ClientError, psycopg2.Error, redis.RedisError) as exc:
        log_event("error", "entry_creation_failed", error_type=type(exc).__name__)
        return jsonify({"error": "Не удалось сохранить запись или поставить задачу"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
