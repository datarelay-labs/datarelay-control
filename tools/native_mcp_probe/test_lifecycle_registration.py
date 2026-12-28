"""Deferred full wire qualification starts with exact typed tool registration."""
import asyncio

import pytest
from mcp.server.mcpserver import MCPServer

from app.native_mcp.configuration_tools import register_reviewed_lifecycle_tools
from app.native_mcp.cross_product import HttpOnboardingCandidate, plan_http_onboarding
from app.native_mcp.connector_plan import HttpConnectorDraft


def test_explicit_reviewed_lifecycle_registration():
    async def unavailable(*args):
        raise RuntimeError("fixture provider")

    names = ("review_update", "review_rollback", "review_deployment",
             "update_topology", "rollback", "deploy", "run_reviewed",
             "read_deploy", "read_run", "read_rollback")
    providers = dict.fromkeys(names, unavailable)
    with pytest.raises(ValueError):
        register_reviewed_lifecycle_tools(MCPServer("missing"), **(providers | {"deploy": None}))
    server = MCPServer("registration-only")
    register_reviewed_lifecycle_tools(server, **providers)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {
        "review_topology_update", "review_configuration_rollback", "review_saved_deployment",
        "update_disabled_topology", "apply_configuration_rollback", "deploy_reviewed_stream",
        "run_reviewed_stream_once", "get_deploy_commit_receipt", "get_manual_run_outcome",
        "get_configuration_rollback_receipt",
    }
    for name, tool in tools.items():
        assert tool.annotations.read_only_hint == name.startswith(("review_", "get_"))
        assert tool.input_schema["type"] == "object"


def test_optional_cross_product_handoff_is_not_authority():
    connector = HttpConnectorDraft(name="fixture", base_url="https://fixture.invalid")
    for endpoint, code in (("/events", "REVIEW_CANDIDATE"), ("/../private", "CORRECT_CANDIDATE")):
        result = plan_http_onboarding(HttpOnboardingCandidate(connector=connector, endpoint=endpoint))
        assert result.code == code
        assert [step.product for step in result.steps] == ["Reach", "Control", "Link", "Control"]
        assert not any((result.reach_required, result.link_required,
                        result.external_call_performed, result.product_approval_verified,
                        result.persisted, result.network_tested, result.deploy_ready))
