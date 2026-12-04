"""Files waiting at the hub, kept in the project's bucket as well as on this server's disk.

In hub mode a file can wait hours for its turn, and the container that took it may be
replaced (a deploy) in the meantime; its disk goes with it. So once transcoded, each
job's file is also put in the environment's object storage (the S3_* variables xhostd
injects); a server granted a job whose file it does not have fetches it from there,
and the copy is deleted when the job ends. Copies a job never came back for are
deleted after KEEP_SECONDS.

Off (every call a no-op) where no bucket is configured: local mode and development.
"""

import asyncio
import logging
import os
import tempfile
import time
from typing import Optional

logger = logging.getLogger("transcribe_service.media_store")

BUCKET = os.environ.get("S3_BUCKET", "")
ENABLED = bool(BUCKET and os.environ.get("S3_ENDPOINT"))
PREFIX = "waiting/"
# Longer than the hub keeps a job waiting (a day) plus its run.
KEEP_SECONDS = 2 * 24 * 3600

_client = None


def _s3():
    global _client
    if _client is None:
        import boto3

        _client = boto3.client(
            "s3",
            endpoint_url=os.environ["S3_ENDPOINT"],
            aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
            region_name=os.environ.get("S3_REGION") or "us-east-1",
        )
    return _client


async def keep(job_id: str, path: str) -> bool:
    """Put the job's file in the bucket. Whether it is there; a failure is logged, and the
    job then lives only on this server's disk, as without a bucket."""
    if not ENABLED:
        return False
    try:
        await asyncio.to_thread(_s3().upload_file, path, BUCKET, PREFIX + job_id)
        return True
    except Exception as e:
        logger.error("Could not keep the file of job %s in the bucket: %r", job_id, e)
        return False


async def fetch(job_id: str) -> Optional[str]:
    """The job's file, from the bucket to a temporary file here; None if it is not there."""
    if not ENABLED:
        return None
    fd, path = tempfile.mkstemp(suffix=".opus")
    os.close(fd)
    try:
        await asyncio.to_thread(_s3().download_file, BUCKET, PREFIX + job_id, path)
        return path
    except Exception as e:
        os.unlink(path)
        logger.warning("No file for job %s in the bucket: %r", job_id, e)
        return None


async def forget(job_id: str):
    if not ENABLED:
        return
    try:
        await asyncio.to_thread(_s3().delete_object, Bucket=BUCKET, Key=PREFIX + job_id)
    except Exception as e:
        logger.warning("Could not delete the file of job %s from the bucket: %r", job_id, e)


def _sweep():
    cutoff = time.time() - KEEP_SECONDS
    stale = []
    for page in _s3().get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIX):
        stale += [o["Key"] for o in page.get("Contents", []) if o["LastModified"].timestamp() < cutoff]
    for i in range(0, len(stale), 1000):
        _s3().delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": k} for k in stale[i:i + 1000]]})
    return len(stale)


async def sweep():
    """Delete the copies no job came back for."""
    if not ENABLED:
        return
    try:
        n = await asyncio.to_thread(_sweep)
        if n:
            logger.info("Deleted %s file(s) no job came back for from the bucket", n)
    except Exception as e:
        logger.warning("Sweeping the bucket failed: %r", e)
