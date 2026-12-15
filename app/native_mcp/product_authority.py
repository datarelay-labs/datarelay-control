"""Unmounted adapter to existing Control identity and route authorization.

Only human consent uses a verified Control access JWT. Persistent MCP
grant checks use current product security state, not a cached JWT.
No product route, credential issuance or synthetic AuthContext.
"""
from dataclasses import dataclass
import base64
import hashlib
import re

from sqlalchemy import select
from starlette.requests import Request

from app.auth.jwt_service import decode_token, TOKEN_TYPE_ACCESS
from app.auth.role_guard import KNOWN_ROLES
from app.auth.route_access import evaluate_http_access
from app.catalog_pagination import CatalogPage
from app.config import settings
from app.native_mcp.catalog import Operation, target_path
from app.native_mcp.consent_contract import ConsentRequest
from app.native_mcp.grant_store import GrantRejected, Identity
from app.platform_admin.models import PlatformUser, PlatformUserMfa


@dataclass(frozen=True)
class HumanSession:
    identity: Identity
    proof: str


class ProductAuthority:
    def __init__(self, session_factory):
        if not callable(session_factory):
            raise ValueError("explicit product session factory required")
        self.session_factory = session_factory

    def _current(self, identity, *, username=None):
        if (type(identity) is not Identity or type(identity.subject) is not int
                or identity.subject <= 0 or type(identity.token_epoch) is not int
                or identity.token_epoch <= 0 or type(identity.role) is not str
                or identity.role not in KNOWN_ROLES
                or type(identity.mfa_verified) is not bool):
            return False
        try:
            with self.session_factory() as db:
                # One statement, explicit security columns only. No password
                # hash, MFA secret, recovery code or product payload is read.
                row = db.execute(select(
                    PlatformUser.username, PlatformUser.status, PlatformUser.role,
                    PlatformUser.token_version, PlatformUser.must_change_password,
                    PlatformUserMfa.required,
                ).outerjoin(PlatformUserMfa, PlatformUserMfa.user_id == PlatformUser.id)
                    .where(PlatformUser.id == identity.subject)).one_or_none()
                return bool(row is not None and row.status == "ACTIVE"
                    and (row.role or "").strip().upper() == identity.role
                    and row.token_version == identity.token_epoch
                    and row.must_change_password is False
                    and (row.required is not True or identity.mfa_verified)
                    and (username is None or username == row.username))
        except Exception:
            return False

    def current_identity(self, identity: Identity) -> bool:
        return self._current(identity)

    def authenticate_human(self, request: Request) -> HumanSession:
        # Reject ambiguous headers, dev-role fallbacks and non-access tokens.
        try:
            headers = request.headers.getlist("authorization")
            if len(headers) != 1 or len(headers[0]) > 8192:
                raise GrantRejected()
            scheme, separator, token = headers[0].partition(" ")
            if scheme.lower() != "bearer" or not separator or not token or any(c.isspace() for c in token):
                raise GrantRejected()
            claims = decode_token(token, expected_type=TOKEN_TYPE_ACCESS)
            if claims.must_change_password or not re.fullmatch(r"[0-9a-f]{32}", claims.jti):
                raise GrantRejected()
            identity = Identity(claims.user_id, claims.token_version, claims.role, claims.mfa_verified)
            if not self._current(identity, username=claims.subject):
                raise GrantRejected()
            # This is a binding digest, not a credential. A valid current JWT
            # is independently required on every approval/consumption request.
            proof = base64.urlsafe_b64encode(hashlib.sha256(
                ("control-mcp-consent-session:" + claims.jti).encode("ascii")
            ).digest()).rstrip(b"=").decode("ascii")
            return HumanSession(identity, proof)
        except Exception:
            raise GrantRejected() from None

    def authorize_read(self, identity: Identity, operation: Operation, *,
                       offset: int | None, limit: int | None) -> str:
        """Authorize an exact allowlisted operation, not an executable URL proxy."""
        if not self.current_identity(identity) or type(operation) is not Operation:
            raise GrantRejected()
        if operation is Operation.IDENTITY:
            if offset is not None or limit is not None:
                raise GrantRejected()
        else:
            if limit is None:
                raise GrantRejected()
            try:
                CatalogPage(offset, limit)
            except ValueError:
                raise GrantRejected() from None
        path = target_path(operation, settings.API_PREFIX)
        if evaluate_http_access(role=identity.role, method="GET", path=path) is not None:
            raise GrantRejected()
        return path


    def authorize_runtime_read(self, identity: Identity, operation: str, stream_id: int):
        if not self.current_identity(identity) or type(stream_id) is not int or not 1 <= stream_id <= 2147483647:
            raise GrantRejected()
        paths = {"runtime_health": f"/runtime/streams/{stream_id}/stats-health",
                 "runtime_metrics": f"/runtime/streams/{stream_id}/metrics",
                 "runtime_logs": "/runtime/logs/search",
                 "checkpoint_revision": f"/runtime/streams/{stream_id}/checkpoint"}
        if operation not in paths:
            raise GrantRejected()
        for path in (f"/streams/{stream_id}", paths[operation]):
            if evaluate_http_access(role=identity.role, method="GET",
                                    path=settings.API_PREFIX.rstrip("/") + path) is not None:
                raise GrantRejected()

    def authorize_revision_read(self, identity, query, *, preview=False):
        from app.native_mcp.revision_read import RevisionRead
        from app.native_mcp.revision_rollback import RollbackDraft
        if (not self.current_identity(identity)
                or type(query) is not (RollbackDraft if preview else RevisionRead)):
            raise GrantRejected()
        paths = [f"/streams/{query.stream_id}", "/admin/config-versions"]
        if query.entity_type == "ROUTE_CONFIG":
            paths.append(f"/routes/{query.entity_id}")
        if preview:
            paths.append(f"/admin/config-versions/{query.source_version_row_id}/safe-rollback-preview")
        for path in paths:
            if evaluate_http_access(role=identity.role, method="GET",
                                    path=settings.API_PREFIX.rstrip("/") + path) is not None:
                raise GrantRejected()

    def authorize_deployment_preflight(self, identity, ref):
        from app.native_mcp.deployment_preflight import DeploymentReference
        if type(ref) is not DeploymentReference:
            raise GrantRejected()
        self.authorize_http_reference(identity, ref.reference.connector_id, ref.reference.source_id)
        paths = [f"/streams/{ref.stream_id}", f"/runtime/streams/{ref.stream_id}/mapping-ui/config"]
        for family in ("protection", "classification", "policy"):
            paths.append(f"/runtime/streams/{ref.stream_id}/{family}-rules")
        for route in ref.routes:
            rid = route.route_id
            paths += [f"/routes/{rid}", f"/destinations/{route.destination_id}",
                      f"/runtime/routes/{rid}/mapping-ui/config", f"/runtime/routes/{rid}/enrichment-ui/config",
                      f"/runtime/routes/{rid}/transform/effective"]
            for family in ("protection", "classification", "policy"):
                paths += [f"/runtime/routes/{rid}/{family}-rules", f"/runtime/routes/{rid}/{family}/effective"]
        for path in paths:
            if evaluate_http_access(role=identity.role, method="GET",
                                    path=settings.API_PREFIX.rstrip("/") + path) is not None:
                raise GrantRejected()

    def authorize_http_reference(self, identity: Identity, connector_id: int, source_id: int):
        """Apply the existing detail GET access contract to a metadata-only projection."""
        if not self.current_identity(identity):
            raise GrantRejected()
        for operation, entity_id in ((Operation.CONNECTORS, connector_id), (Operation.SOURCES, source_id)):
            if type(entity_id) is not int or not 1 <= entity_id <= 2147483647:
                raise GrantRejected()
            path = target_path(operation, settings.API_PREFIX).rstrip("/") + f"/{entity_id}"
            if evaluate_http_access(role=identity.role, method="GET", path=path) is not None:
                raise GrantRejected()


