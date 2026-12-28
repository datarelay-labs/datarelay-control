"""Explicit read catalog contracts without an MCP SDK dependency."""
import pytest
from app.native_mcp.catalog import Operation, page, target_path, capabilities, supported_types

@pytest.mark.parametrize("op,row", [
    (Operation.CONNECTORS, dict(id=1, connector_type="generic_http", source_type="HTTP_API_POLLING", source_id=2, stream_count=1)),
    (Operation.SOURCES, dict(id=2, connector_id=1, source_type="HTTP_API_POLLING", enabled=True)),
    (Operation.STREAMS, dict(id=3, connector_id=1, source_id=2, enabled=True, polling_interval=60)),
    (Operation.DESTINATIONS, dict(id=4, destination_type="WEBHOOK_POST", enabled=True)),
    (Operation.ROUTES, dict(id=5, stream_id=3, destination_id=4, enabled=True, failure_policy="LOG_AND_CONTINUE")),
])
def test_positive_fields_only(op, row):
    rows = [dict(row, name="SECRET", auth_json={"password":"SECRET"}, config_json={"token":"SECRET"}, updated_at="SECRET")]
    out = page(op, rows, 0, 1)
    assert out.model_dump() == {"items":[row], "total":1, "next_offset":None}
    assert "SECRET" not in out.model_dump_json()

def test_paging_and_invalid_operation():
    rows = [dict(id=i, connector_id=1, source_type="HTTP_API_POLLING", enabled=True) for i in range(101)]
    assert page(Operation.SOURCES, rows, 0, 100).next_offset == 100
    assert page(Operation.SOURCES, rows, 100, 100).next_offset is None
    for offset, limit in [(-1,1),(0,0),(0,101),(True,1),(0,True)]:
        with pytest.raises(ValueError):
            page(Operation.SOURCES, rows, offset, limit)
    with pytest.raises(ValueError):
        target_path("/admin/users", "/api/v1")
    with pytest.raises(ValueError):
        page(Operation.IDENTITY, rows, 0, 1)

def test_capabilities_are_not_mutation_grants():
    data = dict(authenticated=True, must_change_password=False, role="ADMINISTRATOR", username="SECRET",
                capabilities=dict(workspace_mutations=True, runtime_stream_control=True, governance_read=True, governance_mutations=True, admin_user_management=True))
    result = capabilities(data)
    assert result.workspace_mutations and not result.configuration_mutations_exposed
    assert "SECRET" not in result.model_dump_json() and "admin_user_management" not in result.model_dump()
    for changed in [dict(authenticated=False),dict(must_change_password=True),dict(role="UNKNOWN"),dict(authenticated=1)]:
        with pytest.raises(ValueError):
            capabilities(data | changed)

def test_schema_vocabulary_from_product():
    from typing import get_args
    from app.connectors.schemas import AuthType, SourceType, ConnectorType
    from app.destinations.schemas import DestinationTypeLiteral
    from app.routes.schemas import RouteFailurePolicy
    types = supported_types()
    assert types.model_dump() == dict(connector_types=list(get_args(ConnectorType)),
        source_types=list(get_args(SourceType)), auth_types=list(get_args(AuthType)),
        destination_types=list(get_args(DestinationTypeLiteral)), route_failure_policies=list(get_args(RouteFailurePolicy)))


def test_backend_page_requires_exact_bounded_result():
    from app.native_mcp.catalog import ProviderPage, page_from_backend
    row = dict(id=3,connector_id=1,source_type="HTTP_API_POLLING",enabled=True)
    result = page_from_backend(Operation.SOURCES, ProviderPage([row],5),2,1)
    assert result.total == 5 and result.next_offset == 3
    assert result.items[0].id == 3
    assert page_from_backend(Operation.SOURCES,ProviderPage([],5),5,1).next_offset is None
    for bad in ([row],ProviderPage([row,row],5),ProviderPage([],5),
                ProviderPage([row],0),ProviderPage([row],True),ProviderPage([row],-1)):
        with pytest.raises(ValueError):
            page_from_backend(Operation.SOURCES,bad,2,1)
    with pytest.raises(ValueError):
        page_from_backend(Operation.SOURCES,ProviderPage([row],1),0,None)


@pytest.mark.parametrize("offset,limit", [(True,1),(-1,1),(1000001,1),(0,0),(0,101),(1,None),(0,True)])
def test_catalog_page_rejects_invalid_bounds(offset, limit):
    from app.catalog_pagination import CatalogPage
    with pytest.raises(ValueError):
        CatalogPage(offset,limit)
