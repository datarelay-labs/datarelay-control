"""Single-target bounded HTTP client for isolated discovery qualification.

The route must be supplied by a trusted server-side egress decision. This
module does not resolve or authorize destinations, issue grants, or mount
a public endpoint. The legacy product HTTP client remains unchanged.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import ipaddress
import math
import re

import httpx

from app.http.discovery_sample_limits import parse_bounded_json

MAX_RESPONSE_BYTES = 64 * 1024
MAX_TIMEOUT_SECONDS = 10.0
_FORBIDDEN_HEADERS = {
    "host", "accept-encoding", "connection", "proxy-authorization",
    "proxy-connection", "transfer-encoding", "content-length", "upgrade",
    "te", "trailer", "expect", "forwarded", "x-forwarded-host",
}


class ProbeRejected(ValueError):
    def __init__(self):
        super().__init__("BOUNDED_PROBE_REJECTED")


@dataclass(frozen=True, repr=False)
class ApprovedProbeRoute:
    """Internal egress decision, not a public request schema or permission.

    The exact original URL and pinned numeric address are inseparable.
    The caller must establish actual role, grant, destination and DNS/IP
    authority before constructing this object.
    """
    url: str
    address: str
    timeout_seconds: float = MAX_TIMEOUT_SECONDS
    max_response_bytes: int = MAX_RESPONSE_BYTES

    def __post_init__(self):
        try:
            if type(self.url) is not str or not self.url.isascii() or len(self.url) > 2048:
                raise ProbeRejected()
            if any(ord(c) < 33 or ord(c) == 127 for c in self.url) or "\\" in self.url:
                raise ProbeRejected()
            url = httpx.URL(self.url)
            if (url.scheme not in {"http", "https"} or not url.host or
                    url.userinfo or url.query or url.fragment or "?" in self.url or "#" in self.url
                    or str(url) != self.url):
                raise ProbeRejected()
            if type(self.address) is not str or "%" in self.address:
                raise ProbeRejected()
            address = ipaddress.ip_address(self.address)
            if (address.is_unspecified or address.is_multicast or address.is_link_local
                    or getattr(address, "ipv4_mapped", None)):
                raise ProbeRejected()
            # Cleartext is only supported for local qualification. A future
            # production transport policy must explicitly address HTTP.
            if url.scheme == "http" and not (address.is_loopback and url.host == str(address)):
                raise ProbeRejected()
            try:
                literal_host = ipaddress.ip_address(url.host)
            except ValueError:
                literal_host = None
            if literal_host is not None and literal_host != address:
                raise ProbeRejected()
            if (type(self.timeout_seconds) not in (int, float)
                    or not math.isfinite(self.timeout_seconds)
                    or not 0 < self.timeout_seconds <= MAX_TIMEOUT_SECONDS
                    or type(self.max_response_bytes) is not int
                    or not 1 <= self.max_response_bytes <= MAX_RESPONSE_BYTES):
                raise ProbeRejected()
        except (ValueError, TypeError, httpx.InvalidURL):
            raise ProbeRejected() from None


class BoundedProbeClient:
    """One GET; compatible with the existing synchronous auth executor.

    Actual streaming uses an async client so a wall-clock deadline applies
    to connect, TLS, response headers and body, including slow trickles.
    No redirects, ambient proxy, DNS re-resolution, or automatic retry.
    """
    def __init__(self, route: ApprovedProbeRoute, *, approved_numeric_query=None, reject_credential_echo=False):
        if type(route) is not ApprovedProbeRoute:
            raise ProbeRejected()
        if approved_numeric_query is not None:
            if (type(approved_numeric_query) is not tuple or len(approved_numeric_query) != 2
                    or type(approved_numeric_query[0]) is not str
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", approved_numeric_query[0])
                    or type(approved_numeric_query[1]) is not int
                    or not 0 <= approved_numeric_query[1] <= 2**53-1):
                raise ProbeRejected()
        self._query = ({approved_numeric_query[0]: str(approved_numeric_query[1])}
                       if approved_numeric_query is not None else {})
        self._route = route
        self._used = False
        self._reject_credential_echo = reject_credential_echo is True

    def request(self, method, url, *, headers=None, params=None,
                auth=None, follow_redirects=False, **kwargs):
        if self._used:
            raise ProbeRejected()
        self._used = True
        if (method != "GET" or str(url) != self._route.url or (params or {}) != self._query or kwargs
                or follow_redirects is not False):
            raise ProbeRejected()
        if auth is not None and (type(auth) is not tuple or len(auth) != 2
                                 or any(type(v) is not str for v in auth)):
            raise ProbeRejected()
        try:
            outgoing = httpx.Headers(headers or {})
            if (len(outgoing.raw) > 32
                    or len({k.lower() for k, _ in outgoing.raw}) != len(outgoing.raw)
                    or any(k.lower() in _FORBIDDEN_HEADERS for k in outgoing)
                    or sum(len(k) + len(v) for k, v in outgoing.raw) > 8192):
                raise ProbeRejected()
            if auth is not None and "authorization" in outgoing:
                raise ProbeRejected()
            if auth is not None and sum(len(v.encode("utf-8")) for v in auth) > 8192:
                raise ProbeRejected()
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                raise ProbeRejected()
            secrets = set()
            if self._reject_credential_echo:
                for key,value in outgoing.items():
                    if key.lower() not in {"accept","content-type"}:
                        secrets.add(value)
                        if key.lower()=="authorization" and " " in value:
                            scheme,token=value.split(" ",1)
                            secrets.add(token)
                            if scheme.lower()=="basic":
                                decoded=base64.b64decode(token,validate=True).decode("utf-8")
                                if ":" not in decoded:
                                    raise ProbeRejected()
                                secrets.add(decoded.split(":",1)[1])
                if auth is not None:
                    secrets.add(auth[1])
                    secrets.add(base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
            return asyncio.run(self._fetch(outgoing, auth, secrets))
        except (OSError, ValueError, TypeError, TimeoutError, httpx.HTTPError):
            raise ProbeRejected() from None

    async def _fetch(self, headers, auth, secrets):
        route = self._route
        original = httpx.URL(route.url)
        if self._query:
            original = original.copy_with(params=self._query)
        pinned = original.copy_with(host=str(ipaddress.ip_address(route.address)))
        headers["Host"] = original.netloc.decode("ascii")
        headers["Accept-Encoding"] = "identity"
        async with asyncio.timeout(route.timeout_seconds):
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, verify=True,
                timeout=route.timeout_seconds,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as client:
                async with client.stream(
                    "GET", pinned, headers=headers, auth=auth,
                    extensions={"sni_hostname": original.host},
                ) as response:
                    if (300 <= response.status_code < 400
                            or response.headers.get("content-encoding", "identity").lower() != "identity"):
                        raise ProbeRejected()
                    length = response.headers.get("content-length")
                    if length is not None and (not length.isascii() or not length.isdecimal()
                                               or len(length) > 8 or int(length) > route.max_response_bytes):
                        raise ProbeRejected()
                    data = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=4096):
                        if len(data) + len(chunk) > route.max_response_bytes:
                            raise ProbeRejected()
                        data.extend(chunk)
                    if length is not None and len(data) != int(length):
                        raise ProbeRejected()
                    body = bytes(data)
                    if 200 <= response.status_code < 300:
                        # Bound structure and reject duplicate keys before the
                        # shared auth executor or legacy preview parses JSON.
                        parsed = parse_bounded_json(body)
                        if secrets:
                            # Fail closed on known credential echoes even in
                            # arbitrary event fields or keys. Not a general DLP.
                            def check(value):
                                if isinstance(value,dict):
                                    for k,v in value.items():
                                        check(k)
                                        check(v)
                                elif isinstance(value,list):
                                    for item in value:
                                        check(item)
                                elif isinstance(value,(str,int,float)):
                                    text=str(value)
                                    if any(secret and (text==secret or
                                           len(secret)>=8 and secret in text) for secret in secrets):
                                        raise ProbeRejected()
                            check(parsed)
                            check(dict(response.headers))
                    if secrets and not 200 <= response.status_code < 300:
                        raise ProbeRejected()
                    return httpx.Response(
                        response.status_code, headers=response.headers, content=body,
                        request=httpx.Request("GET", original),
                    )
