"""A single base-route snapshot provides IDs and ordered destination names."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.dynamic_routing.dynamic_routing_service import (
    base_enabled_destination_ids,
    resolve_selected_destination_names,
)


def test_destination_names_and_ids_share_one_query():
    db = MagicMock()
    query = db.query.return_value.options.return_value.filter.return_value.order_by.return_value
    query.all.return_value = [
        SimpleNamespace(destination=SimpleNamespace(id=3, name="base-a", enabled=True)),
        SimpleNamespace(destination=SimpleNamespace(id=4, name="base-b", enabled=True)),
        SimpleNamespace(destination=SimpleNamespace(id=3, name="base-a", enabled=True)),
        SimpleNamespace(destination=SimpleNamespace(id=5, name="disabled", enabled=False)),
        SimpleNamespace(destination=None),
    ]
    batch = SimpleNamespace(matches=[
        SimpleNamespace(destination_id=3, destination_name="duplicate-id", destination_enabled=True),
        SimpleNamespace(destination_id=6, destination_name="base-b", destination_enabled=True),
        SimpleNamespace(destination_id=7, destination_name="dynamic-c", destination_enabled=True),
        SimpleNamespace(destination_id=8, destination_name="disabled-dynamic", destination_enabled=False),
    ])
    assert resolve_selected_destination_names(
        db, stream_id=1, enriched_events=[], batch_result=batch
    ) == ["base-a", "base-b", "dynamic-c"]
    assert db.query.call_count == 1
    assert query.all.call_count == 1
    assert base_enabled_destination_ids(db, 1) == {3, 4}
