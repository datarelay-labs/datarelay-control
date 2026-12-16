"""Bounded OAuth form parsing independent of the optional MCP SDK."""
import re
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import JSONResponse

MAX_FORM = 8192
HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache",
           "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}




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
