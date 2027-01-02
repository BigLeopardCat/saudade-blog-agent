"""Lightweight MCP OAuth 2.1 Authorization Server & Discovery (RFC 9728 / 8414 / 7591).

Enables OAuth-only MCP hosts to connect to `/mcp` securely:
- Authorization requires the owner's `MCP_BLOG_API_TOKEN` as the admin passkey.
- Access & refresh tokens are HMAC-SHA256 signed with dedicated `MCP_OAUTH_SIGNING_SECRET`.
- Enforces PKCE `S256`, redirect URI allowlisting + DCR client binding, CSRF/Origin checks,
  passkey rate limiting, and one-time refresh-token rotation with revocation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from config.settings import settings

logger = logging.getLogger(__name__)
mcp_oauth_router = APIRouter(tags=["mcp-oauth"])

_ACCESS_TTL_S = 3600
_REFRESH_TTL_S = 14 * 86400
_CODE_TTL_S = 180
_CSRF_TTL_S = 600
_MAX_PENDING_CODES = 128
_MAX_REGISTERED_CLIENTS = 256
_MAX_CSRF_TOKENS = 256
_MAX_REVOKED_JTIS = 1024
_PASSKEY_WINDOW_S = 300.0
_PASSKEY_MAX_FAILURES = 5
_DCR_WINDOW_S = 600.0
_DCR_MAX_PER_IP = 10
_TOKEN_FAIL_WINDOW_S = 300.0
_TOKEN_FAIL_MAX = 20
_CSRF_COOKIE_NAME = "mcp_oauth_csrf"
_SUPPORTED_SCOPES: frozenset[str] = frozenset({"blog:admin"})
_DCR_CLIENT_ID_RE = re.compile(r"^mcp_[0-9a-f]{24}$")


@dataclass
class _AuthCode:
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    scope: str
    expires_at: float


_PENDING_CODES: dict[str, _AuthCode] = {}
_REGISTERED_CLIENTS: dict[str, tuple[str, ...]] = {}
_AUTHORIZED_CLIENTS: set[str] = set()
_CSRF_TOKENS: dict[str, float] = {}
_REVOKED_REFRESH_JTIS: dict[str, float] = {}
_PASSKEY_FAILURES: dict[str, list[float]] = {}
_DCR_ATTEMPTS: dict[str, list[float]] = {}
_TOKEN_FAILURES: dict[str, list[float]] = {}
_REVOCATION_POOL: Any | None = None
_REVOCATION_TABLE_READY = False
_REVOCATION_OP_COUNT = 0

_PG_REVOCATION_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_revoked_jti (
        jti         TEXT PRIMARY KEY,
        expires_at  TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS mcp_oauth_revoked_jti_exp_idx
        ON mcp_oauth_revoked_jti (expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
        client_id     TEXT PRIMARY KEY,
        redirect_uris JSONB NOT NULL,
        authorized    BOOLEAN NOT NULL DEFAULT FALSE,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
)


def configure_oauth_revocation_pool(pool: Any | None) -> None:
    """Attach (or detach) the shared PostgreSQL async pool for durable OAuth state."""
    global _REVOCATION_POOL, _REVOCATION_TABLE_READY, _REVOCATION_OP_COUNT
    _REVOCATION_POOL = pool
    _REVOCATION_TABLE_READY = False
    _REVOCATION_OP_COUNT = 0


def _unpack_client_row(row: Any) -> tuple[str, Any, bool] | None:
    """Support both psycopg `dict_row` mappings and positional tuple rows."""
    if isinstance(row, Mapping):
        cid = str(row.get("client_id") or "")
        return (cid, row.get("redirect_uris"), bool(row.get("authorized"))) if cid else None
    if isinstance(row, (tuple, list)) and len(row) >= 3:
        return str(row[0]), row[1], bool(row[2])
    return None


def _unpack_client_uris_row(row: Any) -> tuple[Any, bool] | None:
    """Support both psycopg `dict_row` mappings and positional tuple rows."""
    if isinstance(row, Mapping):
        return row.get("redirect_uris"), bool(row.get("authorized"))
    if isinstance(row, (tuple, list)) and len(row) >= 2:
        return row[0], bool(row[1])
    return None


async def setup_oauth_revocation_table() -> None:
    """Ensure OAuth persistence tables exist and preload registered DCR clients."""
    global _REVOCATION_TABLE_READY
    pool = _REVOCATION_POOL
    if pool is None or _REVOCATION_TABLE_READY:
        return
    async with pool.connection() as conn:
        for stmt in _PG_REVOCATION_SCHEMA:
            await conn.execute(stmt.strip())
        try:
            cur = await conn.execute(
                "SELECT client_id, redirect_uris, authorized FROM mcp_oauth_clients "
                "ORDER BY authorized DESC, created_at DESC LIMIT %s",
                (_MAX_REGISTERED_CLIENTS,),
            )
            rows = await cur.fetchall() if hasattr(cur, "fetchall") else []
            for row in rows or ():
                unpacked = _unpack_client_row(row)
                if unpacked is None:
                    continue
                cid, raw_uris, is_auth = unpacked
                if isinstance(raw_uris, str):
                    try:
                        raw_uris = json.loads(raw_uris)
                    except ValueError:
                        raw_uris = []
                if isinstance(raw_uris, list):
                    uris = tuple(str(u) for u in raw_uris if isinstance(u, str) and u.strip())
                    if cid and uris:
                        _REGISTERED_CLIENTS[cid] = uris
                        if is_auth:
                            _AUTHORIZED_CLIENTS.add(cid)
        except Exception:  # noqa: BLE001
            logger.debug("[mcp.oauth] skip preloading clients on minimal pool", exc_info=True)
    _REVOCATION_TABLE_READY = True


async def _persist_client(
    client_id: str,
    redirect_uris: tuple[str, ...],
    *,
    authorized: bool = False,
) -> None:
    pool = _REVOCATION_POOL
    if pool is None:
        return
    try:
        if not _REVOCATION_TABLE_READY:
            await setup_oauth_revocation_table()
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO mcp_oauth_clients (client_id, redirect_uris, authorized)
                VALUES (%s, %s::jsonb, %s)
                ON CONFLICT (client_id) DO UPDATE
                SET authorized = mcp_oauth_clients.authorized OR EXCLUDED.authorized
                """,
                (client_id, json.dumps(list(redirect_uris)), authorized),
            )
    except Exception:  # noqa: BLE001
        logger.warning("[mcp.oauth] failed to persist OAuth client %s", client_id, exc_info=True)


