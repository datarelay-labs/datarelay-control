"""Scenario configuration: one Stream -> five Routes -> five Destinations.

Kept separate from driver.py so expected.py can read the exact same settings.
"""

from __future__ import annotations

STREAM_NAME = "nre-stream"
SOURCE_BEARER = "nre-source-token"  # fixed fake value checked by the mock source log

STREAM_CONFIG = {
    "endpoint": "/api/events",
    "method": "GET",
    "params": {"after_seq": "{{checkpoint.cursor}}"},
    "pagination": {"type": "none"},
    "event_array_path": "$.data.items",
    "checkpoint": {"cursor_path": "$.data.items[*].seq"},
}
POLLING_INTERVAL = 3

STREAM_MAPPING = {
    "event_array_path": "$.data.items",
    "field_mappings": {
        "event_id": "$.event_id",
        "seq": "$.seq",
        "ts": "$.ts",
        "severity": "$.severity",
        "user_name": "$.user.name",
        "email": "$.user.email",
        "card": "$.payment.card",
        "token": "$.auth.token",
        "amount": "$.payment.amount",
        "big": "$.counters.big",
        "huge": "$.counters.huge",
        "neg_huge": "$.counters.neg_huge",
        "tiny": "$.counters.tiny",
        "large": "$.counters.large",
        "neg_zero": "$.counters.neg_zero",
        "pi": "$.counters.pi",
        "ratio": "$.counters.ratio",
        "whole_float": "$.counters.whole_float",
        "tags": "$.tags",
        "first_tag": "$.tags[1]",
        "nested": "$.nested",
        "second_k": "$.nested.items[1].k",
        "message": "$.message",
        "escapes": "$.text_escapes",
        "nullable": "$.nullable",
        "missing": "$.does.not.exist",
        "flags": "$.flags",
    },
}
STREAM_ENRICHMENT = {
    "enrichment": {"vendor": "DRC-E2E", "product": "native-runtime"},
    "override_policy": "fill_missing",
    "enabled": True,
}
STREAM_DEDUP = {
    "enabled": True,
    "key_field": "event_id",
    "duplicate_handling": "skip_duplicate",
    "scope": "current_run",
}

# Route B: per-route mapping with regex + JSONata field transforms, rule enrichment,
# protection (partial/full/hash/drop) and classification.
ROUTE_B_MAPPING = {
    "event_array_path": "$.data.items",
    "field_mappings": {
        "event_id": "$.event_id",
        "seq": "$.seq",
        "severity": "$.severity",
        "email": "$.user.email",
        "phone": "$.user.phone",
        "ssn": "$.user.ssn",
        "card": "$.payment.card",
        "token": "$.auth.token",
        "huge": "$.counters.huge",
        "message": "$.message",
        "transform_rules": [
            {
                "rule_id": "b-code",
                "mode": "regex_extract",
                "output_field": "error_code",
                "source_path": "$.message",
                "pattern": r"code=(E\d{3})",
                "group": 1,
            },
            {
                "rule_id": "b-ip",
                "mode": "regex_extract",
                "output_field": "src_ip",
                "source_path": "$.message",
                "pattern": r"from (\d+\.\d+\.\d+\.\d+)",
                "group": 1,
            },
            {
                "rule_id": "b-upper",
                "mode": "jsonata",
                "output_field": "user_upper",
                "expression": "$uppercase(user.name)",
            },
            {
                "rule_id": "b-ksum",
                "mode": "jsonata",
                "output_field": "k_sum",
                "expression": "$sum(nested.items.k)",
            },
        ],
    },
}
ROUTE_B_ENRICHMENT = {
    "enabled": True,
    "override_policy": "KEEP_EXISTING",
    "enrichment": {
        "vendor": "DRC-E2E-B",
        "pipeline": "route-b",
        "__rules": {
            "calculated": [
                {"target_field": "label", "expression": "concat({{event_id}}, ':', {{error_code}})"},
            ],
            "conditional": [
                {
                    "target_field": "risk",
                    "conditions": [
                        {"when": "severity >= 3", "then": "high"},
                        {"when": "email contains corp", "then": "corp"},
                    ],
                    "default": "low",
                }
            ],
            "lookup": [
                {"target_field": "severity_label", "lookup_table": "severity_labels", "key_field": "severity"},
            ],
            "jsonata": [
                {"rule_id": "b-domain", "target_field": "email_domain", "expression": "$substringAfter(email, '@')"},
            ],
            "regex_extract": [
                {
                    "rule_id": "b-last4",
                    "target_field": "phone_last4",
                    "source_path": "$.phone",
                    "pattern": r"(\d{4})$",
                    "group": 1,
                },
            ],
        },
    },
}
ROUTE_B_PROTECTION = [
    {"field_path": "$.email", "sensitivity_class": "pii", "protection_mode": "partial_mask"},
    {"field_path": "$.phone", "sensitivity_class": "pii", "protection_mode": "partial_mask"},
    {"field_path": "$.card", "sensitivity_class": "pii", "protection_mode": "full_mask"},
    {"field_path": "$.token", "sensitivity_class": "secret", "protection_mode": "hash"},
    {"field_path": "$.ssn", "sensitivity_class": "pii", "protection_mode": "drop_field"},
]
ROUTE_B_CLASSIFICATION = [
    {"name": "pii-confidential", "condition_json": {"sensitivity_class": "pii"}, "classification_level": "CONFIDENTIAL"},
    # A rule replaces the default of its own class only, so the secret class needs one too.
    {"name": "secret-confidential", "condition_json": {"sensitivity_class": "secret"}, "classification_level": "CONFIDENTIAL"},
]

