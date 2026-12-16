"""Optional SDK adapter for the unmounted resource-grant candidate."""
import anyio
from mcp.server.auth.provider import AccessToken

from app.native_mcp.grant_store import GrantStore


class PersistentGrantVerifier:
    def __init__(self, store: GrantStore):
        self.store = store

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            binding = await anyio.to_thread.run_sync(self.store.verify_access, token)
            return AccessToken(
                token=token, client_id=binding.client_id, scopes=[binding.scope],
                expires_at=binding.expires_at, resource=binding.resource,
                subject=str(binding.identity.subject),
                claims={"iss": binding.issuer, "grant_id": binding.grant_id},
            )
        except Exception:
            # No persistence or identity error details cross the SDK boundary.
            return None
