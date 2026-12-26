"""Bounded public client metadata; no remote fetching or grant authority."""
from dataclasses import dataclass
import json
import re
from urllib.parse import parse_qsl, urlsplit
import ipaddress

MAX_METADATA_BYTES = 16384


def is_cimd_id(value: str) -> bool:
    if type(value) is not str or len(value)>255 or not _secure_url(value):
        return False
    parsed=urlsplit(value)
    if parsed.scheme!="https" or not parsed.path or parsed.path=="/" or parsed.query:
        return False
    host=parsed.hostname
    if not host or "." not in host or host.endswith(".localhost") or host=="localhost":
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def _secure_url(url: str) -> bool:
    try:
        if type(url) is not str or "\\" in url:
            return False
        parsed = urlsplit(url)
        port = parsed.port
        return bool(parsed.hostname and not parsed.username and not parsed.password
                    and "#" not in url and not any(c.isspace() or ord(c)<32 or ord(c)==127 for c in url)
                    and (parsed.scheme == "https" or (
                        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1","::1","localhost"})))
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class RegisteredClient:
    client_id: str
    redirect_uris: tuple[str, ...]
    revision: int = 0

    def __post_init__(self):
        if (type(self.revision) is not int or self.revision < 0
                or not isinstance(self.client_id,str) or not (re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", self.client_id) or is_cimd_id(self.client_id))
                or type(self.redirect_uris) is not tuple or not 1 <= len(self.redirect_uris) <= 16
                or any(type(uri) is not str for uri in self.redirect_uris)
                or len(set(self.redirect_uris)) != len(self.redirect_uris)):
            raise ValueError("invalid registered client")
        for url in self.redirect_uris:
            if not isinstance(url, str) or not _secure_url(url) or len(url)>2048:
                raise ValueError("invalid registered redirect")
            if {k for k,_ in parse_qsl(urlsplit(url).query)} & {"code","state","iss","error","error_description"}:
                raise ValueError("reserved redirect parameter")


@dataclass(frozen=True)
class ClientMetadata:
    client: RegisteredClient
    name: str
    kind: str


def _unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError("duplicate metadata field")
        result[key]=value
    return result


def parse_metadata(raw: bytes, *, client_id: str, cimd: bool) -> ClientMetadata:
    """Validate an explicitly obtained document. Never resolve a URL here.

    Restricted public-client profile; descriptive optional metadata is not
    fetched or used as authority. Exact URI spelling is preserved.
    """
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_METADATA_BYTES:
        raise ValueError("invalid metadata size")
    try:
        value=json.loads(raw.decode("utf-8"),object_pairs_hook=_unique,
                         parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid constant")))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid client metadata") from None
    if type(value) is not dict:
        raise ValueError("invalid client metadata")
    if cimd:
        if not is_cimd_id(client_id) or value.get("client_id") != client_id:
            raise ValueError("metadata client identifier mismatch")
    elif "client_id" in value or is_cimd_id(client_id):
        raise ValueError("registration assigns client identifier")
    name=value.get("client_name","")
    if type(name) is not str or not name.strip() or len(name)>128 or any(ord(c)<32 for c in name):
        raise ValueError("invalid client name")
    if (value.get("token_endpoint_auth_method","none")!="none"
            or value.get("response_types",["code"])!=["code"]
            or value.get("scope","control.read")!="control.read"
            or value.get("application_type","native") not in ("native","web")
            or {"client_secret","client_secret_expires_at","jwks","jwks_uri"}.intersection(value)):
        raise ValueError("unsupported client profile")
    grants=value.get("grant_types",["authorization_code","refresh_token"])
    if (type(grants) is not list or any(type(x) is not str for x in grants)
            or len(grants)!=len(set(grants)) or set(grants)!={"authorization_code","refresh_token"}):
        raise ValueError("unsupported grant types")
    uris=value.get("redirect_uris")
    if type(uris) is not list:
        raise ValueError("redirect URIs required")
    client=RegisteredClient(client_id,tuple(uris))
    return ClientMetadata(client,name,"cimd" if cimd else "registered")
