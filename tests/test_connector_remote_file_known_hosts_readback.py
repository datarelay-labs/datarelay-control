"""BFS F-902: the SFTP edit form reads back the public known-hosts text.

Without the read-back the edit form showed an empty field, and an unchanged Save
erased the stored host key, so a strict-policy connector stopped working.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from app.connectors.router import _serialize

HOST_LINE = "[127.0.0.1]:22222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForReadBackTest"


def _rows(config: dict) -> tuple[SimpleNamespace, SimpleNamespace]:
    now = datetime.now(UTC)
    connector = SimpleNamespace(
        id=11,
        name="sftp",
        description=None,
        product_group=None,
        status="RUNNING",
        created_at=now,
        updated_at=now,
    )
    source = SimpleNamespace(
        id=21,
        connector_id=11,
        source_type="REMOTE_FILE_POLLING",
        config_json=config,
        auth_json={"auth_type": "no_auth"},
        enabled=True,
        created_at=now,
        updated_at=now,
    )
    return connector, source


def test_remote_file_read_returns_known_hosts_text_and_masks_secrets() -> None:
    connector, source = _rows(
        {
            "connector_type": "remote_file",
            "protocol": "sftp",
            "host": "127.0.0.1",
            "port": 22222,
            "username": "gdc",
            "known_hosts_policy": "strict",
            "private_key": "PRIVATE-KEY-MATERIAL",
            "known_hosts_text": HOST_LINE,
        }
    )
    read = _serialize(connector, source, 0)
    assert read.known_hosts_configured is True
    assert read.known_hosts_text == HOST_LINE
    assert "PRIVATE-KEY-MATERIAL" not in read.model_dump_json()


def test_remote_file_read_without_known_hosts_text() -> None:
    connector, source = _rows(
        {
            "connector_type": "remote_file",
            "protocol": "sftp",
            "host": "127.0.0.1",
            "port": 22222,
            "username": "gdc",
            "known_hosts_policy": "accept_new",
            "password": "pw",
        }
    )
    read = _serialize(connector, source, 0)
    assert read.known_hosts_configured is False
    assert read.known_hosts_text is None