async def _load_persisted_client(client_id: str) -> tuple[str, ...] | None:
    pool = _REVOCATION_POOL
    if pool is None:
        return None
    try:
        if not _REVOCATION_TABLE_READY:
            await setup_oauth_revocation_table()
        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT redirect_uris, authorized FROM mcp_oauth_clients WHERE client_id = %s",
                (client_id,),
            )
            row = await cur.fetchone()
        unpacked = _unpack_client_uris_row(row) if row else None
        if unpacked is None:
            return None
        raw_uris, is_auth = unpacked
        if isinstance(raw_uris, str):
            raw_uris = json.loads(raw_uris)
        if not isinstance(raw_uris, list):
            return None
        uris = tuple(str(u) for u in raw_uris if isinstance(u, str) and u.strip())
        if uris:
            _REGISTERED_CLIENTS[client_id] = uris
            if is_auth:
                _AUTHORIZED_CLIENTS.add(client_id)
            return uris
    except Exception:  # noqa: BLE001
        logger.warning("[mcp.oauth] failed to load OAuth client %s", client_id, exc_info=True)
    return None


def reset_oauth_state() -> None:
    """Clear in-memory OAuth state (intended for unit test isolation)."""
    _PENDING_CODES.clear()
    _REGISTERED_CLIENTS.clear()
    _AUTHORIZED_CLIENTS.clear()
    _CSRF_TOKENS.clear()
    _REVOKED_REFRESH_JTIS.clear()
    _PASSKEY_FAILURES.clear()
    _DCR_ATTEMPTS.clear()
    _TOKEN_FAILURES.clear()
    _AUTHORIZE_GET_ATTEMPTS.clear()
    configure_oauth_revocation_pool(None)


def _passkey_secret() -> str:
    return (settings.mcp_blog_api_token or "").strip()


def _signing_secret() -> str:
    return (settings.mcp_oauth_signing_secret or "").strip()


def _oauth_enabled() -> bool:
    return bool(_passkey_secret() and _signing_secret())


