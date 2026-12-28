"""Protected values never leave in clear, whatever the settings around them (BFS run 28).

Every case seeds a Stream, runs events through the real runner and captures what a destination
receives. One generic check covers all cases: the raw card number and e-mail address must not be
anywhere in the captured output, in held or replayable payloads, or in the preview, and the
preview must show the event that is delivered.

The cases are chosen so that every two settings meet at least once (``_pairwise``), plus each
combination that a finding of BFS run 28 names (``_FINDINGS``).
"""

from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database import get_db
from app.destinations.adapters.registry import DestinationAdapterRegistry
from app.enrichments.models import Enrichment
from app.main import app
from app.mappings.models import Mapping
from app.protection.models import StreamPolicyRule, StreamProtectionRule
from app.quarantine.models import StreamQuarantineEvent
from app.quarantine.service import execute_quarantine_release
from app.replay.models import StreamReplayEvent
from app.replay.service import execute_replay_event
from app.route_protection.models import RouteProtectionRule
from app.route_transform.models import RouteMapping
from app.routes.models import Route
from app.runners.stream_loader import load_stream_context
from app.runtime.errors import DestinationSendError
from app.runtime.preview_service import PreviewRequestError, run_e2e_draft_preview, run_final_event_draft_preview
from app.runtime.schemas import E2EDraftPreviewRequest, FinalEventDraftPreviewRequest
from app.sensitive_detection.models import StreamSensitiveFinding
from app.streams.models import Stream
from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner, _seed_stream_runtime

CARD = "4111111111111111"
EMAIL = "alice.brown@example.com"

_FACTORS: dict[str, tuple[str, ...]] = {
    "mapping": ("none", "same", "renamed", "route_renamed", "jsonata_rename", "jsonata_copy", "regex_rename"),
    "unmapped": ("pass_through", "drop"),
    "position": ("top", "nested", "list", "list_objects"),
    "source": ("auto", "shared_rule", "route_override", "route_rule"),
    "action": ("mask_partial", "mask_full", "hash", "tokenize", "remove"),
    "behavior": ("continue", "quarantine", "block"),
    "origin": ("created", "imported"),
    "path": ("delivery", "retry", "backfill", "release"),
}


def _valid(case: dict[str, str]) -> bool:
    """False for combinations that the product does not have. ``case`` may be partial."""

    get = case.get
    if get("mapping") in ("none", "jsonata_rename", "jsonata_copy") and get("unmapped") == "drop":
        return False  # nothing is mapped field by field
    if get("mapping") == "regex_rename" and get("position") in ("list", "list_objects"):
        return False  # a Regex rule reads one text value
    if get("source") == "auto" and get("action") not in (None, "mask_partial"):
        return False  # Auto Protect picks the action by class
    if (get("path") == "release") and get("behavior") not in (None, "quarantine"):
        return False
    if get("path") == "retry" and get("behavior") not in (None, "continue"):
        return False
    return True


def _pairwise() -> list[dict[str, str]]:
    """Greedy pairwise selection; deterministic."""

    names = list(_FACTORS)
    open_pairs = {
        ((a, x), (b, y))
        for a, b in itertools.combinations(names, 2)
        for x in _FACTORS[a]
        for y in _FACTORS[b]
        if _valid({a: x, b: y})
    }
    cases: list[dict[str, str]] = []
    while open_pairs:
        first = min(open_pairs)
        case = dict(first)
        for name in names:
            if name in case:
                continue
            best = max(
                (value for value in _FACTORS[name] if _completable({**case, name: value})),
                key=lambda value: sum(
                    1
                    for other, chosen in case.items()
                    if tuple(sorted(((other, chosen), (name, value)), key=lambda item: names.index(item[0]))) in open_pairs
                ),
            )
            case[name] = best
        ordered = {name: case[name] for name in names}
        covered = {pair for pair in itertools.combinations(ordered.items(), 2) if pair in open_pairs}
        open_pairs -= covered
        open_pairs.discard(first)
        cases.append(ordered)
    return cases


def _completable(case: dict[str, str]) -> bool:
    if not _valid(case):
        return False
    # The only settings that need another one to have a certain value.
    if case.get("path") == "release" and case.get("behavior", "quarantine") != "quarantine":
        return False
    return not (case.get("path") == "retry" and case.get("behavior", "continue") != "continue")


def _case(**overrides: str) -> dict[str, str]:
    base = {name: values[0] for name, values in _FACTORS.items()}
    base["mapping"] = "same"
    return {**base, **overrides}


