"""Server-owned restricted scheduler network profile; no public grant API."""
from dataclasses import asdict, dataclass
import hashlib
import json
import math

from app.config import settings
from app.http.bounded_probe import ApprovedProbeRoute
from app.http.shared_request_builder import build_shared_http_request
from app.connectors.auth import normalize_connector_auth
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

    @property
    def fingerprint(self):
        data=asdict(self)
        if self.cursor is None:
            data.pop("cursor")  # preserve previously persisted static fingerprints
        return digest(data)

    def require_source(self, source_config, stream_config, checkpoint):
        # Restricted unauthenticated static or explicitly bound numeric
        # cursor request: no proxy, overrides, replay or custom headers.
        try:
            spec=numeric_cursor(stream_config)
            if (spec != self.cursor
                    or set(stream_config) - (_STATIC_STREAM_KEYS | ({"incremental_fetch","params"} if spec else set()))
                    or stream_config.get("method") != "GET"
                    or spec is None and stream_config.get("pagination", {"type":"none"}) != {"type":"none"}
                    or source_config.get("http_proxy") or source_config.get("proxy_url")
                    or source_config.get("verify_ssl", True) is not True
                    or normalize_connector_auth(source_config).get("auth_type") != "NO_AUTH"):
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
                or destination_type != "SYSLOG_UDP" or config.get("host") != "127.0.0.1"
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
        # The only independently observed receiver profile today is a
        # host-owned loopback fixture. No production policy is accepted.
        if settings.APP_ENV.lower() not in {"development","test","testing"}:
            raise ScheduledNetworkRejected()
        if type(raw) is not dict or set(raw) not in ({"connector_id","source_id","source","routes"},
                {"connector_id","source_id","source","routes","cursor"}):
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
        for row in routes:
            if (type(row) is not dict or set(row)!={"route_id","destination_id","port"}
                    or any(type(v) is not int or v<=0 for v in row.values())
                    or not 1024<=row["port"]<=65535):
                raise ScheduledNetworkRejected()
            entries.append((row["route_id"],row["destination_id"],row["port"]))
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
        return ScheduledNetworkProfile(stream_id,raw["connector_id"],raw["source_id"],
                                       source,tuple(sorted(entries)),cursor)
    except Exception:
        raise ScheduledNetworkRejected() from None


def require_current_profile(stream_id, fingerprint):
    profile = configured_profile(stream_id)
    if profile is None or profile.fingerprint != fingerprint:
        raise ScheduledNetworkRejected()
    return profile
