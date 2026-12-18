"""Read-only optional profile admission in the exact prepared candidate.

No listener, schema DDL, registration, grant creation or product startup.
The installer sends the exact bounded operator configuration over stdin.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

from app.native_mcp.service import parse_install_config
from app.native_mcp.schema import check_installation


def check(raw, *, issuer, catalog, role, revision):
    from app.config import settings
    from app.database import engine
    config, _, _ = parse_install_config(raw)
    if config.issuer != issuer or not issuer.startswith("https://"):
        raise ValueError("MCP HTTPS authority differs")
    if (settings.APP_ENV != "production" or settings.REQUIRE_AUTH is not True
            or settings.AUTH_DEV_HEADER_TRUST is not False):
        raise ValueError("native authentication configuration differs")
    url = make_url(settings.DATABASE_URL)
    if engine.url != url or url.database != catalog or url.username != role:
        raise ValueError("native database target differs")
    if not (Path(__file__).resolve().parents[2] / "frontend/dist/mcp-consent.html").is_file():
        raise ValueError("built consent artifact missing")
    return {"configuration_sha256": hashlib.sha256(raw).hexdigest(),
            "issuer": issuer, **check_installation(engine, catalog=catalog, role=role, revision=revision)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("issuer", "catalog", "role", "revision"):
        parser.add_argument("--" + field, required=True)
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(8193)
        result = check(raw, **vars(args))
    except Exception:
        print("Control MCP installation admission refused", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
