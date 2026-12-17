"""Shared request binding, independent of optional MCP SDK."""
from dataclasses import dataclass

@dataclass(frozen=True)
class ConsentRequest:
    client_id: str
    redirect_uri: str
    resource: str
    challenge: str
    state: str
    scope: str = "control.read"
    client_revision: int = 0
