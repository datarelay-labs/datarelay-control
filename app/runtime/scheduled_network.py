"""Server-owned restricted scheduler network profile; no public grant API."""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from datetime import datetime
from app.config_concurrency import as_utc
from app.http.saved_credential import require_saved_resource_auth

from app.config import settings
from app.http.bounded_probe import ApprovedProbeRoute
from app.http.shared_request_builder import build_shared_http_request
from app.runtime.numeric_cursor import numeric_cursor, NumericCursor, PARAM, PATH

_STATIC_STREAM_KEYS = frozenset({"method","endpoint","event_array_path","event_root_path",
                                 "pagination","union_schema"})


class ScheduledNetworkRejected(ValueError):
    def __init__(self):
        super().__init__("SCHEDULED_NETWORK_PROFILE_UNAVAILABLE_OR_CHANGED")


def digest(value):
    if isinstance(value, ApprovedProbeRoute):
        value = asdict(value)
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",",":"),
        ensure_ascii=True, allow_nan=False).encode("ascii")).hexdigest()


@dataclass(frozen=True, repr=False)
class ScheduledNetworkProfile:
    stream_id: int
    connector_id: int
    source_id: int
    source: ApprovedProbeRoute
    routes: tuple[tuple[int, int, int], ...]  # route ID, destination ID, literal UDP port
    cursor: NumericCursor | None = None
    credential_revision: str | None = None
    auth_type: str = "NO_AUTH"
    tcp_route_ids: tuple[int,...] = ()

    @property
    def fingerprint(self):
        data=asdict(self)
        if self.cursor is None:
            data.pop("cursor")  # preserve previously persisted static fingerprints
        if self.credential_revision is None:
            data.pop("credential_revision")
            data.pop("auth_type")
        if not self.tcp_route_ids:
            data.pop("tcp_route_ids")
        return digest(data)

    def require_source(self, source_config, stream_config, checkpoint, *, source_updated_at=None):
        # Restricted static or explicitly bound numeric cursor request,
        # with optional exact saved credential revision; no proxy or overrides.
        try:
            spec=numeric_cursor(stream_config)
            auth=require_saved_resource_auth(source_config)
            if self.credential_revision is not None:
                if isinstance(source_updated_at,datetime):
                    source_updated_at=as_utc(source_updated_at).isoformat()
                if source_updated_at!=self.credential_revision:
                    raise ScheduledNetworkRejected()
            if (spec != self.cursor
                    or set(stream_config) - (_STATIC_STREAM_KEYS | ({"incremental_fetch","params"} if spec else set()))
                    or stream_config.get("method") != "GET"
                    or spec is None and stream_config.get("pagination", {"type":"none"}) != {"type":"none"}
                    or source_config.get("http_proxy") or source_config.get("proxy_url")
                    or source_config.get("verify_ssl", True) is not True
                    or auth["auth_type"] != self.auth_type):
                raise ScheduledNetworkRejected()
            planned = build_shared_http_request(source_config=source_config,
                stream_config=stream_config,mode="runtime",checkpoint_value=checkpoint)
            baseline = build_shared_http_request(source_config=source_config,
                stream_config=stream_config,mode="runtime",checkpoint_value=None)
            query=spec.query(checkpoint) if spec is not None else None
            expected_params={query[0]:str(query[1])} if query else {}
            if ((spec is None and planned != baseline) or planned.url != self.source.url or planned.method != "GET"
                    or planned.params != expected_params or planned.normalized_json_body is not None
                    or planned.stream_headers):
                raise ScheduledNetworkRejected()
            # The generic product create service supplies these fixed
            # nonsecret defaults. Permit only those exact header values.
            safe = {"accept":"application/json, text/plain, */*",
                    "content-type":"application/json"}
            headers = planned.connector_headers
            if (len({k.lower() for k in headers}) != len(headers)
                    or any(safe.get(k.lower()) != v for k,v in headers.items())):
                raise ScheduledNetworkRejected()
            return query
        except Exception:
            raise ScheduledNetworkRejected() from None

    def require_destination(self, route_id, destination_type, config, *, destination_id=None):
        matches = [r for r in self.routes if r[0] == route_id]
        if len(matches) != 1 or type(config) is not dict:
            raise ScheduledNetworkRejected()
        _, dest_id, port = matches[0]
        timeout = config.get("timeout_seconds")
        if (destination_id is not None and destination_id != dest_id
                or destination_type != ("SYSLOG_TCP" if route_id in self.tcp_route_ids else "SYSLOG_UDP")
                or config.get("host") != "127.0.0.1"
                or type(config.get("port")) is not int or config["port"] != port
                or type(timeout) not in (int,float) or not math.isfinite(timeout)
                or not 0.1 <= timeout <= 2):
            raise ScheduledNetworkRejected()

    def require_context(self, runtime_stream):
        if (type(runtime_stream) is not dict or runtime_stream.get("id") != self.stream_id
                or runtime_stream.get("connector_id") != self.connector_id
                or runtime_stream.get("source_id") != self.source_id
                or runtime_stream.get("source_type") != "HTTP_API_POLLING"):
            raise ScheduledNetworkRejected()
        routes = runtime_stream.get("routes") or []
        if sorted(r.get("id") for r in routes) != [r[0] for r in self.routes]:
            raise ScheduledNetworkRejected()
        for r in routes:
            dest = r.get("destination") or {}
            if not dest.get("enabled"):
                raise ScheduledNetworkRejected()
            self.require_destination(r.get("id"),dest.get("destination_type"),dest.get("config"),
                                     destination_id=dest.get("id"))


