import os
import time

import boto3
from botocore.client import Config as BotoConfig

endpoint = os.environ["MINIO_ENDPOINT"].rstrip("/")
access = os.environ["MINIO_ACCESS_KEY"]
secret = os.environ["MINIO_SECRET_KEY"]
bucket = os.environ["MINIO_BUCKET"]

session = boto3.session.Session(aws_access_key_id=access, aws_secret_access_key=secret, region_name="us-east-1")
client = session.client(
    "s3",
    endpoint_url=endpoint,
    use_ssl=endpoint.lower().startswith("https://"),
    config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
)

try:
    client.create_bucket(Bucket=bucket)
except Exception:
    pass

def put(key: str, body: bytes) -> None:
    client.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/octet-stream")


put(
    "e2e-s3/aaa.ndjson",
    b'{"id":"e2e-s3-a1","message":"aaa first","severity":"info"}\n',
)
time.sleep(0.05)
put(
    "e2e-s3/bbb.ndjson",
    b'{"id":"e2e-s3-b1","message":"bbb second","severity":"info"}\n',
)
put(
    "e2e-s3/mixed.ndjson",
    b'{"id":"e2e-s3-ok","message":"valid","severity":"low"}\nNOT_JSON_LINE\n{"id":"e2e-s3-ok2","message":"after skip","severity":"low"}\n',
)
put("e2e-s3/array.json", b'[{"id":"e2e-arr-1","message":"from array","severity":"info"}]')
put("e2e-s3/bad-only.ndjson", b"NOT_JSON_AT_ALL\n")
put("e2e-s3-strict/bad.ndjson", b"NOT_JSON_AT_ALL\n")
print(f"Seeded MinIO bucket s3://{bucket}/e2e-s3/ at {endpoint}")