def _is_trusted_proxy(client_host: str) -> bool:
    if not client_host:
        return False
    try:
        addr = ipaddress.ip_address(client_host.strip())
    except ValueError:
        return False
    raw = (settings.trusted_proxy_cidrs or "").strip()
    for entry in raw.split(","):
        cidr = entry.strip()
        if not cidr:
            continue
        try:
            if addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client and request.client.host else ""
    if _is_trusted_proxy(peer):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            hops = [part.strip() for part in xff.split(",") if part.strip()]
            for hop in reversed(hops):
                if not _is_trusted_proxy(hop):
                    return hop
            if hops:
                return hops[0]
    return peer or "unknown"


def request_origin(request: Request) -> str:
    explicit = (settings.public_base_url or "").strip().rstrip("/")
    if explicit:
        return explicit
    peer = request.client.host if request.client and request.client.host else ""
    if _is_trusted_proxy(peer):
        proto = (
            (request.headers.get("x-forwarded-proto") or request.url.scheme or "https")
            .split(",")[0]
            .strip()
        )
        host = (
            (request.headers.get("x-forwarded-host") or request.headers.get("host") or "")
            .split(",")[0]
            .strip()
        )
        if host:
            return f"{proto}://{host}".rstrip("/")
    scheme = request.url.scheme or "https"
    host = (request.headers.get("host") or request.url.netloc or "").strip()
    if not host:
        return "https://saudade.site"
    return f"{scheme}://{host}".rstrip("/")


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes | None:
    pad = "=" * ((4 - len(text) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except Exception:  # noqa: BLE001
        return None


def _sign_token(prefix: str, claims: dict[str, Any], secret: str) -> str:
    payload = _b64u_encode(
        json.dumps(claims, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    digest = hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest()
    sig = _b64u_encode(digest)
    return f"{prefix}{payload}.{sig}"


def _verify_signed_token(token: str, *, prefix: str, secret: str) -> dict[str, Any] | None:
    if not secret or not token.startswith(prefix):
        return None
    rest = token[len(prefix) :]
    payload, sep, given_sig = rest.partition(".")
    if not sep or not payload or not given_sig:
        return None
    expected_sig = _b64u_encode(
        hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(given_sig, expected_sig):
        return None
    raw = _b64u_decode(payload)
    if raw is None:
        return None
    try:
        claims = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    exp = claims.get("exp")
    if not isinstance(exp, int | float) or time.time() > float(exp):
        return None
    return claims


def verify_oauth_access_token(
    token: str,
    *,
    secret: str | None = None,
    required_scope: str = "blog:admin",
) -> bool:
    """Return True if `token` is a valid, unexpired OAuth access token with required scope."""
    key = (secret if secret is not None else _signing_secret()).strip()
    claims = _verify_signed_token(token, prefix="saudade_oa_", secret=key)
    if claims is None or claims.get("typ") != "access":
        return False
    scope = str(claims.get("scp") or "").strip()
    return scope == required_scope and scope in _SUPPORTED_SCOPES


def _allowed_redirect_hosts() -> set[str]:
    raw = (settings.mcp_oauth_allowed_redirect_hosts or "").strip()
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _is_valid_redirect_uri(uri: str) -> bool:
    cleaned = uri.strip()
    if not cleaned:
        return False
    parts = urlsplit(cleaned)
    if parts.username or parts.password or parts.fragment:
        return False
    host = (parts.hostname or "").lower()
    if not host or host not in _allowed_redirect_hosts():
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and host in {"localhost", "127.0.0.1"}


async def _is_registered_redirect(
    client_id: str,
    redirect_uri: str,
    *,
    allow_rehydrate: bool = False,
) -> bool:
    if not client_id or not _is_valid_redirect_uri(redirect_uri):
        return False
    registered = _REGISTERED_CLIENTS.get(client_id)
    if registered is None:
        registered = await _load_persisted_client(client_id)
    if registered is not None:
        return redirect_uri in registered
    # Self-heal pre-restart DCR clients (e.g. Gemini cached client_id after an upgrade)
    # strictly in memory when client_id matches our DCR format and redirect_uri passes the
    # host allowlist; persistence to PG happens only after owner passkey verification on POST.
    if allow_rehydrate and _DCR_CLIENT_ID_RE.match(client_id):
        if len(_REGISTERED_CLIENTS) >= _MAX_REGISTERED_CLIENTS and not _evict_unverified_client():
            return False
        _REGISTERED_CLIENTS[client_id] = (redirect_uri,)
        logger.info("[mcp.oauth] rehydrated DCR client %s for allowlisted redirect", client_id)
        return True
    return False


def _prune_codes() -> None:
    now = time.monotonic()
    expired = [k for k, v in _PENDING_CODES.items() if v.expires_at <= now]
    for k in expired:
        _PENDING_CODES.pop(k, None)
    while len(_PENDING_CODES) >= _MAX_PENDING_CODES:
        _PENDING_CODES.pop(next(iter(_PENDING_CODES)), None)


def _issue_csrf_token() -> str:
    now = time.monotonic()
    for k in [k for k, exp in _CSRF_TOKENS.items() if exp <= now]:
        _CSRF_TOKENS.pop(k, None)
    while len(_CSRF_TOKENS) >= _MAX_CSRF_TOKENS:
        _CSRF_TOKENS.pop(next(iter(_CSRF_TOKENS)), None)
    token = secrets.token_urlsafe(24)
    _CSRF_TOKENS[token] = now + _CSRF_TTL_S
    return token


def _verify_csrf_and_origin(request: Request, form_csrf: str) -> bool:
    origin_hdr = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin_hdr and origin_hdr != request_origin(request):
        return False
    cookie_csrf = (request.cookies.get(_CSRF_COOKIE_NAME) or "").strip()
    if not form_csrf or not cookie_csrf or not hmac.compare_digest(form_csrf, cookie_csrf):
        return False
    exp = _CSRF_TOKENS.get(form_csrf)
    return exp is not None and exp > time.monotonic()


_MAX_WINDOW_KEYS = 4096
_AUTHORIZE_GET_WINDOW_S = 60.0
_AUTHORIZE_GET_MAX = 30
_AUTHORIZE_GET_ATTEMPTS: dict[str, list[float]] = {}


def _check_window_limit(
    bucket: dict[str, list[float]],
    key: str,
    *,
    window_s: float,
    max_events: int,
) -> bool:
    now = time.monotonic()
    events = [ts for ts in bucket.get(key, []) if now - ts < window_s]
    if events:
        bucket[key] = events
    else:
        bucket.pop(key, None)
    return len(events) < max_events


def _record_window_event(bucket: dict[str, list[float]], key: str, *, window_s: float) -> None:
    now = time.monotonic()
    if key not in bucket and len(bucket) >= _MAX_WINDOW_KEYS:
        stale = [k for k, evs in bucket.items() if not any(now - ts < window_s for ts in evs)]
        for k in stale:
            bucket.pop(k, None)
        while len(bucket) >= _MAX_WINDOW_KEYS:
            bucket.pop(next(iter(bucket)), None)
    events = [ts for ts in bucket.get(key, []) if now - ts < window_s]
    events.append(now)
    bucket[key] = events


def _check_passkey_rate_limit(ip: str) -> bool:
    return _check_window_limit(
        _PASSKEY_FAILURES, ip, window_s=_PASSKEY_WINDOW_S, max_events=_PASSKEY_MAX_FAILURES
    )


def _record_passkey_failure(ip: str) -> None:
    _record_window_event(_PASSKEY_FAILURES, ip, window_s=_PASSKEY_WINDOW_S)


def _evict_unverified_client() -> bool:
    for cid in list(_REGISTERED_CLIENTS):
        if cid not in _AUTHORIZED_CLIENTS:
            _REGISTERED_CLIENTS.pop(cid, None)
            return True
    return False


def _prune_revoked_jtis() -> None:
    now = time.time()
    for k in [k for k, exp in _REVOKED_REFRESH_JTIS.items() if exp <= now]:
        _REVOKED_REFRESH_JTIS.pop(k, None)
    while len(_REVOKED_REFRESH_JTIS) >= _MAX_REVOKED_JTIS:
        _REVOKED_REFRESH_JTIS.pop(next(iter(_REVOKED_REFRESH_JTIS)), None)


async def _claim_refresh_jti(jti: str, exp_epoch: float) -> str:
    """Atomically mark a refresh token JTI as consumed.

    Returns:
      - `"claimed"` when this JTI is fresh and has been recorded as revoked;
      - `"replayed"` when this JTI was already revoked (replay detected);
      - `"unavailable"` when durable PostgreSQL revocation is configured but unreachable
        (fail-closed so a DB outage can never revive rotated refresh tokens).
    """
    global _REVOCATION_OP_COUNT
    pool = _REVOCATION_POOL
    if pool is not None:
        try:
            if not _REVOCATION_TABLE_READY:
                await setup_oauth_revocation_table()
            async with pool.connection() as conn:
                cur = await conn.execute(
                    """
                    INSERT INTO mcp_oauth_revoked_jti (jti, expires_at)
                    VALUES (%s, to_timestamp(%s))
                    ON CONFLICT (jti) DO NOTHING
                    RETURNING jti
                    """,
                    (jti, exp_epoch),
                )
                row = await cur.fetchone()
                _REVOCATION_OP_COUNT += 1
                if _REVOCATION_OP_COUNT % 64 == 0:
                    await conn.execute(
                        "DELETE FROM mcp_oauth_revoked_jti WHERE expires_at <= now()"
                    )
            return "claimed" if row is not None else "replayed"
        except Exception:  # noqa: BLE001
            logger.warning("[mcp.oauth] durable JTI revocation store unavailable", exc_info=True)
            return "unavailable"

    _prune_revoked_jtis()
    if jti in _REVOKED_REFRESH_JTIS:
        return "replayed"
    _REVOKED_REFRESH_JTIS[jti] = exp_epoch
    return "claimed"


def _issue_token_pair(client_id: str, scope: str, secret: str) -> dict[str, Any]:
    now = int(time.time())
    access = _sign_token(
        "saudade_oa_",
        {
            "typ": "access",
            "sub": "blog-admin",
            "cid": client_id,
            "scp": scope,
            "exp": now + _ACCESS_TTL_S,
        },
        secret,
    )
    refresh = _sign_token(
        "saudade_or_",
        {
            "typ": "refresh",
            "sub": "blog-admin",
            "cid": client_id,
            "scp": scope,
            "jti": secrets.token_hex(16),
            "exp": now + _REFRESH_TTL_S,
        },
        secret,
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": _ACCESS_TTL_S,
        "refresh_token": refresh,
        "scope": scope,
    }


_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{1,256}$")


def _verify_pkce(code_verifier: str, expected_challenge: str, method: str) -> bool:
    if not expected_challenge or not code_verifier:
        return False
    if method.upper() != "S256" or not _PKCE_VERIFIER_RE.match(code_verifier):
        return False
    computed = _b64u_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
    return hmac.compare_digest(computed, expected_challenge)


def _render_authorize_html(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    scope: str,
    code_challenge: str,
    code_challenge_method: str,
    csrf_token: str,
    error_message: str = "",
) -> str:
    host = html.escape(urlsplit(redirect_uri).netloc or redirect_uri)
    err_html = (
        f'<p style="color:#dc2626;font-size:14px;margin:0 0 12px">{html.escape(error_message)}</p>'
        if error_message
        else ""
    )
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in (
            ("client_id", client_id),
            ("redirect_uri", redirect_uri),
            ("state", state),
            ("scope", scope),
            ("code_challenge", code_challenge),
            ("code_challenge_method", code_challenge_method),
            ("csrf_token", csrf_token),
        )
    )
    esc_cid = html.escape(client_id[:48])
    esc_scope = html.escape(scope)
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>授权接入 Saudade Blog MCP</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#f8fafc;"
        "color:#0f172a;display:flex;justify-content:center;align-items:center;"
        "min-height:100vh;margin:0;padding:16px}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:16px;padding:28px;"
        "max-width:420px;width:100%;box-shadow:0 8px 30px rgba(15,23,42,.06)}"
        "h1{font-size:20px;margin:0 0 8px}"
        "p{font-size:14px;color:#475569;line-height:1.6}"
        "input[type=password]{width:100%;box-sizing:border-box;padding:10px 12px;"
        "border:1px solid #cbd5e1;border-radius:10px;font-size:14px;margin:8px 0 16px}"
        "button{width:100%;padding:11px;border:0;border-radius:10px;background:#0f172a;"
        "color:#fff;font-size:15px;font-weight:600;cursor:pointer}"
        "code{background:#f1f5f9;padding:2px 6px;border-radius:6px;font-size:12px}"
        "</style></head><body><div class=\"card\">"
        "<h1>授权接入 Saudade 博客管理</h1>"
        f"<p>客户端 <code>{esc_cid}</code> 请求接入博客管理 MCP API，"
        f"授权完成后将跳转回 <code>{host}</code>。</p>"
        f"<p>权限范围：<code>{esc_scope}</code>（纯 API 博客管理，不含代码/Shell 权限）。</p>"
        f'{err_html}<form method="post" action="/mcp/oauth/authorize">{hidden}'
        '<label style="font-size:13px;font-weight:600">'
        "管理员授权口令</label>"
        '<input type="password" name="passkey" required autocomplete="current-password" '
        'placeholder="输入管理员授权口令">'
        '<button type="submit">确认批准接入</button></form></div></body></html>'
    )


def _set_csrf_cookie(response: HTMLResponse, csrf_token: str, request: Request) -> None:
    response.set_cookie(
        key=_CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=_CSRF_TTL_S,
        httponly=True,
        samesite="lax",
        secure=request_origin(request).startswith("https://"),
    )


@mcp_oauth_router.get("/.well-known/oauth-protected-resource")
@mcp_oauth_router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource(request: Request) -> JSONResponse:
    """RFC 9728 Protected Resource Metadata for MCP Streamable HTTP discovery."""
    origin = request_origin(request)
    return JSONResponse(
        content={
            "resource": f"{origin}/mcp",
            "authorization_servers": [origin],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["blog:admin"],
        },
        headers={"Cache-Control": "no-store"},
    )


@mcp_oauth_router.get("/.well-known/oauth-authorization-server")
@mcp_oauth_router.get("/.well-known/oauth-authorization-server/mcp")
async def oauth_authorization_server(request: Request) -> JSONResponse:
    """RFC 8414 Authorization Server Metadata for MCP OAuth 2.1 clients."""
    origin = request_origin(request)
    return JSONResponse(
        content={
            "issuer": origin,
            "authorization_endpoint": f"{origin}/mcp/oauth/authorize",
            "token_endpoint": f"{origin}/mcp/oauth/token",
            "registration_endpoint": f"{origin}/mcp/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": sorted(_SUPPORTED_SCOPES),
        },
        headers={"Cache-Control": "no-store"},
    )


@mcp_oauth_router.post("/mcp/oauth/register")
async def oauth_register(request: Request) -> JSONResponse:
    """RFC 7591 Dynamic Client Registration for MCP OAuth clients."""
    if not _oauth_enabled():
        return JSONResponse(status_code=503, content={"error": "server_error"})
    ip = _client_ip(request)
    if not _check_window_limit(
        _DCR_ATTEMPTS, ip, window_s=_DCR_WINDOW_S, max_events=_DCR_MAX_PER_IP
    ):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    _record_window_event(_DCR_ATTEMPTS, ip, window_s=_DCR_WINDOW_S)
    try:
        body: Any = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "invalid_client_metadata"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "invalid_client_metadata"})

    raw_uris = body.get("redirect_uris")
    if not isinstance(raw_uris, list) or not raw_uris:
        return JSONResponse(status_code=400, content={"error": "invalid_redirect_uri"})
    uris = [str(u).strip() for u in raw_uris if isinstance(u, str) and _is_valid_redirect_uri(u)]
    if len(uris) != len(raw_uris):
        return JSONResponse(status_code=400, content={"error": "invalid_redirect_uri"})

    client_name = str(body.get("client_name") or "mcp-client")[:80]
    auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
    if auth_method != "none":
        return JSONResponse(status_code=400, content={"error": "invalid_client_metadata"})
    client_id = f"mcp_{secrets.token_hex(12)}"
    while len(_REGISTERED_CLIENTS) >= _MAX_REGISTERED_CLIENTS:
        if not _evict_unverified_client():
            return JSONResponse(status_code=429, content={"error": "too_many_clients"})
    _REGISTERED_CLIENTS[client_id] = tuple(uris)
    await _persist_client(client_id, tuple(uris), authorized=False)
    resp: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "client_name": client_name,
        "redirect_uris": uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    return JSONResponse(status_code=201, content=resp, headers={"Cache-Control": "no-store"})


@mcp_oauth_router.get("/mcp/oauth/authorize")
async def oauth_authorize_get(request: Request) -> HTMLResponse:
    """Render owner approval page for OAuth 2.1 authorization_code flow."""
    if not _oauth_enabled():
        return HTMLResponse("Blog MCP OAuth is disabled.", status_code=503)
    ip = _client_ip(request)
    if not _check_window_limit(
        _AUTHORIZE_GET_ATTEMPTS,
        ip,
        window_s=_AUTHORIZE_GET_WINDOW_S,
        max_events=_AUTHORIZE_GET_MAX,
    ):
        return HTMLResponse("请求过于频繁，请稍后再试。", status_code=429)
    _record_window_event(_AUTHORIZE_GET_ATTEMPTS, ip, window_s=_AUTHORIZE_GET_WINDOW_S)
    qp = request.query_params
    response_type = (qp.get("response_type") or "").strip()
    client_id = (qp.get("client_id") or "").strip()
    redirect_uri = (qp.get("redirect_uri") or "").strip()
    state = (qp.get("state") or "").strip()
    scope = (qp.get("scope") or "blog:admin").strip() or "blog:admin"
    code_challenge = (qp.get("code_challenge") or "").strip()
    code_challenge_method = (qp.get("code_challenge_method") or "").strip()

    if (
        response_type != "code"
        or scope not in _SUPPORTED_SCOPES
        or not await _is_registered_redirect(client_id, redirect_uri, allow_rehydrate=True)
        or not code_challenge
        or code_challenge_method.upper() != "S256"
    ):
        logger.warning(
            "[mcp.oauth] authorize GET rejected: response_type=%r scope=%r client_id=%r "
            "redirect_host=%r pkce_method=%r",
            response_type,
            scope,
            client_id[:32],
            urlsplit(redirect_uri).hostname or "",
            code_challenge_method,
        )
        return HTMLResponse("无效的 OAuth 授权参数。", status_code=400)
    csrf_token = _issue_csrf_token()
    page = _render_authorize_html(
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=state,
        scope=scope,
        code_challenge=code_challenge,
        code_challenge_method="S256",
        csrf_token=csrf_token,
    )
    resp = HTMLResponse(
        page,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
        },
    )
    _set_csrf_cookie(resp, csrf_token, request)
    return resp


