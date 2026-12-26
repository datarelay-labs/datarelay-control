"""Paged product GETs retain legacy list shape and authorization.

Run using the normal isolated PostgreSQL test database. No MCP SDK needed.
"""
from fastapi.testclient import TestClient

from app.auth.jwt_service import issue_access_token
from app.config import settings
from app.connectors.models import Connector
from app.main import app
from app.platform_admin.models import PlatformUser
from app.sources.models import Source

def test_paged_product_lists_match_legacy_and_bound_primary_sql(db_session, monkeypatch):
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from app.native_mcp.catalog import Operation, target_path
    from app.catalog_pagination import TOTAL_HEADER
    from app.streams.models import Stream
    from app.destinations.models import Destination
    from app.routes.models import Route
    from app.connectors.read_cache import clear_connectors_read_cache

    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    user = PlatformUser(username="pagination-fixture-reader", password_hash="fixture",
                        role="VIEWER", status="ACTIVE", token_version=1)
    db_session.add(user)
    for i in range(5):
        connector = Connector(name=f"page-fixture-{i}", status="STOPPED")
        db_session.add(connector)
        db_session.flush()
        source = Source(connector_id=connector.id, source_type="HTTP_API_POLLING",
                        config_json={"base_url":"https://fixture.invalid"},auth_json={"auth_type":"no_auth"})
        destination = Destination(name=f"page-fixture-{i}",destination_type="SYSLOG_UDP",
                                  config_json={"host":"fixture.invalid","port":514},enabled=True)
        db_session.add_all([source,destination])
        db_session.flush()
        stream = Stream(connector_id=connector.id,source_id=source.id,name=f"page-fixture-{i}",enabled=True)
        db_session.add(stream)
        db_session.flush()
        db_session.add(Route(stream_id=stream.id,destination_id=destination.id,name=f"page-fixture-{i}",enabled=True))
    db_session.commit()
    clear_connectors_read_cache()
    token,_ = issue_access_token(username=user.username,user_id=user.id,role=user.role,token_version=1)
    headers = {"Authorization":"Bearer "+token}
    client = TestClient(app)
    statements = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        # Store statement structure only, not bound values.
        statements.append(" ".join(statement.lower().split()))
    event.listen(Engine, "before_cursor_execute", capture)
    try:
        for operation, table in (
            (Operation.CONNECTORS,"connectors"),(Operation.SOURCES,"sources"),
            (Operation.STREAMS,"streams"),(Operation.DESTINATIONS,"destinations"),
            (Operation.ROUTES,"routes"),(Operation.TEMPLATES,None),
        ):
            path = target_path(operation,settings.API_PREFIX)
            full = client.get(path,headers=headers)
            assert full.status_code == 200, full.text
            assert TOTAL_HEADER not in full.headers
            rows = full.json()
            assert len(rows) >= 5
            parts = []
            for offset in range(0,len(rows),2):
                statements.clear()
                response = client.get(path,headers=headers,params={"page_offset":offset,"page_limit":2})
                assert response.status_code == 200,response.text
                assert int(response.headers[TOTAL_HEADER]) == len(rows)
                assert len(response.json()) <= 2
                parts.extend(response.json())
                if table is not None:
                    assert any("from "+table in q and "limit " in q and "offset " in q for q in statements), (table, len(statements), [(q.count("limit "), q.count("offset "), "from "+table in q) for q in statements])
            assert parts == rows, operation
            empty = client.get(path,headers=headers,params={"page_offset":len(rows),"page_limit":2})
            assert empty.status_code == 200 and empty.json() == []
            assert int(empty.headers[TOTAL_HEADER]) == len(rows)
            for params in ({"page_limit":0},{"page_limit":101},{"page_offset":-1,"page_limit":1},{"page_offset":1}):
                assert client.get(path,headers=headers,params=params).status_code == 422
            assert client.get(path,params={"page_limit":1}).status_code == 401
    finally:
        event.remove(Engine,"before_cursor_execute",capture)
        client.close()
        clear_connectors_read_cache()