# Route C: full-event JSONata mapping, legacy syslog TCP with a custom message prefix.
ROUTE_C_MAPPING = {
    "event_array_path": "$.data.items",
    "field_mappings": {
        "mapping_mode": "full_event_jsonata",
        "jsonata_expression": (
            '{"id": event_id, "who": user.name, "n_tags": $count(tags), '
            '"amount_x2": payment.amount * 2, "big": counters.big, '
            '"head": $substring(message, 0, 10), "esc": text_escapes, '
            '"ks": nested.items.k, "sev": severity}'
        ),
    },
}
ROUTE_C_FORMATTER = {
    "message_format": "json",
    "message_prefix_enabled": True,
    "message_prefix_template": "<134> drc-e2e {{stream.name}} rid={{route.id}} id={{event.id}} esc={{event.esc}} :",
}

# Route D: inherited mapping/enrichment, syslog UDP default prefix, hash + full mask.
ROUTE_D_PROTECTION = [
    {"field_path": "$.email", "sensitivity_class": "pii", "protection_mode": "hash"},
    {"field_path": "$.token", "sensitivity_class": "secret", "protection_mode": "full_mask"},
]
ROUTE_D_FORMATTER = {"message_format": "json"}

# Route E: inherited mapping/enrichment, RFC 5424 over TLS (octet counting).
ROUTE_E_FORMATTER = {
    "message_format": "json",
    "message_prefix_enabled": False,
    "syslog_wire_mode": "rfc5425",
    "facility": 19,  # local3 (only local0/info are accepted by name)
    "severity": 5,  # notice
    "hostname": "drc-e2e",
    "app_name": "datarelay",
    "tag": "e2e",
}

# Sensitive fields that pass through although no Transform maps them. The Stream keeps the product
# default for unknown sensitive fields (protect automatically), so they never reach the wire in clear.
UNMAPPED_SENSITIVE = [
    {"field_path": "$.user.ssn", "sensitivity_class": "pii", "protection_mode": "partial_mask"},
    {"field_path": "$.user.phone", "sensitivity_class": "pii", "protection_mode": "partial_mask"},
    {"field_path": "$.auth", "sensitivity_class": "secret", "protection_mode": "full_mask"},
]

ROUTES = ["A", "B", "C", "D", "E"]