@mcp_oauth_router.post("/mcp/oauth/authorize", response_model=None)
async def oauth_authorize_post(request: Request) -> HTMLResponse | RedirectResponse:
    """Verify CSRF/Origin, owner passkey, and redirect with a one-time code."""
    passkey_secret = _passkey_secret()
    if not _oauth_enabled():
        return HTMLResponse("Blog MCP OAuth is disabled.", status_code=503)
    raw_body = (await request.body()).decode("utf-8", errors="replace")
    parsed = {k: v[0] for k, v in parse_qs(raw_body, keep_blank_values=True).items() if v}
    client_id = parsed.get("client_id", "").strip()
    redirect_uri = parsed.get("redirect_uri", "").strip()
    state = parsed.get("state", "").strip()
    scope = parsed.get("scope", "blog:admin").strip() or "blog:admin"
    code_challenge = parsed.get("code_challenge", "").strip()
    code_challenge_method = parsed.get("code_challenge_method", "").strip()
    csrf_token = parsed.get("csrf_token", "").strip()
    passkey = parsed.get("passkey", "").strip()

    if not _verify_csrf_and_origin(request, csrf_token):
        return HTMLResponse("无效的授权请求来源或 CSRF 校验失败。", status_code=403)
    if (
        scope not in _SUPPORTED_SCOPES
        or not await _is_registered_redirect(client_id, redirect_uri)
        or not code_challenge
        or code_challenge_method.upper() != "S256"
    ):
        return HTMLResponse("无效的 OAuth 授权参数。", status_code=400)

    ip = _client_ip(request)
    if not _check_passkey_rate_limit(ip):
        return HTMLResponse("尝试次数过多，请稍后再试。", status_code=429)

    if not passkey or not hmac.compare_digest(passkey, passkey_secret):
        _record_passkey_failure(ip)
        next_csrf = _issue_csrf_token()
        _CSRF_TOKENS.pop(csrf_token, None)
        page = _render_authorize_html(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method="S256",
            csrf_token=next_csrf,
            error_message="口令不正确，请核对管理员授权口令后重试。",
        )
        resp = HTMLResponse(page, status_code=401, headers={"Cache-Control": "no-store"})
        _set_csrf_cookie(resp, next_csrf, request)
        return resp

    _CSRF_TOKENS.pop(csrf_token, None)
    _PASSKEY_FAILURES.pop(ip, None)
    _AUTHORIZED_CLIENTS.add(client_id)
    if client_id in _REGISTERED_CLIENTS:
        await _persist_client(client_id, _REGISTERED_CLIENTS[client_id], authorized=True)
    _prune_codes()
    code = secrets.token_urlsafe(32)
    _PENDING_CODES[code] = _AuthCode(
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        code_challenge_method="S256",
        scope=scope,
        expires_at=time.monotonic() + _CODE_TTL_S,
    )
    query: dict[str, str] = {"code": code}
    if state:
        query["state"] = state
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(url=f"{redirect_uri}{sep}{urlencode(query)}", status_code=302)


