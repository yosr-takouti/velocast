"""Batch prediction jobs on SQS and S3.

A job is submitted by writing its input rows to S3 and sending a small
message to SQS that points at them, which keeps messages far below the
256 KB SQS limit whatever the job size. Workers read the message, write the
results next to the input and delete the message. A message that fails
three times lands in the dead-letter queue (configured in Terraform).

S3 layout, under VELOCAST_BATCH_PREFIX (default "batch/"):
    inputs/<job_id>.parquet
    results/<job_id>.parquet
    errors/<job_id>.json      input that can never succeed (bad schema)
"""

from __future__ import annotations

import io
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pandas as pd


@dataclass(frozen=True)
class BatchConfig:
    queue_url: str
    bucket: str
    prefix: str = "batch/"
    region: str = "ca-central-1"

    @classmethod
    def from_env(cls) -> BatchConfig | None:
        queue = os.getenv("VELOCAST_QUEUE_URL")
        bucket = os.getenv("VELOCAST_BATCH_BUCKET")
        if not queue or not bucket:
            return None
        return cls(
            queue_url=queue,
            bucket=bucket,
            prefix=os.getenv("VELOCAST_BATCH_PREFIX", "batch/"),
            region=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "ca-central-1")),
        )

    def key(self, kind: str, job_id: str) -> str:
        ext = "json" if kind == "errors" else "parquet"
        return f"{self.prefix}{kind}/{job_id}.{ext}"


def clients(cfg: BatchConfig):
    import boto3

    return boto3.client("sqs", region_name=cfg.region), boto3.client("s3", region_name=cfg.region)


def put_parquet(s3, bucket: str, key: str, df: pd.DataFrame) -> None:
    buf = io.BytesIO()
    df.to_parquet(buf, index=False)
    s3.put_object(Bucket=bucket, Key=key, Body=buf.getvalue())


def get_parquet(s3, bucket: str, key: str) -> pd.DataFrame:
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    return pd.read_parquet(io.BytesIO(body))


def exists(s3, bucket: str, key: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise


def submit(cfg: BatchConfig, sqs, s3, rows: pd.DataFrame) -> str:
    job_id = uuid.uuid4().hex
    put_parquet(s3, cfg.bucket, cfg.key("inputs", job_id), rows)
    sqs.send_message(
        QueueUrl=cfg.queue_url,
        MessageBody=json.dumps({
            "job_id": job_id,
            "input_key": cfg.key("inputs", job_id),
            "rows": len(rows),
            "submitted_at": datetime.now(UTC).isoformat(),
        }),
    )
    return job_id


def status(cfg: BatchConfig, s3, job_id: str) -> dict:
    result_key = cfg.key("results", job_id)
    if exists(s3, cfg.bucket, result_key):
        url = s3.generate_presigned_url(
            "get_object", Params={"Bucket": cfg.bucket, "Key": result_key}, ExpiresIn=3600
        )
        return {"job_id": job_id, "status": "done",
                "result_uri": f"s3://{cfg.bucket}/{result_key}", "download_url": url}
    error_key = cfg.key("errors", job_id)
    if exists(s3, cfg.bucket, error_key):
        body = json.loads(s3.get_object(Bucket=cfg.bucket, Key=error_key)["Body"].read())
        return {"job_id": job_id, "status": "failed", "error": body.get("error")}
    if exists(s3, cfg.bucket, cfg.key("inputs", job_id)):
        return {"job_id": job_id, "status": "pending"}
    return {"job_id": job_id, "status": "unknown"}