class ProductConsentAdapter:
    """Trusted candidate UI boundary; no route or cookie authority is installed."""
    def __init__(self, authority, registry, store):
        if (registry.issuer != store.issuer or registry.resource != store.resource):
            raise ValueError("consent and registry scope mismatch")
        self.authority, self.registry, self.store = authority, registry, store

    def _binding(self, binding):
        if (type(binding) is not ConsentRequest or binding.resource != self.store.resource
                or binding.scope != "control.read" or type(binding.client_revision) is not int
                or type(binding.challenge) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{43}", binding.challenge)
                or type(binding.state) is not str or not 0 < len(binding.state) <= 512):
            raise GrantRejected()
        client = self.registry.lookup(binding.client_id)
        if (client is None or client.revision != binding.client_revision
                or binding.redirect_uri not in client.redirect_uris):
            raise GrantRejected()

    def approve(self, request: Request, binding: ConsentRequest, *, explicitly_approved: bool):
        if explicitly_approved is not True:
            raise GrantRejected()
        human = self.authority.authenticate_human(request)
        self._binding(binding)
        return self.store.approve(binding=binding, identity=human.identity,
                                  session_proof=human.proof, explicitly_approved=True)

    def consume(self, request: Request, binding: ConsentRequest, *, receipt: str):
        human = self.authority.authenticate_human(request)
        self._binding(binding)
        return self.store.consume(receipt=receipt, binding=binding,
                                  identity=human.identity, session_proof=human.proof)
