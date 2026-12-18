"""Explicit same-origin service composition; not automatically activated.

The product remains the sole runtime and login service. The optional read host
owns only its fixed protocol routes. The installer must supply already approved
authority, schema and frontend build; this module does not provision them.
"""
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.native_mcp.read_host import build_read_host

READ_PATHS = frozenset({
    "/mcp",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/authorize",
    "/token",
    "/revoke",
    "/consent/review",
    "/consent/complete",
})
RESERVED_PATHS = READ_PATHS | {"/consent", "/register"}


class InstalledReadHost:
    """One ASGI listener with independent existing product and MCP lifespans."""

    def __init__(self, *, product, read_host, issuer, enabled, frontend_dist):
        if frozenset(route.path for route in read_host.router.routes) != READ_PATHS:
            raise ValueError("unexpected installed MCP protocol routes")
        self.product, self.read_host = product, read_host
        self.host = urlsplit(issuer).netloc.encode("ascii")
        self.enabled = enabled
        dist = Path(frontend_dist)
        self.consent_html = dist / "mcp-consent.html"
        if not self.consent_html.is_file():
            raise ValueError("built consent entry is required")
        index, favicon = dist / "index.html", dist / "favicon.svg"
        if (not index.is_file() or not favicon.is_file()
                or not (dist / "assets").is_dir()
                or not (dist / "logo" / "datarelay-logo.svg").is_file()):
            raise ValueError("built product frontend assets are required")

        # A native listener serves the same public frontend distribution that
        # the separate Docker UI server serves. Only build-owned static paths
        # are public; no product API or generic SPA fallback is exposed here.
        async def ui_index(_):
            return FileResponse(index, headers={"Cache-Control": "no-cache",
                                                "X-Content-Type-Options": "nosniff"})

        async def ui_favicon(_):
            return FileResponse(favicon, headers={"X-Content-Type-Options": "nosniff"})

        self.public_frontend = Starlette(routes=[
            Route("/", ui_index, methods=["GET"]),
            Route("/favicon.svg", ui_favicon, methods=["GET"]),
            Mount("/assets", app=StaticFiles(directory=dist / "assets")),
            Mount("/logo", app=StaticFiles(directory=dist / "logo")),
        ])

        @asynccontextmanager
        async def lifespan(_):
            async with AsyncExitStack() as stack:
                product_state = await stack.enter_async_context(product.router.lifespan_context(product))
                mcp_state = await stack.enter_async_context(read_host.router.lifespan_context(read_host))
                product_state, mcp_state = product_state or {}, mcp_state or {}
                if product_state.keys() & mcp_state.keys():
                    raise RuntimeError("ambiguous installed service lifespan state")
                yield product_state | mcp_state

        self.lifespan_app = Starlette(lifespan=lifespan)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.lifespan_app(scope, receive, send)
        path = scope.get("path", "")
        if scope["type"] == "http" and (
            path in {"/", "/favicon.svg"} or path.startswith(("/assets/", "/logo/"))
        ):
            return await self.public_frontend(scope, receive, send)
        if path.rstrip("/") not in RESERVED_PATHS:
            return await self.product(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        try:
            available = self.enabled() is True
        except Exception:
            available = False
        hosts = [value for name, value in scope["headers"] if name.lower() == b"host"]
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        if not available or path not in RESERVED_PATHS or path == "/register":
            response = JSONResponse({"detail": "Not Found"}, status_code=404, headers=headers)
        elif hosts != [self.host]:
            response = JSONResponse({"detail": "Invalid Host"}, status_code=421, headers=headers)
        elif path == "/consent":
            if scope["method"] != "GET":
                response = JSONResponse({"detail": "Method Not Allowed"}, status_code=405,
                                        headers=headers | {"Allow": "GET"})
            else:
                response = FileResponse(self.consent_html, media_type="text/html", headers=headers | {
                    "X-Frame-Options": "DENY",
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "default-src 'self'; script-src 'self'; "
                        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                        "form-action 'self'; object-src 'none'",
                })
        else:
            return await self.read_host(scope, receive, send)
        return await response(scope, receive, send)


def build_installed_read_host(*, product, store, registry, browser, frontend_dist):
    """Explicit opt-in factory using the existing product service and read host.

    No implicit client registration, write scope, database DDL, listener or
    production deployment. The existing product serves its API; public UI uses its built distribution.
    """
    read_host = build_read_host(store=store, registry=registry, browser=browser)
    return InstalledReadHost(product=product, read_host=read_host, issuer=store.issuer,
                             enabled=store.enabled, frontend_dist=frontend_dist)
