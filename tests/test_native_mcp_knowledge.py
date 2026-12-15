"""Static schema/knowledge contracts and template projection."""
import pytest
from app.native_mcp.catalog import Operation, page, target_path
from app.native_mcp.knowledge import product_knowledge, schema_reference, _MODELS

@pytest.mark.parametrize("name", sorted(_MODELS))
def test_schema_is_exact_static_product_contract(name):
    result = schema_reference(name)
    assert result.name == name
    assert result.model_name == _MODELS[name].__name__
    assert result.json_schema == _MODELS[name].model_json_schema()
    assert result.executable is False
    assert result.complete_validation_contract is False
    assert len(result.model_dump_json().encode()) < 13000

def test_unknown_schema_denied():
    with pytest.raises(ValueError):
        schema_reference("unknown")

def test_knowledge_preserves_charter_contract():
    value = product_knowledge()
    assert value.execution_unit == "Stream"
    assert value.processing_unit == "Route"
    assert value.destination_first
    assert value.apply_requires_validated_revision
    assert not value.preview_sends_data
    assert not value.preview_advances_checkpoint
    assert not value.runtime_requires_mcp
    assert not value.write_tools_exposed
    assert set(value.schema_references) == set(_MODELS)

def test_template_projection_matches_existing_static_registry():
    from app.templates.registry import list_template_summaries
    rows = [r.model_dump() | {"connector_defaults":{"password":"FIXTURE"}, "description":"FIXTURE"} for r in list_template_summaries()]
    assert rows
    result = page(Operation.TEMPLATES, rows, 0, 100)
    assert result.total == len(rows)
    assert result.model_dump()["items"] == [
        {k:r[k] for k in ("template_id","source_type","auth_type")} for r in rows]
    assert "FIXTURE" not in result.model_dump_json()
    assert target_path(Operation.TEMPLATES,"/api/v1") == "/api/v1/templates/"

@pytest.mark.parametrize("bad", ["", "../template", "a"*129, "bad name"])
def test_template_id_validation(bad):
    with pytest.raises(ValueError):
        page(Operation.TEMPLATES,[dict(template_id=bad,source_type="HTTP_API_POLLING",auth_type="bearer")],0,1)
