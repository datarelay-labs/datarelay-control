# 032 Dev Validation Lab — S3 / DATABASE_QUERY / REMOTE_FILE expansion

## Purpose

Document **optional**, **isolated** development validation lab additions that continuously exercise `S3_OBJECT_POLLING`, `DATABASE_QUERY`, and `REMOTE_FILE_POLLING` without changing production configuration, platform startup defaults, or StreamRunner checkpoint semantics.

## Rules

- `ENABLE_DEV_VALIDATION_LAB` remains **`false`** by default (`app/config.py`) and in native installs.
- Fixture databases and SSH endpoints are **not** the platform catalog (`gdc` for the main API).
- Checkpoint updates remain **only after successful destination delivery** (no StreamRunner semantic changes).

## Feature flags

| Flag | Role |
| --- | --- |
| `ENABLE_DEV_VALIDATION_S3` | Seed + run `dev_lab_s3_object_polling` when MinIO credentials exist. |
| `ENABLE_DEV_VALIDATION_DATABASE_QUERY` | Seed + run DB query lab validations. |
| `ENABLE_DEV_VALIDATION_REMOTE_FILE` | Seed + run SFTP/SCP lab validations (passwords required). |
| `ENABLE_DEV_VALIDATION_PERFORMANCE` | Persist last perf snapshot JSON on continuous validation rows (smoke only). |

A development process enables these flags explicitly; `app/config.py` defaults them to **`false`**.

## Infrastructure

Local loopback fixtures only (MinIO, fixture PostgreSQL, SFTP), as provisioned by `scripts/test/native-source-fixtures.sh`.

## Seeds

Fixture seed data is applied by the native fixture provisioning (`scripts/test/native-source-seed.py`) after the fixtures are ready.
