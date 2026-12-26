"""Local trusted host composition. Not an OAuth write resource or public mount.

The embedding product host owns the human session, approval presentation and
network decisions. An MCP client receives only the SDK tools; it cannot call
the host control plane or supply credentials, grants or target approvals.
"""
import anyio
from mcp.server.mcpserver import MCPServer
from app.native_mcp.product_effects import ProductEffectSession, _paths
from app.native_mcp.configuration_tools import register_product_effect_tools
from app.native_mcp.topology_plan import TopologyRejected
from app.http.bounded_probe import ApprovedProbeRoute
from app.native_mcp.test_delivery import OwnedFixtureReceiver
from app.native_mcp.product_dispatch import ProductReadDispatcher
from app.native_mcp.server import register_catalog_tools
from sqlalchemy import text


class LocalEffectHost:
    """One client, one existing authenticated human session; no default I/O."""

    def __init__(self, authority, request, *, request_provider,
                 probe_route_provider=None, receiver_provider=None):
        if not callable(request_provider) or any(p is not None and not callable(p)
                for p in (probe_route_provider,receiver_provider)):
            raise ValueError("explicit trusted host providers required")
        self.session=ProductEffectSession(authority,request)
        self.request_provider=request_provider
        self.probe_route_provider=probe_route_provider
        self.receiver_provider=receiver_provider
        self.server=MCPServer("DataRelay Control (local reviewed host)",
            instructions="Local host only. Prepare exact review, wait for separate human host decision, then execute approved draft once. No approval tool. Read grant never authorizes effects.")
        def read_session():
            with authority.session_factory() as db:
                db.execute(text("SET LOCAL statement_timeout = '8s'"))
                db.execute(text("SET TRANSACTION READ ONLY"))
                try:
                    yield db
                finally:
                    db.rollback()

        dispatcher=ProductReadDispatcher(authority,read_session=read_session)

        async def verified_read(action):
            request=await self.request_provider()
            def run():
                with self.session._lock:
                    self.session._authorize(request,[])
                    return action(self.session._session.identity)
            return await anyio.to_thread.run_sync(run)

        async def catalog(operation,offset=None,limit=None):
            return await verified_read(lambda identity:dispatcher._read_identity(identity,operation,offset,limit))

        async def authoring(operation,argument):
            return await verified_read(lambda identity:dispatcher._authoring_identity(identity,operation,argument))

        register_catalog_tools(self.server,catalog,authoring_provider=authoring,local_host=True)
        register_product_effect_tools(self.server,session=self.session,
            request_provider=request_provider,prepare_provider=self.prepare)

    async def prepare(self,kind,draft,**kwargs):
        request=await self.request_provider()
        # Verify product identity and existing role BEFORE a trusted host
        # callback may inspect or resolve an effect target.
        def prepare():
            with self.session._lock:
                return prepare_locked()
        def prepare_locked():
            exact=self.session._draft(kind,draft)
            self.session._authorize(request,_paths(kind,exact))
            from time import monotonic
            pending=self.session._pending
            if pending is not None and monotonic()<pending.expires:
                raise TopologyRejected("PENDING_REVIEW_EXISTS")
            if kind in {"source.discover","source.cursor_probe","source.runtime_probe",
                        "source.runtime_probe_run_once","run_once"}:
                if self.probe_route_provider is None:
                    raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
                route=self.probe_route_provider(kind,exact,request)
                if type(route) is not ApprovedProbeRoute:
                    raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
                kwargs["approved_probe_route"]=route
            if kind=="fixture.test_delivery":
                if self.receiver_provider is None:
                    raise TopologyRejected("OWNED_FIXTURE_RECEIVER_REQUIRED")
                binding,sock=self.receiver_provider(exact,request)
                if type(binding) is not OwnedFixtureReceiver:
                    raise TopologyRejected("OWNED_FIXTURE_RECEIVER_REQUIRED")
                kwargs.update(fixture_receiver=binding,fixture_receiver_socket=sock)
            return self.session.prepare(kind,exact,request=request,**kwargs)
        return await anyio.to_thread.run_sync(prepare)

    def review_for_human(self,request):
        """Only the product host's independent human UI may use this API."""
        return self.session.pending_for_human(request=request)

    def decide(self,request,*,review_id,fingerprint,approve):
        """Invoke from a genuine authenticated host human event, never a tool."""
        return self.session.decide_pending(review_id,fingerprint,request=request,approve=approve)

    def close(self):
        self.session.close()

    async def run_stdio(self):
        """Local host-owned SDK transport; never creates a network listener."""
        try:
            await self.server.run_stdio_async()
        finally:
            self.close()
