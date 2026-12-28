"""Seed only the fixed native fixture endpoints and the owned upload root."""
import os
from pathlib import Path
import runpy
import shutil
import paramiko
import psycopg2

ROOT = Path(__file__).resolve().parents[1] / "testing/source-e2e"


def main():
    root = Path(os.environ["DRC_NATIVE_SFTP_ROOT"]).resolve(strict=True)
    if os.environ.get("GDC_NATIVE_TEST_ONLY") != "1" or root.parent.parent != Path("/tmp") or not root.parent.name.startswith("drc-backend.") or root.name != "sftp" or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise RuntimeError("not an owned native fixture")
    with psycopg2.connect(os.environ["SOURCE_E2E_PG_FIXTURE_URL"]) as db:
        with db.cursor() as cur:
            cur.execute("SHOW data_directory")
            if Path(cur.fetchone()[0]) != root.parent / "query-data":
                raise RuntimeError("query fixture identity differs")
            cur.execute((ROOT / "seed.sql").read_text())
    db.close()
    if os.environ["SOURCE_E2E_MINIO_ENDPOINT"] != "http://127.0.0.1:59000":
        raise RuntimeError("S3 fixture endpoint differs")
    for key in ("ENDPOINT", "ACCESS_KEY", "SECRET_KEY", "BUCKET"):
        os.environ["MINIO_" + key] = os.environ["SOURCE_E2E_MINIO_" + key]
    runpy.run_path(str(ROOT / "seed-s3.py"), run_name="__main__")
    for name in ("e2e-remote.ndjson", "e2e-remote.csv"):
        shutil.copyfile(ROOT / name, root / "upload" / name)
    with paramiko.Transport(("127.0.0.1", 22222)) as transport:
        transport.connect(username="gdc", password="devlab123")
        with paramiko.SFTPClient.from_transport(transport) as sftp:
            assert sftp.stat("upload/e2e-remote.csv").st_size == (ROOT / "e2e-remote.csv").stat().st_size


if __name__ == "__main__":
    main()