async def _parse_token_params(request: Request) -> dict[str, str]:
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        try:
            body = await request.json()
        except ValueError:
            return {}
        return {str(k): str(v) for k, v in body.items()} if isinstance(body, dict) else {}
    raw = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}


def _extract_basic_client_id(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if not auth.lower().startswith("basic "):
        return ""
    raw = _b64u_decode(auth[6:].strip())
    if raw is None:
        try:
            raw = base64.b64decode(auth[6:].strip())
        except Exception:  # noqa: BLE001
            return ""
    text = raw.decode("utf-8", errors="replace")
    cid, sep, _ = text.partition(":")
    return cid.strip() if sep else ""


def _handle_code_grant(request: Request, params: dict[str, str], signing: str) -> JSONResponse:
    code = params.get("code", "").strip()
    redirect_uri = params.get("redirect_uri", "").strip()
    code_verifier = params.get("code_verifier", "").strip()
    client_id = params.get("client_id", "").strip() or _extract_basic_client_id(request)
    entry = _PENDING_CODES.pop(code, None)
    if entry is None or entry.expires_at <= time.monotonic():
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    if not redirect_uri or redirect_uri != entry.redirect_uri:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    if not client_id or client_id != entry.client_id:
        return JSONResponse(status_code=400, content={"error": "invalid_client"})
    if not _verify_pkce(code_verifier, entry.code_challenge, entry.code_challenge_method):
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    _AUTHORIZED_CLIENTS.add(entry.client_id)
    return JSONResponse(
        content=_issue_token_pair(entry.client_id, entry.scope, signing),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


async def _handle_refresh_grant(
    request: Request, params: dict[str, str], signing: str
) -> JSONResponse:
    rt = params.get("refresh_token", "").strip()
    claims = _verify_signed_token(rt, prefix="saudade_or_", secret=signing)
    if claims is None or claims.get("typ") != "refresh":
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    jti = str(claims.get("jti") or "").strip()
    if not jti:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    cid = str(claims.get("cid") or "").strip()
    req_cid = params.get("client_id", "").strip() or _extract_basic_client_id(request)
    if req_cid and cid and req_cid != cid:
        return JSONResponse(status_code=400, content={"error": "invalid_client"})
    scope = str(claims.get("scp") or "").strip()
    if scope not in _SUPPORTED_SCOPES:
        return JSONResponse(status_code=400, content={"error": "invalid_scope"})
    exp_epoch = float(claims.get("exp") or (time.time() + _REFRESH_TTL_S))
    status = await _claim_refresh_jti(jti, exp_epoch)
    if status == "unavailable":
        return JSONResponse(status_code=503, content={"error": "server_error"})
    if status != "claimed":
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    return JSONResponse(
        content=_issue_token_pair(cid or "mcp-client", scope, signing),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@mcp_oauth_router.post("/mcp/oauth/token")
async def oauth_token(request: Request) -> JSONResponse:
    """Exchange authorization_code (+PKCE) or refresh_token for HMAC-signed Bearer tokens."""
    signing = _signing_secret()
    if not _oauth_enabled():
        return JSONResponse(status_code=503, content={"error": "server_error"})
    ip = _client_ip(request)
    if not _check_window_limit(
        _TOKEN_FAILURES, ip, window_s=_TOKEN_FAIL_WINDOW_S, max_events=_TOKEN_FAIL_MAX
    ):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    params = await _parse_token_params(request)
    grant_type = params.get("grant_type", "").strip()
    if grant_type == "authorization_code":
        resp = _handle_code_grant(request, params, signing)
    elif grant_type == "refresh_token":
        resp = await _handle_refresh_grant(request, params, signing)
    else:
        resp = JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})
    if resp.status_code >= 400:
        _record_window_event(_TOKEN_FAILURES, ip, window_s=_TOKEN_FAIL_WINDOW_S)
    return resp
