"""Isolated, token-free product read service dispatch (not mounted)."""
from contextlib import contextmanager

import anyio
from starlette.responses import Response

from app.auth.route_access import build_capabilities
from app.catalog_pagination import CatalogPage, TOTAL_HEADER
from app.database import get_db_read_bounded
from app.native_mcp.catalog import Operation, ProviderPage, page_from_backend
from app.native_mcp.grant_store import Binding, GrantRejected
from app.native_mcp.grant_verifier import PersistentGrantVerifier
from app.native_mcp.server import build_resource_catalog_probe


class ProductReadDispatcher:
    def __init__(self, authority, *, read_session=get_db_read_bounded):
        self.authority = authority
        self.read_session = read_session

    def read(self, binding: Binding, operation: Operation, offset, limit):
        """Internal only: binding must originate from the verified GrantStore."""
        if type(binding) is not Binding or binding.scope != "control.read":
            raise GrantRejected()
        self.authority.authorize_read(binding.identity, operation, offset=offset, limit=limit)
        if operation is Operation.IDENTITY:
            return {"authenticated": True, "must_change_password": False,
                    "role": binding.identity.role, "capabilities": build_capabilities(binding.identity.role)}

        from app.connectors.router import read_connectors_catalog
        from app.sources.router import read_sources_catalog
        from app.streams.router import read_streams_catalog
        from app.destinations.router import read_destinations_catalog
        from app.routes.router import read_routes_catalog
        from app.templates.router import read_templates_catalog

        page = CatalogPage(offset, limit)
        response = Response()
        if operation is Operation.CONNECTORS:
            rows = read_connectors_catalog(response, page)
        elif operation is Operation.TEMPLATES:
            rows = read_templates_catalog(response, page)
        else:
            readers = {Operation.SOURCES: read_sources_catalog,
                       Operation.STREAMS: read_streams_catalog,
                       Operation.DESTINATIONS: read_destinations_catalog,
                       Operation.ROUTES: read_routes_catalog}
            with contextmanager(self.read_session)() as db:
                rows = readers[operation](response, db, page)
        # Share product serialization and the existing positive MCP schema.
        # Do not return full REST models to the MCP transport adapter.
        result = page_from_backend(operation, ProviderPage(
            [row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in rows],
            int(response.headers[TOTAL_HEADER])), offset, limit)
        return ProviderPage([row.model_dump(mode="json") for row in result.items], result.total)


def build_product_catalog_probe(*, store, authority):
    """Bind fresh exact access proof to each read in an isolated SDK app."""
    from mcp.server.auth.middleware.auth_context import get_access_token
    dispatcher = ProductReadDispatcher(authority)

    async def provider(principal, operation, offset, limit):
        access = get_access_token()
        if access is None:
            raise GrantRejected()

        def execute():
            # Only the authentication boundary handles the opaque MCP proof.
            # A grant ID alone is not an access credential.
            binding = store.verify_access(access.token)
            if (binding.issuer != principal.issuer or binding.resource != principal.resource
                    or binding.client_id != principal.client_id or binding.grant_id != principal.grant_id
                    or str(binding.identity.subject) != principal.subject):
                raise GrantRejected()
            return dispatcher.read(binding, operation, offset, limit)

        return await anyio.to_thread.run_sync(execute)

    return build_resource_catalog_probe(verifier=PersistentGrantVerifier(store),
        provider=provider, issuer_url=store.issuer, resource_url=store.resource)
