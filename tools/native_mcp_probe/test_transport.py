"""Isolated real Streamable HTTP qualification; never starts the product app."""
import asyncio
import socket
import threading
import time

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.native_mcp.server import build_contract_probe


@pytest.fixture
def probe_url():
    app = build_contract_probe()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


async def exercise(url):
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.server_info.name == "DataRelay Control"
            listed = await session.list_tools()
            assert [t.name for t in listed.tools] == ["get_control_contract"]
            tool = listed.tools[0]
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.open_world_hint is False
            result = await session.call_tool("get_control_contract", {})
            assert not result.is_error
            data = result.structured_content
            assert data["product"] == "DataRelay Control"
            assert data["qualification"] == "transport_probe_only"
            assert data["runtime_access"] is False
            assert data["configuration_mutations"] is False
            assert data["execution_unit"] == "Stream"
            assert data["processing_unit"] == "Route"
            assert data["runtime_requires_mcp"] is False
            unknown = await session.call_tool("deploy_stream", {"stream_id": 1})
            assert unknown.is_error


def test_real_sdk_streamable_http(probe_url):
    asyncio.run(exercise(probe_url))


def test_independent_clients(probe_url):
    # New connections must not inherit a prior client transport session.
    asyncio.run(exercise(probe_url))
    asyncio.run(exercise(probe_url))


def test_oversized_http_request_rejected(probe_url):
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    request = Request(
        probe_url,
        data=b'{"padding":"' + b"x" * (17 * 1024) + b'"}',
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 413
