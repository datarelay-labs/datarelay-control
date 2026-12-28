"""Tests for unknown field pass-through (native Rust data plane)."""

from __future__ import annotations

from app.runtime.dataplane import (
    build_residual_after_mapping,
    merge_unknown_field_pass_through,
)


def test_merge_unknown_field_pass_through_top_level() -> None:
    event = {"user": "aaa", "email": "aaa@test.com", "phone": "010"}
    mapped = {"user": "aaa", "email": "aaa@test.com"}
    out = merge_unknown_field_pass_through(event, mapped, ("$.user", "$.email"))
    assert out == {"user": "aaa", "email": "aaa@test.com", "phone": "010"}


def test_nested_sibling_pass_through() -> None:
    event = {"user": {"name": "aaa", "department": "sales"}}
    mapped = {"user_name": "aaa"}
    out = merge_unknown_field_pass_through(event, mapped, ("$.user.name",))
    assert out == {"user_name": "aaa", "user": {"department": "sales"}}


def test_array_element_partial_pass_through() -> None:
    event = {"items": [{"id": 1, "tag": "a"}, {"id": 2, "tag": "b"}]}
    mapped = {"first_tag": "a"}
    out = merge_unknown_field_pass_through(event, mapped, ("$.items[0].tag",))
    assert out == {
        "first_tag": "a",
        "items": [{"id": 1}, {"id": 2, "tag": "b"}],
    }


def test_build_residual_after_mapping() -> None:
    event = {"user": {"name": "aaa", "department": "sales"}, "email": "e@test.com"}
    residual = build_residual_after_mapping(event, ("$.user.name", "$.email"))
    assert residual == {"user": {"department": "sales"}}


def test_merge_preserves_mapped_output_on_conflict() -> None:
    event = {"user": {"name": "aaa", "department": "sales"}}
    mapped = {"user": {"name": "mapped"}}
    out = merge_unknown_field_pass_through(event, mapped, ("$.user.name",))
    assert out == {"user": {"name": "mapped", "department": "sales"}}