def configured_profile(stream_id):
    """Resolve the current server setting. Never read policy from tool input."""
    raw = settings.GDC_MCP_SCHEDULED_NETWORK.get(str(stream_id))
    if raw is None:
        return None
    try:
        # Independently observed host-owned loopback UDP/TCP receivers.
        # No production policy is accepted.
        if settings.APP_ENV.lower() not in {"development","test","testing"}:
            raise ScheduledNetworkRejected()
        required={"connector_id","source_id","source","routes"}
        if type(raw) is not dict or not required <= set(raw) or set(raw)-required-{"cursor","credential"}:
            raise ScheduledNetworkRejected()
        if any(type(raw[k]) is not int or raw[k]<=0 for k in ("connector_id","source_id")):
            raise ScheduledNetworkRejected()
        source = ApprovedProbeRoute(**raw["source"])
        if source.address != "127.0.0.1" or not source.url.startswith("http://127.0.0.1:"):
            raise ScheduledNetworkRejected()
        routes = raw["routes"]
        if type(routes) is not list or not 1<=len(routes)<=16:
            raise ScheduledNetworkRejected()
        entries = []
        tcp_routes=[]
        for row in routes:
            keys={"route_id","destination_id","port"}
            if (type(row) is not dict or not keys<=set(row) or set(row)-keys-{"destination_type"}
                    or any(type(row[k]) is not int or row[k]<=0 for k in keys)
                    or not 1024<=row["port"]<=65535
                    or row.get("destination_type","SYSLOG_UDP") not in {"SYSLOG_UDP","SYSLOG_TCP"}):
                raise ScheduledNetworkRejected()
            entries.append((row["route_id"],row["destination_id"],row["port"]))
            if row.get("destination_type")=="SYSLOG_TCP":
                tcp_routes.append(row["route_id"])
        if len({r[0] for r in entries})!=len(entries):
            raise ScheduledNetworkRejected()
        cursor=None
        if "cursor" in raw:
            choice=raw["cursor"]
            if (type(choice) is not dict or set(choice)!={"field_path","parameter"}
                    or any(type(v) is not str for v in choice.values())
                    or not PATH.fullmatch(choice["field_path"]) or not PARAM.fullmatch(choice["parameter"])):
                raise ScheduledNetworkRejected()
            cursor=NumericCursor(**choice)
        revision=None
        auth_type="NO_AUTH"
        if "credential" in raw:
            credential=raw["credential"]
            if (type(credential) is not dict or set(credential)!={"source_updated_at","auth_type"}
                    or credential["auth_type"] not in {"BASIC","BEARER","API_KEY"}
                    or type(credential["source_updated_at"]) is not str):
                raise ScheduledNetworkRejected()
            parsed=datetime.fromisoformat(credential["source_updated_at"])
            if parsed.tzinfo is None:
                raise ScheduledNetworkRejected()
            revision=as_utc(parsed).isoformat()
            auth_type=credential["auth_type"]
        return ScheduledNetworkProfile(stream_id,raw["connector_id"],raw["source_id"],
                                       source,tuple(sorted(entries)),cursor,revision,auth_type,tuple(sorted(tcp_routes)))
    except Exception:
        raise ScheduledNetworkRejected() from None


def require_current_profile(stream_id, fingerprint):
    profile = configured_profile(stream_id)
    if profile is None or profile.fingerprint != fingerprint:
        raise ScheduledNetworkRejected()
    return profile
