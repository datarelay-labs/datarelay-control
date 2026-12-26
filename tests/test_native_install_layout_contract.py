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
    assert env["GDC_UPSTREAM_API_HOST"] == "127.0.0.1"
    assert env["GDC_UPSTREAM_API_PORT"] == "18000"
    assert not {key for key in env if key.endswith("_CONTAINER_PATH") or key.startswith("GDC_UPSTREAM_UI_")}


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
from app.runners.stream_runtime_lock import lock_directory, try_acquire, release
from app.platform_admin.nginx_runtime import _resolve_conf_path
from app.platform_admin.cleanup_service import _resolve_backup_dirs
from app.db.partition_archive import PartitionArchiveTarget, export_partition_placeholder
assert Path.cwd() == Path("/")
assert installed_plugins_root() == Path(os.environ["GDC_PLUGINS_DIR"])
assert _resolve_conf_path() == Path(os.environ["GDC_NGINX_CONF_PATH"])
assert _resolve_backup_dirs() == [Path(os.environ["GDC_BACKUP_TEMP_DIRS"])]
assert lock_directory() == Path(os.environ["GDC_STREAM_RUN_LOCK_DIR"])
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


def test_systemd_service_contract():
    import configparser
    units = ROOT / "packaging/native/systemd"
    base = "/opt/datarelay-control/current"
    for name in ("api", "scheduler", "migrate"):
        config = configparser.ConfigParser(interpolation=None, strict=False)
        config.read(units / f"datarelay-control-{name}.service")
        service = config["Service"]
        expected = {
            "User": "datarelay-control", "Group": "datarelay-control",
            "WorkingDirectory": base, "EnvironmentFile": "/etc/datarelay-control/datarelay-control.env",
            "NoNewPrivileges": "yes", "ProtectSystem": "strict",
            "ReadWritePaths": "/var/lib/datarelay-control /run/datarelay-control" + (
                " -/etc/datarelay-control/nginx-apply"
                if name == "api" else ""),
            "InaccessiblePaths": "/var/lib/datarelay-control/backups /var/lib/datarelay-control/install-state.json",
            "PrivateTmp": "yes", "ProtectHome": "yes", "PrivateDevices": "yes",
            "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes",
            "ProtectKernelLogs": "yes", "ProtectControlGroups": "yes",
            "RestrictSUIDSGID": "yes", "LockPersonality": "yes",
            "RestrictRealtime": "yes", "RestrictNamespaces": "yes",
            "SystemCallArchitectures": "native", "CapabilityBoundingSet": "",
            "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6 AF_NETLINK", "UMask": "0027",
        }
        for key, value in expected.items():
            assert service[key] == value, (name, key)
        assert "datarelay-control-validate-env" in service["ExecStartPre"]
        assert "RuntimeDirectory" not in service
        assert "MemoryDenyWriteExecute" not in service
        assert "postgresql@" not in (units / f"datarelay-control-{name}.service").read_text()
    api = (units / "datarelay-control-api.service").read_text()
    assert "GDC_ENABLE_IN_PROCESS_SCHEDULER=false" in api
    assert "--host 127.0.0.1" in api and "--no-proxy-headers" in api
    assert "TimeoutStartSec=120" in api and "/health/live 110" in api
    scheduler = (units / "datarelay-control-scheduler.service").read_text()
    assert "GDC_DB_POOL_SIZE=8 GDC_DB_MAX_OVERFLOW=8 MALLOC_ARENA_MAX=2" in scheduler
    assert " -m app.scheduler.standalone" in scheduler
    migration = (units / "datarelay-control-migrate.service").read_text()
    assert "Type=oneshot" in migration
    assert migration.index("alembic upgrade head") < migration.index("app.db.seed --platform-admin-only")
    assert "Conflicts=" not in migration and "[Install]" not in migration
    target = (units / "datarelay-control.target").read_text()
    assert "datarelay-control-migrate" not in target
    assert "Wants=datarelay-control-api.service datarelay-control-scheduler.service datarelay-control-nginx-apply.path" in target
    watcher = (units / "datarelay-control-nginx-apply.path").read_text()
    assert "DirectoryNotEmpty=/etc/datarelay-control/nginx-apply/requests" in watcher
    assert "PartOf=datarelay-control.target" in watcher
    helper = (units / "datarelay-control-nginx-apply.service").read_text()
    assert "ReadWritePaths=/etc/datarelay-control/nginx-apply\n" in helper and "User=root" in helper
    # nginx -t opens listener sockets; the helper must allow IP families.
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n" in helper
    assert "postgresql@16-drcontrol.service" in (units / "dedicated-postgres.conf").read_text()


def test_unit_owned_env_rejected_by_common_parser():
    from scripts.release.bootstrap_env_secrets import parse_native_env, UNIT_OWNED_KEYS
    import pytest
    assert not UNIT_OWNED_KEYS.intersection(read_template())
    for key in UNIT_OWNED_KEYS:
        with pytest.raises(ValueError, match="unit-owned env"):
            parse_native_env(f"{key}=fixture")


def test_liveness_wait_with_real_loopback_http():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    import importlib.machinery
    import importlib.util
    import pytest

    helper = ROOT / "packaging/native/libexec/datarelay-control-wait-health"
    loader = importlib.machinery.SourceFileLoader("native_health_wait", str(helper))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    class Handler(BaseHTTPRequestHandler):
        good = False
        def do_GET(self):
            self.send_response(200 if self.good else 503)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}' if self.good else b'{"status":"not_ready"}')
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/health/live"
        assert not module.wait_live(url, 0.15)
        Handler.good = True
        assert module.wait_live(url, 1)
        with pytest.raises(ValueError):
            module.wait_live("http://example.invalid:80/health/live", 1)
        with pytest.raises(ValueError):
            module.wait_live(url, 111)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_service_env_validator_accepts_template_and_rejects_invalid_values():
    import importlib.machinery
    import importlib.util
    import pytest
    loader = importlib.machinery.SourceFileLoader("native_env_validator", str(
        ROOT / "packaging/native/libexec/datarelay-control-validate-env"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    original = TEMPLATE.read_text()
    module.validate(original)
    for old, new in (
        ("GDC_UPSTREAM_API_PORT=18000", "GDC_UPSTREAM_API_PORT=0"),
        ("GDC_UPSTREAM_API_PORT=18000", "GDC_UPSTREAM_API_PORT=65536"),
        ("GDC_UVICORN_WORKERS=2", "GDC_UVICORN_WORKERS=0"),
        ("GDC_UVICORN_WORKERS=2", "GDC_UVICORN_WORKERS=129"),
        ("GDC_UVICORN_WORKERS=2", "GDC_UVICORN_WORKERS=two"),
    ):
        with pytest.raises(ValueError):
            module.validate(original.replace(old, new))
    with pytest.raises(ValueError, match="unit-owned"):
        module.validate(original + "\nGDC_ENABLE_IN_PROCESS_SCHEDULER=true\n")
