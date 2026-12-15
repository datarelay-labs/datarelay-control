"""Value pattern rules for sensitive detection (PEM, email and payment card numbers).

Evaluated by the Rust data plane (``drc-protect``); at most one pattern hit per
path per run, PEM before payment card before email.
"""

from __future__ import annotations

from app.runtime.dataplane import email_pattern_match, evaluate_pattern_rules, pem_pattern_match

__all__ = ["email_pattern_match", "evaluate_pattern_rules", "pem_pattern_match"]
