import pytest

from app.connectors.schemas import ConnectorRead
from app.native_mcp.inventory import project_connector_inventory


def test_positive_projection_and_paging():
    rows = [ConnectorRead(id=i, name="secret-in-name", description="secret-in-description",
                          base_url="https://secret.example.invalid", common_headers={"X-Key": "secret"},
                          auth={"access_token": "secret"}, payload_preview="secret",
                          last_auth_error="secret", stream_count=3)
            for i in range(1, 102)]
    first = project_connector_inventory(rows, limit=100)
    assert first.total == 101 and first.next_offset == 100 and len(first.items) == 100
    assert first.items[0].model_dump() == {
        "id": 1, "connector_type": "generic_http", "source_type": "HTTP_API_POLLING",
        "source_id": None, "stream_count": 3,
    }
    assert "secret" not in first.model_dump_json()
    last = project_connector_inventory(rows, offset=first.next_offset)
    assert len(last.items) == 1 and last.items[0].id == 101 and last.next_offset is None


@pytest.mark.parametrize("kw", [{"limit": 0}, {"limit": 101}, {"limit": True},
                                {"offset": -1}, {"offset": "0"}, {"offset": 1000001}])
def test_bounds(kw):
    with pytest.raises(ValueError):
        project_connector_inventory([], **kw)