_FINDINGS: dict[str, dict[str, str]] = {
    "F2821_auto_without_mapping": _case(mapping="none"),
    "F2815_auto_without_mapping_list": _case(mapping="none", position="list_objects"),
    "F2831a_tokenize_renamed_by_route": _case(mapping="route_renamed", source="shared_rule", action="tokenize"),
    "F2831a_nested": _case(mapping="route_renamed", source="shared_rule", action="tokenize", position="nested"),
    "F2831b_tokenize_renamed_by_shared": _case(mapping="renamed", source="shared_rule", action="tokenize"),
    "F2850_imported_same_name": _case(origin="imported"),
    "F2850_imported_nested": _case(origin="imported", position="nested"),
    "F2827_auto_renamed": _case(mapping="renamed"),
    "F2827_auto_jsonata": _case(mapping="jsonata_rename"),
    "F2827_auto_regex_keeps_source": _case(mapping="regex_rename"),
    "F2818_auto_list_objects": _case(position="list_objects"),
    "F2818_auto_list_values": _case(position="list"),
    "F2828_block": _case(source="shared_rule", behavior="block"),
    "F2828_block_renamed": _case(mapping="renamed", source="shared_rule", action="tokenize", behavior="block"),
}


def _all_cases() -> list[Any]:
    params = [pytest.param(case, id=name) for name, case in _FINDINGS.items()]
    params += [pytest.param(case, id="-".join(case.values())) for case in _pairwise()]
    return params


def _event(position: str) -> dict[str, Any]:
    base: dict[str, Any] = {"id": "e1", "message": "hello", "status": "active"}
    if position == "top":
        return {**base, "card_number": CARD, "email": EMAIL}
    if position == "nested":
        return {**base, "customer": {"tier": "gold", "card_number": CARD, "email": EMAIL}}
    if position == "list":
        return {**base, "card_number": [CARD], "email": ["front desk", EMAIL]}
    return {
        **base,
        "lines": [{"sku": "A1"}, {"sku": "B2"}, {"sku": "C3"}, {"sku": "D4", "card_number": CARD, "email": EMAIL}],
    }


_RULE_PATHS = {
    "top": ("$.card_number", "$.email"),
    "nested": ("$.customer.card_number", "$.customer.email"),
    "list": ("$.card_number[]", "$.email[]"),
    "list_objects": ("$.lines[].card_number", "$.lines[].email"),
}
_JSONATA_REFS = {
    "top": ("card_number", "email"),
    "nested": ("customer.card_number", "customer.email"),
    "list": ("card_number", "email"),
    "list_objects": ("lines.card_number", "lines.email"),
}
_CONTAINERS = {"list": ("card_number", "email"), "list_objects": ("lines",)}


