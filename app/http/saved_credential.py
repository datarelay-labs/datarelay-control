"""Bounded HTTP resource authentication using only existing saved Source fields.

No new credential store, token acquisition, permission or caller secret.
"""
import re
from app.connectors.auth import normalize_connector_auth
from app.http.bounded_probe import _FORBIDDEN_HEADERS

SAFE_RESOURCE_HEADERS={"accept":"application/json, text/plain, */*",
                       "content-type":"application/json"}
_AUTH_KEYS={
    "NO_AUTH":{"auth_type"},
    "BASIC":{"auth_type","basic_username","basic_password"},
    "BEARER":{"auth_type","bearer_token"},
    "API_KEY":{"auth_type","api_key_name","api_key_value","api_key_location"},
}


class SavedCredentialRejected(ValueError):
    def __init__(self):
        super().__init__("SAVED_RESOURCE_CREDENTIAL_PROFILE_UNSUPPORTED")


def _text(value):
    return (type(value) is str and bool(value.strip()) and len(value.encode("utf-8"))<=4096
            and all(ord(c)>=32 and ord(c)!=127 for c in value))


def require_saved_resource_auth(config, *, exact_auth=None):
    """Select one non-refreshing product strategy; refuse ambiguous overrides."""
    if type(config) is not dict or "auth" in config:
        raise SavedCredentialRejected()
    auth=normalize_connector_auth(config)
    kind=auth["auth_type"]
    if kind not in _AUTH_KEYS:
        raise SavedCredentialRejected()
    if exact_auth is not None:
        keys=set(exact_auth)
        # Preserve the existing product normalization's legacy aliases,
        # but never accept both forms of the same credential.
        valid=keys==_AUTH_KEYS[kind]
        if kind=="BEARER":
            valid=valid or keys=={"auth_type","token"}
        elif kind=="BASIC":
            valid=valid or keys in ({"auth_type","username","password"},
                {"auth_type","username","basic_password"},{"auth_type","basic_username","password"})
        elif kind=="API_KEY":
            valid=valid or keys=={"auth_type","key_name","key_value","location"}
        elif kind=="NO_AUTH":
            valid=valid or not keys
        if not valid:
            raise SavedCredentialRejected()
    if kind=="BASIC":
        if not _text(auth["username"]) or ":" in auth["username"] or not _text(auth["password"]):
            raise SavedCredentialRejected()
    elif kind=="BEARER":
        if not _text(auth["token"]) or any(c.isspace() for c in auth["token"]):
            raise SavedCredentialRejected()
    elif kind=="API_KEY":
        name=auth["api_key_name"]
        if (auth["api_key_location"] not in {"header","headers"}
                or not _text(name) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",name)
                or name.lower() in _FORBIDDEN_HEADERS | set(SAFE_RESOURCE_HEADERS)
                    | {"cookie","set-cookie"}
                or not _text(auth["api_key_value"])):
            raise SavedCredentialRejected()
    return auth


def require_resource_headers(headers, stream_headers, auth):
    if auth["auth_type"]=="NO_AUTH":
        return
    # A credential-bearing probe must not allow a generic header override
    # to replace the saved authentication or introduce a second secret.
    if (stream_headers or type(headers) is not dict
            or len({k.lower() for k in headers}) != len(headers)
            or any(SAFE_RESOURCE_HEADERS.get(k.lower())!=v for k,v in headers.items())):
        raise SavedCredentialRejected()

def resource_auth_for_executor(config):
    """Translate the same normalized saved fields to existing preview schema."""
    auth=require_saved_resource_auth(config)
    kind=auth["auth_type"]
    if kind=="BASIC":
        return {"basic_username":auth["username"],"basic_password":auth["password"]}
    if kind=="BEARER":
        return {"bearer_token":auth["token"]}
    if kind=="API_KEY":
        return {"api_key_name":auth["api_key_name"],"api_key_value":auth["api_key_value"],
                "api_key_location":auth["api_key_location"]}
    return {}
