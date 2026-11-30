"""OpenID Connect client: authorization code flow with PKCE, no extra dependency.

The ID token comes straight from the provider's token endpoint over TLS, authenticated
with the client secret, so its signature is not checked (OpenID Connect Core 3.1.3.7);
issuer, audience, expiry and nonce are.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from urllib.parse import urlencode, urlparse

import httpx

from .. import __version__
from ..config import Config

DISCOVERY_TTL = 3600
TIMEOUT = 10.0


class OidcError(Exception):
    """Login failed; the message is shown to the user."""


def http_client() -> httpx.Client:
    """Replaced in tests."""
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": f"as-stats-python/{__version__}"})


def _secure(url: str) -> bool:
    """HTTPS, or plain HTTP to the local machine only (the ID token signature is not checked)."""
    parsed = urlparse(url)
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")


_discovery: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def discovery(cfg: Config) -> dict:
    with _lock:
        cached = _discovery.get(cfg.oidc_issuer)
        if cached and cached[0] > time.monotonic():
            return cached[1]
    if not _secure(cfg.oidc_issuer):
        raise OidcError("the issuer URL must use HTTPS")
    url = f"{cfg.oidc_issuer}/.well-known/openid-configuration"
    try:
        with http_client() as http:
            r = http.get(url)
            r.raise_for_status()
            doc = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise OidcError("the identity provider is not reachable") from exc
    for key in ("issuer", "authorization_endpoint", "token_endpoint"):
        if not doc.get(key):
            raise OidcError(f"the identity provider's discovery document has no {key}")
    if str(doc["issuer"]).rstrip("/") != cfg.oidc_issuer:
        raise OidcError("the identity provider announces another issuer than ASSTATS_OIDC_ISSUER")
    for key in ("token_endpoint", "userinfo_endpoint"):
        if doc.get(key) and not _secure(doc[key]):
            raise OidcError(f"the identity provider's {key} must use HTTPS")
    with _lock:
        _discovery[cfg.oidc_issuer] = (time.monotonic() + DISCOVERY_TTL, doc)
    return doc


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def new_flow() -> dict:
    """Random values for one login attempt, kept in a short-lived cookie."""
    verifier = secrets.token_urlsafe(48)
    return {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": verifier}


def authorization_url(cfg: Config, flow: dict, redirect_uri: str) -> str:
    doc = discovery(cfg)
    challenge = _b64url(hashlib.sha256(flow["verifier"].encode()).digest())
    params = {
        "response_type": "code",
        "client_id": cfg.oidc_client_id,
        "redirect_uri": redirect_uri,
        "scope": cfg.oidc_scopes,
        "state": flow["state"],
        "nonce": flow["nonce"],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    sep = "&" if "?" in doc["authorization_endpoint"] else "?"
    return f"{doc['authorization_endpoint']}{sep}{urlencode(params)}"


def _decode_jwt_payload(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as exc:
        raise OidcError("the identity provider returned an invalid ID token") from exc
    if not isinstance(claims, dict):
        raise OidcError("the identity provider returned an invalid ID token")
    return claims


def fetch_claims(cfg: Config, code: str, flow: dict, redirect_uri: str) -> dict:
    """Exchange the code and return the user's claims (ID token merged with userinfo)."""
    doc = discovery(cfg)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": flow["verifier"],
        "client_id": cfg.oidc_client_id,
    }
    auth = (cfg.oidc_client_id, cfg.oidc_client_secret) if cfg.oidc_client_secret else None
    try:
        with http_client() as http:
            r = http.post(doc["token_endpoint"], data=data, auth=auth, headers={"Accept": "application/json"})
            if r.status_code != 200:
                raise OidcError("the identity provider refused the login code")
            tokens = r.json()
            id_token = tokens.get("id_token")
            if not id_token:
                raise OidcError("the identity provider returned no ID token")
            claims = _decode_jwt_payload(id_token)
            _check_id_token(cfg, doc, claims, flow)
            userinfo_url = doc.get("userinfo_endpoint")
            if userinfo_url and tokens.get("access_token"):
                u = http.get(userinfo_url, headers={"Authorization": f"Bearer {tokens['access_token']}"})
                if u.status_code == 200:
                    info = u.json()
                    if isinstance(info, dict) and info.get("sub") == claims["sub"]:
                        claims = {**claims, **info}
    except (httpx.HTTPError, ValueError) as exc:
        raise OidcError("the identity provider is not reachable") from exc
    return claims


def _check_id_token(cfg: Config, doc: dict, claims: dict, flow: dict) -> None:
    if claims.get("iss") != doc["issuer"]:
        raise OidcError("the ID token was issued by another provider")
    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    if cfg.oidc_client_id not in audiences:
        raise OidcError("the ID token is meant for another client")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp < time.time() - 60:
        raise OidcError("the ID token has expired")
    if not secrets.compare_digest(str(claims.get("nonce", "")), flow["nonce"]):
        raise OidcError("the ID token does not belong to this login")
    if not claims.get("sub"):
        raise OidcError("the ID token has no subject")


def groups_of(cfg: Config, claims: dict) -> set[str]:
    value = claims.get(cfg.oidc_groups_claim)
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return {str(g) for g in value}
    return set()
