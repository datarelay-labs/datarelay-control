"""Non-executable MCP connector planning and existing product builder parity."""
import pytest
from app.native_mcp.connector_plan import validate_http_connector_draft
from app.connectors.schemas import ConnectorCreate
from app.connectors.router import build_connector_source_for_create
from sqlalchemy import inspect

BASE = {"name":"fixture", "base_url":"https://api.example.com/v1"}

def test_valid_draft_uses_product_builder():
    result = validate_http_connector_draft(BASE)
    assert result.valid and result.code == "VALID_DRAFT"
    assert not result.persisted and not result.network_tested and not result.executable
    assert BASE["base_url"] not in result.model_dump_json()
    source = build_connector_source_for_create(ConnectorCreate(**BASE, auth_type="no_auth"), 7)
    assert inspect(source).transient and source.connector_id == 7
    assert source.config_json["base_url"] == BASE["base_url"]
    assert source.config_json["verify_ssl"] is True
    assert source.auth_json == {"auth_type":"no_auth"}

@pytest.mark.parametrize("patch", [
    {"name":" "}, {"name":123}, {"base_url":"not a url"}, {"base_url":"ftp://example.com"},
    {"base_url":"https://example.com:99999"}, {"base_url":"https://user:fixture@example.com"},
    {"base_url":"https://example.com?key=fixture"}, {"base_url":"https://example.com/#frag"},
    {"base_url":"https://example.com\\other"}, {"base_url":"https://%65xample.com"},
    {"auth_type":"bearer"}, {"source_type":"DATABASE_QUERY"}, {"connector_type":"remote_file"},
    {"bearer_token":"fixture-secret"}, {"common_headers":{"Authorization":"fixture-secret"}},
    {"http_proxy":"http://example.com"}, {"verify_ssl":False}, {"status":"RUNNING"},
    {"auth_health_check_interval":"15m"}, {"config_json":{}},
])
def test_reject_unsupported_or_invalid(patch):
    result = validate_http_connector_draft(BASE | patch)
    assert not result.valid and result.code == "INVALID_DRAFT"
    assert "fixture-secret" not in result.model_dump_json()

def test_product_host_validation_remains_authoritative():
    result = validate_http_connector_draft(BASE | {"base_url":"https://bad_host!"})
    assert not result.valid and result.code == "PRODUCT_VALIDATION_FAILED"

def test_builder_reused_by_existing_rest_creation():
    from unittest.mock import patch
    from app.connectors import router as connector_router
    # Actual route-level parity is covered by the existing Connector CRUD
    # regression; the pure planner must use the same function, not an alias
    # with separate implementation.
    from app.native_mcp import connector_plan
    assert connector_plan.build_connector_source_for_create is connector_router.build_connector_source_for_create
    with patch.object(connector_plan, "build_connector_source_for_create",
                      wraps=connector_router.build_connector_source_for_create) as builder:
        assert validate_http_connector_draft(BASE).valid
        builder.assert_called_once()