def _mappings(case: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """``(shared, route)`` field mappings; ``None`` means that no row is stored."""

    position, kind = case["position"], case["mapping"]
    if kind == "none":
        return None, None
    base = {"id": "$.id", "message": "$.message"}
    if case["unmapped"] == "drop":
        base["unmapped_fields_policy"] = "drop_unmapped"
    if position in _CONTAINERS:
        same = {name: f"$.{name}" for name in _CONTAINERS[position]}
        renamed = {f"new_{name}": f"$.{name}" for name in _CONTAINERS[position]}
    else:
        card, email = _RULE_PATHS[position]
        same = {"customer": "$.customer"} if position == "nested" else {card[2:]: card, email[2:]: email}
        renamed = {"pan": card, "contact": email}
    if kind == "same":
        return {**base, **same}, None
    if kind == "renamed":
        return {**base, **renamed}, None
    if kind == "route_renamed":
        return {**base, **same}, {**base, **renamed}
    card_ref, email_ref = _JSONATA_REFS[position]
    if kind == "jsonata_rename":
        expression = f'{{"id": id, "message": message, "pan": {card_ref}, "mail": {{"addr": {email_ref}}}}}'
        return {"mapping_mode": "full_event_jsonata", "jsonata_expression": expression}, None
    if kind == "jsonata_copy":
        expression = (
            f'$merge([$, {{"pan": {card_ref}, "copies": [{email_ref}], '
            f'"note": "paid with " & $join([{card_ref}], ",") & " by " & $join([{email_ref}], ",")}}])'
        )
        return {"mapping_mode": "full_event_jsonata", "jsonata_expression": expression}, None
    card, email = _RULE_PATHS[position]
    return {
        "mapping_mode": "full_event_regex",
        "preserve_source_fields": case["unmapped"] == "pass_through",
        "regex_rules": [
            {"output_field": "id", "source_path": "$.id", "pattern": "(.+)", "capture_group": 1},
            {"output_field": "message", "source_path": "$.message", "pattern": "(.+)", "capture_group": 1},
            {"output_field": "pan", "source_path": card, "pattern": r"(\d+)", "capture_group": 1},
            {"output_field": "contact", "source_path": email, "pattern": "(.+)", "capture_group": 1},
        ],
    }, None


_MODES = {
    "mask_partial": "partial_mask",
    "mask_full": "full_mask",
    "hash": "hash",
    "tokenize": "tokenization",
    "remove": "drop_field",
}


def _seed(db: Session, case: dict[str, str]) -> int:
    stream_id = int(_seed_stream_runtime(db)["stream_id"])
    route = db.query(Route).filter(Route.stream_id == stream_id).one()
    shared, own = _mappings(case)
    db.query(Enrichment).filter(Enrichment.stream_id == stream_id).delete()
    if shared is None:
        db.query(Mapping).filter(Mapping.stream_id == stream_id).delete()
    else:
        db.query(Mapping).filter(Mapping.stream_id == stream_id).one().field_mappings_json = shared
    if own is not None:
        db.add(RouteMapping(route_id=route.id, field_mappings_json=own))

    source, mode, behavior = case["source"], _MODES[case["action"]], case["behavior"]
    governance: dict[str, Any] = {"enabled": True, "rules": [], "route_overrides": []}
    for path in _RULE_PATHS[case["position"]]:
        if source in ("shared_rule", "route_override"):
            # A Route override replaces a shared rule of another kind for the same field.
            shared_mode = mode if source == "shared_rule" else ("hash" if mode != "hash" else "full_mask")
            db.add(StreamProtectionRule(stream_id=stream_id, field_path=path, sensitivity_class="pii", protection_mode=shared_mode, created_by="op"))
        if source == "route_override":
            governance["route_overrides"].append(
                {"route_id": route.id, "enabled": True, "field_path": path, "protection_action": case["action"]}
            )
        if source == "route_rule":
            db.add(RouteProtectionRule(route_id=route.id, field_path=path, sensitivity_class="pii", protection_mode=mode, created_by="op"))
        if behavior != "continue":
            # What the wizard stores for Quarantine and, up to BFS run 28, for Block too.
            governance["rules"].append(
                {
                    "rule_key": f"rule-{path}",
                    "enabled": True,
                    "field_path": path,
                    "sensitivity_type": "pii",
                    "default_protection_action": case["action"],
                    "default_delivery_behavior": behavior,
                }
            )
            db.add(
                StreamPolicyRule(
                    stream_id=stream_id,
                    name=f"Wizard: personal data delivery ({path})",
                    enabled=True,
                    condition_json={"sensitivity_class": "pii", "field_paths": [path]},
                    action_type="quarantine",
                )
            )
    stream = db.query(Stream).filter(Stream.id == stream_id).one()
    stream.config_json = {**dict(stream.config_json or {}), "governance": governance}
    if case["path"] == "backfill":
        stream.config_json = {**stream.config_json, "checkpoint": {"cursor_path": "$.created_at"}}
    db.commit()
    return stream_id


def _export_and_import(db: Session, stream_id: int) -> int:
    def _override() -> Any:
        yield db

    app.dependency_overrides[get_db] = _override
    try:
        client = TestClient(app)
        bundle = client.get("/api/v1/backup/workspace/export").json()
        preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
        assert preview["ok"] is True, preview["conflicts"]
        applied = client.post(
            "/api/v1/backup/import/apply",
            json={
                "bundle": bundle,
                "mode": "additive",
                "confirm": True,
                "preview_token": preview["preview_token"],
                "on_name_conflict": "rename",
            },
        )
        assert applied.status_code == 200, applied.text
    finally:
        app.dependency_overrides.pop(get_db, None)
    db.expire_all()
    imported = db.query(Stream).filter(Stream.id != stream_id).one()
    imported.enabled = True
    imported.status = "RUNNING"
    for route in db.query(Route).filter(Route.stream_id == imported.id):
        route.enabled = True
        route.status = "ENABLED"
        route.destination.enabled = True
    db.commit()
    return int(imported.id)


class _FailingSender(_FakeWebhookSender):
    def send(self, events: list[dict[str, Any]], config: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        super().send(events, config, *args, **kwargs)
        raise DestinationSendError("receiver is down")


def _held(db: Session, stream_id: int) -> list[StreamQuarantineEvent]:
    return db.query(StreamQuarantineEvent).filter(StreamQuarantineEvent.stream_id == stream_id).all()


def _assert_no_raw_value(label: str, value: Any) -> None:
    text = json.dumps(value, default=str)
    leaked = [raw for raw in (CARD, EMAIL) if raw in text]
    assert not leaked, f"{label} carries {leaked}: {text[:600]}"


def _enable_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GDC_ROUTE_PROCESSING_ENABLED",
        "GDC_PROTECTION_ENABLED",
        "GDC_SENSITIVE_DETECTION_ENABLED",
        "GDC_SCHEMA_DRIFT_POLICY_ENABLED",
    ):
        monkeypatch.setattr(f"app.config.settings.{name}", True)


def _run(db: Session, stream_id: int, payload: dict[str, Any], *, sender: Any, backfill: bool = False) -> None:
    ctx = load_stream_context(db, stream_id)
    if backfill:
        now = datetime.now(timezone.utc)
        ctx.persist_checkpoint = False
        ctx.replay_start, ctx.replay_end = now - timedelta(days=2), now + timedelta(days=1)
    _build_runner(poller=_FakePoller(response=payload), webhook_sender=sender).run(ctx, db=db)
    db.commit()


def _preview(db: Session, stream_id: int, payload: dict[str, Any]) -> Any:
    route = db.query(Route).filter(Route.stream_id == stream_id).one()
    return run_e2e_draft_preview(
        E2EDraftPreviewRequest(payload=payload, event_array_path="$.items", stream_id=stream_id, route_id=route.id), db
    )


@pytest.mark.parametrize("case", _all_cases())
def test_protected_values_never_leave_in_clear(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, case: dict[str, str]
) -> None:
    db = db_session
    _enable_engines(monkeypatch)
    stream_id = _seed(db, case)
    if case["origin"] == "imported":
        stream_id = _export_and_import(db, stream_id)
    payload = {"items": [_event(case["position"])]}
    if case["path"] == "backfill":
        payload["items"][0]["created_at"] = datetime.now(timezone.utc).isoformat()

    preview = None
    if case["action"] == "tokenize":
        with pytest.raises(PreviewRequestError):  # a preview never creates a token
            _preview(db, stream_id, payload)
    else:
        preview = _preview(db, stream_id, payload)

    sender = _FailingSender() if case["path"] == "retry" else _FakeWebhookSender()
    _run(db, stream_id, payload, sender=sender, backfill=case["path"] == "backfill")
    delivered = [event for call in sender.calls for event in call["events"]]
    _assert_no_raw_value("delivery", delivered)
    held = _held(db, stream_id)
    _assert_no_raw_value("quarantine", [row.protected_payload_json for row in held])
    replayable = db.query(StreamReplayEvent).filter(StreamReplayEvent.stream_id == stream_id).all()
    _assert_no_raw_value("replay store", [row.protected_payload_json for row in replayable])

    if preview is not None:
        _assert_no_raw_value("preview", [preview.final_events, preview.preview_messages])

    if case["behavior"] == "block":
        assert delivered == [] and held == []
        return
    if case["behavior"] == "quarantine":
        assert delivered == []
        assert len(held) == 1
        if case["path"] == "release":
            released = _FakeWebhookSender()
            result = execute_quarantine_release(
                db, int(held[0].id), destination_registry=DestinationAdapterRegistry(webhook_sender=released), released_by="op"
            )
            assert result["outcome"] == "released"
            delivered = [event for call in released.calls for event in call["events"]]
            assert delivered
            _assert_no_raw_value("released", delivered)
        return
    if case["path"] == "retry":
        assert replayable
        again = _FakeWebhookSender()
        execute_replay_event(db, int(replayable[0].id), destination_registry=DestinationAdapterRegistry(webhook_sender=again))
        delivered = [event for call in again.calls for event in call["events"]]
        _assert_no_raw_value("retry", delivered)
    # Protection removes values, not events: the record path is honoured and the event arrives.
    assert len(delivered) == 1 and delivered[0]["id"] == "e1", delivered
    if preview is not None:
        assert preview.final_events == delivered


def test_wizard_preview_of_a_saved_stream_shows_what_is_delivered(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Final event panel previews unsaved mappings; F-2821 showed clear values there."""

    _enable_engines(monkeypatch)
    stream_id = _seed(db_session, _case(mapping="none"))
    for field_mappings in ({}, {"id": "$.id", "pan": "$.card_number", "contact": "$.email"}):
        response = run_final_event_draft_preview(
            FinalEventDraftPreviewRequest(
                payload={"items": [_event("top")]},
                event_array_path="$.items",
                field_mappings=field_mappings,
                stream_id=stream_id,
            ),
            db_session,
        )
        assert response.final_events
        _assert_no_raw_value("final event", response.final_events)


@pytest.mark.parametrize("kind", ["advanced_rule", "enrichment", "route_jsonata"])
def test_auto_protect_follows_other_ways_to_copy_a_field(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    db = db_session
    _enable_engines(monkeypatch)
    stream_id = _seed(db, _case())
    route = db.query(Route).filter(Route.stream_id == stream_id).one()
    mapping = db.query(Mapping).filter(Mapping.stream_id == stream_id).one()
    if kind == "advanced_rule":
        rule = {"mode": "jsonata", "output_field": "label", "expression": '"card " & card_number & " of " & email'}
        mapping.field_mappings_json = {**mapping.field_mappings_json, "transform_rules": [rule]}
    elif kind == "enrichment":
        copied = {"type": "calculated", "expression": "concat({{card_number}}, '/', {{email}})", "enabled": True}
        db.add(Enrichment(stream_id=stream_id, enrichment_json={"__rules": {"label": copied}}, enabled=True))
    else:
        own = {"mapping_mode": "full_event_jsonata", "jsonata_expression": '{"id": id, "label": [card_number, email]}'}
        db.add(RouteMapping(route_id=route.id, field_mappings_json=own))
    db.commit()
    sender = _FakeWebhookSender()
    _run(db, stream_id, {"items": [_event("top")]}, sender=sender)
    delivered = [event for call in sender.calls for event in call["events"]]
    assert delivered and delivered[0].get("label"), delivered
    _assert_no_raw_value("delivery", delivered)


def test_auto_protect_looks_at_every_event_of_a_batch(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_engines(monkeypatch)
    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_MAX_EVENTS_PER_RUN", 1)
    stream_id = _seed(db_session, _case(mapping="renamed"))
    events = [{"id": "e0", "message": "nothing here"}, {**_event("top"), "id": "e1"}]
    sender = _FakeWebhookSender()
    _run(db_session, stream_id, {"items": events}, sender=sender)
    delivered = [event for call in sender.calls for event in call["events"]]
    assert len(delivered) == 2
    _assert_no_raw_value("delivery", delivered)


def test_audit_only_and_false_positive_follow_the_field_too(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision to leave a field readable is about the field, not about its name."""

    db = db_session
    _enable_engines(monkeypatch)
    stream_id = _seed(db, _case(mapping="renamed"))
    stream = db.query(Stream).filter(Stream.id == stream_id).one()
    governance = dict(stream.config_json["governance"])
    governance["rules"] = [{"field_path": "$.email", "enabled": True, "default_protection_action": "audit"}]
    stream.config_json = {**stream.config_json, "governance": governance}
    now = datetime.now(timezone.utc)
    db.add(
        StreamSensitiveFinding(
            stream_id=stream_id,
            field_path="$.card_number",
            sensitivity_class="pii",
            detection_method="field_name",
            status="resolved",
            resolution="false_positive",
            finding_json={},
            first_detected_at=now,
            last_confirmed_at=now,
        )
    )
    db.commit()
    sender = _FakeWebhookSender()
    _run(db, stream_id, {"items": [_event("top")]}, sender=sender)
    delivered = sender.calls[0]["events"][0]
    assert (delivered["pan"], delivered["contact"]) == (CARD, EMAIL)


def test_batch_is_not_delivered_when_auto_protect_cannot_decide(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_engines(monkeypatch)
    stream_id = _seed(db_session, _case())

    def _broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("policy lookup failed")

    monkeypatch.setattr("app.schema_drift_policy.orchestrator.list_unresolved_field_drifts", _broken)
    sender = _FakeWebhookSender()
    with pytest.raises(Exception, match="delivery blocked"):
        _run(db_session, stream_id, {"items": [_event("top")]}, sender=sender)
    assert sender.calls == []


def test_every_two_settings_meet() -> None:
    cases = _pairwise()
    assert all(_valid(case) for case in cases)
    for (a, xs), (b, ys) in itertools.combinations(_FACTORS.items(), 2):
        for x, y in itertools.product(xs, ys):
            if _valid({a: x, b: y}):
                assert any(case[a] == x and case[b] == y for case in cases), (a, x, b, y)
