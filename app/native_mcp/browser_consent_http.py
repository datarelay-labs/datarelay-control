"""Isolated browser consent HTTP surface. Never included by app.main."""
import re
import secrets
from functools import partial
from urllib.parse import urlsplit

import anyio
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from app.native_mcp.client_contract import _secure_url
from app.native_mcp.consent_contract import ConsentRequest
from app.native_mcp.grant_store import GrantRejected
from app.native_mcp.wire_contract import _decode, _form, _shape, WireError, HEADERS


def build_browser_consent_probe(*, service, registry, origin: str):
    parts=urlsplit(origin)
    if (not _secure_url(origin) or parts.path or parts.query
            or origin != service.store.issuer or registry.issuer != origin
            or registry.resource != service.store.resource):
        raise ValueError("canonical same-origin consent required")
    cookie="__Host-control-mcp-browser" if parts.scheme=="https" else "control-mcp-fixture-browser"
    headers=HEADERS|{"Content-Security-Policy":"default-src 'none'; frame-ancestors 'none'",
                     "X-Frame-Options":"DENY"}

    def error(status):
        return JSONResponse({"error":"authorization_request_rejected"},status_code=status,headers=headers)

    def proof(request):
        value=request.cookies.get(cookie)
        if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}",value):
            raise GrantRejected()
        return value

    async def start(request):
        try:
            values=_decode(request.scope["query_string"])
            _shape(values,("client_id","redirect_uri","response_type","code_challenge",
                           "code_challenge_method","state","scope","resource"))
            if values["response_type"]!="code" or values["code_challenge_method"]!="S256":
                raise GrantRejected()
            client=await anyio.to_thread.run_sync(registry.lookup,values["client_id"])
            if client is None:
                raise GrantRejected()
            binding=ConsentRequest(values["client_id"],values["redirect_uri"],values["resource"],
                values["code_challenge"],values["state"],values["scope"],client.revision)
            try:
                browser=proof(request)
            except GrantRejected:
                browser=secrets.token_urlsafe(32)
            ref=await anyio.to_thread.run_sync(partial(service.begin,binding,browser_proof=browser))
            result=RedirectResponse(origin+"/consent#"+ref,status_code=303,headers=headers)
            result.set_cookie(cookie,browser,httponly=True,secure=parts.scheme=="https",
                              samesite="lax",path="/",max_age=service.lifetime)
            return result
        except (GrantRejected,WireError,ValueError):
            return error(400)
        except Exception:
            return error(503)

    async def submit(request, *, decision):
        try:
            if request.headers.getlist("origin") != [origin]:
                raise GrantRejected()
            values=await _form(request)
            _shape(values,("reference","decision") if decision else ("reference",))
            browser=proof(request)
            if decision:
                if values["decision"] not in ("approve","deny"):
                    raise GrantRejected()
                destination=await anyio.to_thread.run_sync(partial(service.complete,request,
                    reference=values["reference"],browser_proof=browser,approved=values["decision"]=="approve"))
                return JSONResponse({"redirect_uri":destination},headers=headers)
            result=await anyio.to_thread.run_sync(partial(service.review,request,
                reference=values["reference"],browser_proof=browser))
            return JSONResponse(result,headers=headers)
        except (GrantRejected,WireError,ValueError):
            return error(403)
        except Exception:
            return error(503)

    async def review(request):
        return await submit(request,decision=False)

    async def complete(request):
        return await submit(request,decision=True)

    return Starlette(routes=[Route("/authorize",start,methods=["GET"]),
        Route("/consent/review",review,methods=["POST"]),
        Route("/consent/complete",complete,methods=["POST"])])
