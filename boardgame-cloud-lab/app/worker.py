import json
import logging
import os
import time
from datetime import datetime, timezone

import psycopg2
import redis

DB_CONFIG = {
    "dbname": os.getenv("POSTGRES_DB", "boardgames"),
    "user": os.getenv("POSTGRES_USER", "boardgame_user"),
    "password": os.getenv("POSTGRES_PASSWORD", ""),
    "host": os.getenv("POSTGRES_HOST", "db"),
    "port": int(os.getenv("POSTGRES_PORT", "5432")),
}
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_QUEUE = os.getenv("REDIS_QUEUE", "catalog_jobs")
logging.basicConfig(level="INFO", format="%(message)s")
log = logging.getLogger("catalog-worker")


def event(message, **extra):
    print(json.dumps({
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": "INFO",
        "service": "catalog-worker",
        "msg": message,
        **extra,
    }, ensure_ascii=False), flush=True)


def main():
    client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
    while True:
        try:
            item = client.brpop(REDIS_QUEUE, timeout=5)
            if item is None:
                continue
            job = json.loads(item[1])
            with psycopg2.connect(**DB_CONFIG) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE entries SET status = 'processed' WHERE id = %s",
                        (job["entry_id"],),
                    )
                conn.commit()
            event("job_processed", entry_id=job["entry_id"], title=job["title"])
        except (redis.RedisError, psycopg2.Error, KeyError, ValueError) as exc:
            event("job_failed", error_type=type(exc).__name__)
            time.sleep(2)


if __name__ == "__main__":
    main()
