#!/usr/bin/env python3
"""Pure bootstrap planning core for protection salt lifecycle.

Lifecycle writers will consume the returned assignments after backing up the
existing env. This module performs no file, service, or database mutations.
The caller must establish fresh vs. existing install from lifecycle state,
not infer it from whether a salt key happens to be present.
"""
from collections.abc import Mapping
import secrets

from app.production_security import secret_is_insecure

SALT_KEY = "GDC_PROTECTION_HASH_SALT"
LEGACY_KEY = "GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED"
LEGACY_SALT = "change-me-protection-salt"


def plan_protection_salt(values: Mapping[str, str], *, existing_install: bool) -> dict[str, str]:
    """Return only the assignments required; never rotate a present salt.

    Existing configurations without an explicit salt used the historical
    placeholder. Explicitly retain that value and record compatibility.
    Fresh configurations must not use the legacy exception.
    """
    if existing_install:
        if SALT_KEY in values:
            return {}
        return {SALT_KEY: LEGACY_SALT, LEGACY_KEY: "true"}

    if SALT_KEY not in values:
        salt = secrets.token_urlsafe(48)
    else:
        salt = values[SALT_KEY]
        # Do not silently repair or rotate an explicitly supplied weak value.
        if secret_is_insecure(salt) or salt.strip().casefold() == LEGACY_SALT:
            raise ValueError(f"{SALT_KEY} must be a unique strong value for a fresh install")
    changes = {}
    if SALT_KEY not in values:
        changes[SALT_KEY] = salt
    if values.get(LEGACY_KEY, "false").strip().lower() != "false":
        changes[LEGACY_KEY] = "false"
    return changes
