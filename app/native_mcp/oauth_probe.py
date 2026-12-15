"""Unmounted OAuth wire qualification adapter, not a product login endpoint.

Only explicitly provisioned public PKCE clients and a trusted consent adapter
are supported. No default identity, credential issuance route in Control,
remote metadata fetch, dynamic registration or public mount.
"""
from dataclasses import dataclass
from functools import partial
import re
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import anyio
from mcp.shared.auth import OAuthMetadata, OAuthToken
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from app.native_mcp.grant_store import GrantRejected, GrantStore, Identity

MAX_FORM = 8192
SCOPE = "control.read"
HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache",
           "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


def _secure_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        port = parsed.port
        return bool(parsed.hostname and not parsed.username and not parsed.password
                    and not parsed.fragment and not any(c.isspace() or ord(c)<32 for c in url)
                    and (parsed.scheme == "https" or (
                        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1","::1","localhost"})))
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class RegisteredClient:
    client_id: str
    redirect_uris: tuple[str, ...]

    def __post_init__(self):
        if (not isinstance(self.client_id,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", self.client_id)
                or not self.redirect_uris or len(set(self.redirect_uris)) != len(self.redirect_uris)):
            raise ValueError("invalid registered client")
        for url in self.redirect_uris:
            if not _secure_url(url) or len(url)>2048:
                raise ValueError("invalid registered redirect")
            if {k for k,_ in parse_qsl(urlsplit(url).query)} & {"code","state","iss","error","error_description"}:
                raise ValueError("reserved redirect parameter")


@dataclass(frozen=True)
class ConsentRequest:
    client_id: str
    redirect_uri: str
    resource: str
    challenge: str
    state: str
    scope: str = SCOPE


class WireError(ValueError):
    def __init__(self,error="invalid_request",status=400):
        self.error,self.status=error,status


def _decode(raw: bytes) -> dict[str,str]:
    if len(raw)>MAX_FORM:
        raise WireError(status=413)
    try:
        text=raw.decode("ascii")
        if re.search(r"%(?![0-9A-Fa-f]{2})",text):
            raise ValueError()
        pairs=parse_qsl(text,keep_blank_values=True,strict_parsing=True,
                        encoding="utf-8",errors="strict",max_num_fields=16)
    except (ValueError,UnicodeError):
        raise WireError() from None
    values=dict(pairs)
    if len(values)!=len(pairs):
        raise WireError()
    return values


async def _form(request: Request) -> dict[str,str]:
    if request.headers.get("content-type","").split(";",1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise WireError(status=415)
    body=bytearray()
    async for chunk in request.stream():
        if len(body)+len(chunk)>MAX_FORM:
            raise WireError(status=413)
        body.extend(chunk)
    return _decode(bytes(body))


def _shape(values, required, optional=()):
    if not set(required)<=values.keys() or values.keys()-set(required)-set(optional):
        raise WireError()
    if any(not values[key] for key in required):
        raise WireError()


def _error(exc: WireError):
    return JSONResponse({"error":exc.error},status_code=exc.status,headers=HEADERS)


def build_oauth_issuer_probe(*, store: GrantStore, clients: tuple[RegisteredClient,...],
                             consume_consent: Callable) -> Starlette:
    """Consent adapter must atomically consume a verified human approval.

    The adapter receives the validated entire request binding and HTTP request.
    It must return a current Identity only for a matching, approved, single-use
    consent; it must never derive identity from caller-supplied role/user fields.
    This factory intentionally cannot render login/consent or register clients.
    """
    registry={c.client_id:c for c in clients}
    if not registry or len(registry)!=len(clients) or not callable(consume_consent):
        raise ValueError("explicit registry and consent authority required")
    issuer=store.issuer
    if (not _secure_url(issuer) or urlsplit(issuer).query or urlsplit(issuer).path
            or not _secure_url(store.resource)):
        raise ValueError("explicit canonical root issuer and resource required")
    meta=OAuthMetadata(
        issuer=issuer, authorization_endpoint=issuer+"/authorize",
        token_endpoint=issuer+"/token",revocation_endpoint=issuer+"/revoke",
        scopes_supported=[SCOPE],response_types_supported=["code"],
        grant_types_supported=["authorization_code","refresh_token"],
        token_endpoint_auth_methods_supported=["none"],
        revocation_endpoint_auth_methods_supported=["none"],
        code_challenge_methods_supported=["S256"],
        authorization_response_iss_parameter_supported=True,
    )

    def client(values):
        found=registry.get(values.get("client_id"))
        if found is None:
            raise WireError("invalid_client",401)
        return found

    async def metadata(_):
        return JSONResponse(meta.model_dump(mode="json",exclude_none=True),headers=HEADERS)

    async def authorize(request):
        try:
            values=_decode(request.scope["query_string"])
            _shape(values,("client_id","redirect_uri","response_type","code_challenge",
                           "code_challenge_method","state","scope","resource"))
            registered=client(values)
            if values["redirect_uri"] not in registered.redirect_uris:
                raise WireError()
            if values["response_type"]!="code":
                raise WireError("unsupported_response_type")
            if values["scope"]!=SCOPE:
                raise WireError("invalid_scope")
            if values["resource"]!=store.resource:
                raise WireError("invalid_target")
            if values["code_challenge_method"]!="S256" or not re.fullmatch(r"[A-Za-z0-9_-]{43}",values["code_challenge"]):
                raise WireError()
            if len(values["state"])>512 or not store.enabled():
                raise WireError("access_denied",403)
            binding=ConsentRequest(registered.client_id,values["redirect_uri"],values["resource"],
                                   values["code_challenge"],values["state"])
            identity=await consume_consent(request,binding)
            if not isinstance(identity,Identity):
                raise WireError("access_denied",403)
            code=await anyio.to_thread.run_sync(partial(store.start_code,identity=identity,
                client_id=binding.client_id,redirect_uri=binding.redirect_uri,
                registered_redirect_uri=binding.redirect_uri,challenge=binding.challenge,
                resource=binding.resource,consented=True))
            parts=urlsplit(binding.redirect_uri)
            # Preserve the exact registered URI, appending only server-generated
            # code, echoed state, and configured issuer.
            query=parts.query+("&" if parts.query else "")+urlencode(
                {"code":code,"state":binding.state,"iss":issuer})
            return RedirectResponse(urlunsplit(parts._replace(query=query)),status_code=302,headers=HEADERS)
        except WireError as exc:
            return _error(exc)
        except GrantRejected:
            return _error(WireError("access_denied",403))
        except Exception:
            return _error(WireError("temporarily_unavailable",503))

    async def token(request):
        try:
            values=await _form(request)
            registered=client(values)
            kind=values.get("grant_type")
            if kind=="authorization_code":
                _shape(values,("grant_type","client_id","resource","code","redirect_uri","code_verifier"))
                if values["redirect_uri"] not in registered.redirect_uris:
                    raise WireError("invalid_grant")
                operation=partial(store.exchange_code,values["code"],client_id=registered.client_id,
                    resource=values["resource"],redirect_uri=values["redirect_uri"],verifier=values["code_verifier"])
            elif kind=="refresh_token":
                _shape(values,("grant_type","client_id","resource","refresh_token"),("scope",))
                if values.get("scope",SCOPE)!=SCOPE:
                    raise WireError("invalid_scope")
                operation=partial(store.refresh,values["refresh_token"],client_id=registered.client_id,
                                  resource=values["resource"])
            else:
                raise WireError("unsupported_grant_type")
            if values["resource"]!=store.resource:
                raise WireError("invalid_target")
            pair=await anyio.to_thread.run_sync(operation)
            result=OAuthToken(access_token=pair.access_token,refresh_token=pair.refresh_token,
                              expires_in=max(0,pair.expires_at-int(store.clock())),scope=SCOPE)
            return JSONResponse(result.model_dump(exclude_none=True),headers=HEADERS)
        except WireError as exc:
            return _error(exc)
        except GrantRejected:
            return _error(WireError("invalid_grant"))
        except Exception:
            return _error(WireError("temporarily_unavailable",503))

    async def revoke(request):
        try:
            values=await _form(request)
            _shape(values,("client_id","resource","token"),("token_type_hint",))
            registered=client(values)
            if values["resource"]!=store.resource:
                raise WireError("invalid_target")
            try:
                await anyio.to_thread.run_sync(partial(store.revoke,values["token"],
                    client_id=registered.client_id,resource=values["resource"]))
            except GrantRejected:
                # Do not reveal whether a proof existed or belonged to another client.
                pass
            return Response(status_code=200,headers=HEADERS)
        except WireError as exc:
            return _error(exc)
        except Exception:
            return _error(WireError("temporarily_unavailable",503))

    return Starlette(routes=[
        Route("/.well-known/oauth-authorization-server",metadata,methods=["GET"]),
        Route("/authorize",authorize,methods=["GET"]),
        Route("/token",token,methods=["POST"]),
        Route("/revoke",revoke,methods=["POST"]),
    ])
