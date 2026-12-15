"""Native path layout contract, independent of host installation."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "packaging/native/env/datarelay-control.env.template"
TMPFILES = ROOT / "packaging/native/tmpfiles/datarelay-control.conf"
PATH_VALUES = {
    "GDC_PLUGINS_DIR": "/var/lib/datarelay-control/plugins",
    "GDC_TLS_CERT_PATH": "/var/lib/datarelay-control/tls/server.crt",
    "GDC_TLS_KEY_PATH": "/var/lib/datarelay-control/tls/server.key",
    "GDC_NGINX_TLS_CERT_CONTAINER_PATH": "/var/lib/datarelay-control/tls/server.crt",
    "GDC_NGINX_TLS_KEY_CONTAINER_PATH": "/var/lib/datarelay-control/tls/server.key",
    "GDC_NGINX_CONF_PATH": "/etc/nginx/conf.d/datarelay-control.conf",
    "GDC_BACKUP_TEMP_DIRS": "/var/lib/datarelay-control/backup-temp",
    "GDC_PARTITION_ARCHIVE_DIR": "/var/lib/datarelay-control/archive",
    "GDC_STREAM_RUN_LOCK_DIR": "/run/datarelay-control/locks",
    "GDC_RUNTIME_DIR": "/run/datarelay-control/runtime",
    "GDC_PLATFORM_ENV_PATH": "/etc/datarelay-control/datarelay-control.env",
    "TMPDIR": "/run/datarelay-control/tmp",
}


def read_template():
    return dict(line.split("=", 1) for raw in TEMPLATE.read_text().splitlines()
                if (line := raw.strip()) and not line.startswith("#"))


def test_native_absolute_paths_and_unit_owned_settings():
    env = read_template()
    assert {key: env[key] for key in PATH_VALUES} == PATH_VALUES
    assert all(Path(env[key]).is_absolute() for key in PATH_VALUES)
    assert not set(env) & {
        "GDC_ENABLE_IN_PROCESS_SCHEDULER", "GDC_DB_POOL_SIZE", "GDC_DB_MAX_OVERFLOW",
        "MALLOC_ARENA_MAX", "DATABASE_URL", "SECRET_KEY", "JWT_SECRET_KEY",
        "ENCRYPTION_KEY", "GDC_PROTECTION_HASH_SALT",
    }
    assert env["GDC_UPSTREAM_API_HOST"] == env["GDC_UPSTREAM_UI_HOST"] == "127.0.0.1"
    assert env["GDC_UPSTREAM_API_PORT"] == env["GDC_UPSTREAM_UI_PORT"] == "18000"


def test_shared_tmpfiles_directories():
    rows = [line.split() for line in TMPFILES.read_text().splitlines()
            if line.strip() and not line.startswith("#")]
    expected = {
        "/run/datarelay-control": "0750",
        "/run/datarelay-control/locks": "0750",
        "/run/datarelay-control/runtime": "0750",
        "/run/datarelay-control/tmp": "0700",
    }
    assert {row[1]: row[2] for row in rows} == expected
    assert all(row[0] == "d" and row[3:] == ["datarelay-control", "datarelay-control", "-"] for row in rows)


def test_absolute_paths_work_from_root_cwd(tmp_path):
    # Relocate the exact template into a private test root. No service, real
    # configuration, operator database or production directory is touched.
    env = dict(os.environ)
    env.update(read_template())
    for key, path in PATH_VALUES.items():
        env[key] = str(tmp_path / path.lstrip("/"))
    env.update(APP_ENV="development", PYTHONPATH=str(ROOT),
               DATABASE_URL="postgresql://fixture:fixture@127.0.0.1:1/gdc_pytest",
               ENABLE_DEV_VALIDATION_LAB="false")
    env.pop("GDC_CONNECTORS_CACHE_EPOCH_PATH", None)
    for key in ("GDC_RUNTIME_DIR", "GDC_STREAM_RUN_LOCK_DIR", "GDC_BACKUP_TEMP_DIRS", "TMPDIR"):
        path = Path(env[key])
        path.mkdir(parents=True, mode=0o750)
        path.chmod(0o750)
    script = r"""
import os
import stat
import tempfile
from pathlib import Path
from datetime import date
from app.config import settings
from app.connectors_registry.roots import installed_plugins_root
from app.connectors.read_cache import _epoch_path, publish_connectors_catalog_epoch
from app.runners.stream_runtime_lock import _lock_dir, try_acquire, release
from app.platform_admin.nginx_runtime import _resolve_conf_path
from app.platform_admin.cleanup_service import _resolve_backup_dirs
from app.db.partition_archive import PartitionArchiveTarget, export_partition_placeholder
assert Path.cwd() == Path("/")
assert installed_plugins_root() == Path(os.environ["GDC_PLUGINS_DIR"])
assert _resolve_conf_path() == Path(os.environ["GDC_NGINX_CONF_PATH"])
assert _resolve_backup_dirs() == [Path(os.environ["GDC_BACKUP_TEMP_DIRS"])]
assert _lock_dir() == Path(os.environ["GDC_STREAM_RUN_LOCK_DIR"])
assert try_acquire("layout", 1)
release("layout", 1)
assert _epoch_path().parent == Path(os.environ["GDC_RUNTIME_DIR"])
publish_connectors_catalog_epoch()
assert _epoch_path().is_file()
assert stat.S_IMODE(_epoch_path().parent.stat().st_mode) == 0o750
with tempfile.NamedTemporaryFile() as f:
    assert Path(f.name).parent == Path(os.environ["TMPDIR"])
t = PartitionArchiveTarget("delivery_logs", "delivery_logs_2026_01", date(2026,1,1),
    date(2026,2,1), 0, "")
out = export_partition_placeholder(None, t)
assert out.export_path == str(Path(os.environ["GDC_PARTITION_ARCHIVE_DIR"]) / "delivery_logs_2026_01.dump")
assert out.status == "dry_run"
assert not Path(out.export_path).exists()
"""
    result = subprocess.run([sys.executable, "-c", script], env=env, cwd="/",
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
