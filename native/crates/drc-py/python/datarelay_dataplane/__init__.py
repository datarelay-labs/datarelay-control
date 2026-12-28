"""Data Relay Control Rust data plane.

The control plane (``app``) calls into this package for every CPU-bound
operation on event payloads. Exception classes are supplied by the control
plane through :func:`configure_errors`; sensible defaults are registered here so
the package is importable and testable on its own.
"""

from __future__ import annotations

from . import _native
from ._native import *  # noqa: F401,F403 - re-export the native surface


class DataPlaneError(Exception):
    """Base class for data-plane failures when no control-plane classes are registered."""


class ParserError(DataPlaneError):
    """An expression (JSONPath, JSONata, regex) could not be compiled."""


class MappingError(DataPlaneError):
    """Extraction or mapping failed."""


class EnrichmentError(DataPlaneError):
    """Enrichment failed."""


def configure_errors(
    parser: type[BaseException] = ParserError,
    mapping: type[BaseException] = MappingError,
    enrichment: type[BaseException] = EnrichmentError,
) -> None:
    """Register the exception classes raised by the data plane."""

    _native.configure_errors(parser, mapping, enrichment)


configure_errors()

__version__ = _native.__version__
