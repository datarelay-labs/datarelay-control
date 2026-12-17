"""Isolated CIMD network retrieval; never grants or registers a client."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import httpx

from app.native_mcp.client_contract import (
    MAX_METADATA_BYTES, ClientMetadata, is_cimd_id, parse_metadata,
)

# Conservative additional denials for globally marked special-use ranges.
_SPECIAL_V4 = tuple(map(ipaddress.ip_network, (
    "192.0.0.0/24", "192.31.196.0/24", "192.52.193.0/24",
    "192.88.99.0/24", "192.175.48.0/24",
)))
_SPECIAL_V6 = tuple(map(ipaddress.ip_network, (
    "2001::/23", "2002::/16", "2620:4f:8000::/48", "3fff::/20",
)))
_GLOBAL_V6 = ipaddress.ip_network("2000::/3")


class BoundedDNS:
    """Limit actual OS DNS tasks, including work surviving cancellation.

    No executor backlog is admitted. Slots are returned by the underlying
    concurrent future, not by a timed-out asyncio caller.
    """
    def __init__(self, workers: int):
        if type(workers) is not int or not 1 <= workers <= 64:
            raise ValueError("invalid DNS worker limit")
        self._slots = BoundedSemaphore(workers)
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cimd-dns")

    async def resolve(self, host: str):
        if not self._slots.acquire(blocking=False):
            raise ValueError("metadata DNS capacity exhausted")
        try:
            future = self._executor.submit(socket.getaddrinfo, host, 443,
                type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return await asyncio.wrap_future(future)

    def shutdown(self):
        self._executor.shutdown(wait=True, cancel_futures=True)


# Provisional process-level bound, independent of durable scope leases.
_DNS = BoundedDNS(4)


def _public_address(value: str):
    if "%" in value:
        raise ValueError("scoped metadata address")
    addr = ipaddress.ip_address(value)
    if not addr.is_global or addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        raise ValueError("non-public metadata address")
    if addr.version == 4:
        if any(addr in net for net in _SPECIAL_V4):
            raise ValueError("special-use metadata address")
    elif addr not in _GLOBAL_V6 or any(addr in net for net in _SPECIAL_V6):
        raise ValueError("special-use metadata address")
    return addr


async def fetch_cimd(client_id: str, *, authenticated: bool) -> ClientMetadata:
    """Candidate-only retrieval after trusted caller authenticates the user.

    No redirects, ambient proxies, cookies or secondary metadata URL fetches.
    Each request gets its own transport; TLS authenticates the original host
    while TCP targets one checked numeric IP. No automatic enrollment.
    """
    if authenticated is not True or not is_cimd_id(client_id):
        raise ValueError("metadata retrieval not permitted")
    parsed = urlsplit(client_id)
    host = parsed.hostname
    if (parsed.port not in (None, 443) or not client_id.isascii()
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
            or any(not label or len(label) > 63 or label.startswith("-")
                   or label.endswith("-") for label in host.split("."))):
        raise ValueError("unsupported metadata URL")
    try:
        async with asyncio.timeout(5):
            answers = await _DNS.resolve(host)
            if not 0 < len(answers) <= 32:
                raise ValueError("invalid metadata DNS response")
            addresses = [_public_address(answer[4][0]) for answer in answers]
            ip = addresses[0]
            authority = str(ip) if ip.version == 4 else f"[{ip}]"
            target = httpx.URL(f"https://{authority}{parsed.path}")
            if target.raw_path != parsed.path.encode("ascii"):
                raise ValueError("metadata path normalization not permitted")
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=4,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as http:
                async with http.stream(
                    "GET", target,
                    headers={"Host": parsed.netloc, "Accept": "application/json",
                             "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": host},
                ) as response:
                    if (response.status_code != 200
                            or response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
                            or response.headers.get("content-encoding", "identity").lower() != "identity"):
                        raise ValueError("invalid metadata response")
                    length = response.headers.get("content-length")
                    if length is not None and (not length.isascii() or not length.isdecimal()
                                               or len(length) > 5 or int(length) > MAX_METADATA_BYTES):
                        raise ValueError("invalid metadata length")
                    data = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=4096):
                        if len(data) + len(chunk) > MAX_METADATA_BYTES:
                            raise ValueError("metadata response too large")
                        data.extend(chunk)
                    return parse_metadata(bytes(data), client_id=client_id, cimd=True)
    except (OSError, TimeoutError, httpx.HTTPError, UnicodeError):
        raise ValueError("metadata retrieval failed") from None
