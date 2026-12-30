"""OAuth for the MCP server (ADR-017): who may connect, and what they were given.

Claude registers itself and asks to connect; the owner approves it on /connections,
which the reverse proxy keeps behind the tracker's own password. The proxy proves that
by adding a secret header, so this process never trusts a request that skipped it.

Only hashes of tokens are stored, in their own database.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

SCOPE = "tracker"
OWNER_HEADER = "x-tracker-owner"

_MINUTE, _DAY = 60, 86_400
REQUEST_TTL = 10 * _MINUTE
CODE_TTL = 5 * _MINUTE
ACCESS_TTL = 8 * 3600
REFRESH_TTL = 90 * _DAY
# A refreshed connection may retry with the token it just used (lost reply, two tabs).
REFRESH_GRACE = 2 * _MINUTE
MAX_CLIENTS = 100

_CALLBACK_PATH = "/api/mcp/auth_callback"
_CALLBACK_HOSTS = ("claude.ai", "claude.com")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL,
    csrf TEXT NOT NULL, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS codes (
    hash TEXT PRIMARY KEY, data TEXT NOT NULL, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
    id TEXT PRIMARY KEY, client_id TEXT NOT NULL, client_name TEXT NOT NULL,
    created_at INTEGER NOT NULL, last_used INTEGER
);
CREATE TABLE IF NOT EXISTS tokens (
    hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL,
    grant_id TEXT NOT NULL REFERENCES grants(id) ON DELETE CASCADE, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, client_name TEXT, tool TEXT NOT NULL
);
"""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> int:
    return int(time.time())


def allowed_redirect(uri: str) -> bool:
    """Claude's own callback, or a program on the user's own computer (Claude Code)."""
    try:
        parts = urlsplit(uri)
        if parts.username or parts.password or parts.fragment:
            return False
        if parts.scheme == "https":
            return (
                parts.hostname in _CALLBACK_HOSTS
                and parts.port in (None, 443)
                and parts.path == _CALLBACK_PATH
            )
        return parts.scheme == "http" and parts.hostname in _LOOPBACK
    except ValueError:
        return False


class TrackerAuth:
    """The SDK's OAuthAuthorizationServerProvider, plus the owner's approval page."""

    def __init__(self, db_path: Path | str, base_url: str, owner_secret: str) -> None:
        if len(owner_secret) < 32:
            raise ValueError("The owner secret must be at least 32 characters.")
        self.path = str(db_path)
        self.base_url = base_url.rstrip("/")
        self.resource = f"{self.base_url}/mcp"
        self._owner_secret = owner_secret
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
        Path(self.path).chmod(0o600)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # --- clients ------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._db() as conn:
            row = conn.execute("SELECT info FROM clients WHERE id = ?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or not all(allowed_redirect(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "Only Claude can connect here.")
        with self._db() as conn:
            conn.execute(
                "INSERT INTO clients (id, info, created_at) VALUES (?, ?, ?)",
                (client_info.client_id, client_info.model_dump_json(), _now()),
            )
            # Anyone can register, so keep only the newest that were never approved.
            conn.execute(
                "DELETE FROM clients WHERE id NOT IN (SELECT client_id FROM grants) AND id NOT IN "
                "(SELECT id FROM clients ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (MAX_CLIENTS,),
            )

    # --- authorising ----------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource and params.resource.rstrip("/") not in (self.resource, self.base_url):
            raise AuthorizeError("invalid_target", "Unknown resource.")
        if not allowed_redirect(str(params.redirect_uri)):
            raise AuthorizeError("invalid_request", "That redirect address is not allowed.")
        request_id = secrets.token_urlsafe(32)
        with self._db() as conn:
            conn.execute("DELETE FROM requests WHERE expires_at < ?", (_now(),))
            conn.execute(
                "INSERT INTO requests VALUES (?, ?, ?, ?, ?)",
                (
                    request_id,
                    client.client_id,
                    params.model_dump_json(),
                    secrets.token_urlsafe(32),
                    _now() + REQUEST_TTL,
                ),
            )
        return f"{self.base_url}/connections?request={request_id}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT data FROM codes WHERE hash = ? AND expires_at >= ?",
                (_hash(authorization_code), _now()),
            ).fetchone()
        if row is None:
            return None
        code = AuthorizationCode(code=authorization_code, **json.loads(row["data"]))
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._db() as conn:
            used = conn.execute(
                "DELETE FROM codes WHERE hash = ?", (_hash(authorization_code.code),)
            )
            if used.rowcount != 1:
                raise TokenError("invalid_grant", "That code was already used.")
            grant_id = secrets.token_urlsafe(16)
            conn.execute(
                "INSERT INTO grants (id, client_id, client_name, created_at) VALUES (?, ?, ?, ?)",
                (grant_id, client.client_id, client.client_name or "Unnamed", _now()),
            )
            return self._issue(conn, client.client_id, grant_id)

    def _issue(self, conn: sqlite3.Connection, client_id: str, grant_id: str) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        conn.execute("DELETE FROM tokens WHERE expires_at < ?", (_now(),))
        conn.executemany(
            "INSERT INTO tokens VALUES (?, ?, ?, ?, ?)",
            [
                (_hash(access), "access", client_id, grant_id, _now() + ACCESS_TTL),
                (_hash(refresh), "refresh", client_id, grant_id, _now() + REFRESH_TTL),
            ],
        )
        return OAuthToken(
            access_token=access, refresh_token=refresh, expires_in=ACCESS_TTL, scope=SCOPE
        )

    def _token(self, token: str, kind: str) -> sqlite3.Row | None:
        with self._db() as conn:
            return conn.execute(
                "SELECT * FROM tokens WHERE hash = ? AND kind = ? AND expires_at >= ?",
                (_hash(token), kind, _now()),
            ).fetchone()

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self._token(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            expires_at=row["expires_at"],
            resource=self.resource,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._db() as conn:
            row = conn.execute(
                "SELECT grant_id FROM tokens WHERE hash = ? AND kind = 'refresh'",
                (_hash(refresh_token.token),),
            ).fetchone()
            if row is None:
                raise TokenError("invalid_grant", "That connection was removed.")
            conn.execute(
                "UPDATE tokens SET expires_at = MIN(expires_at, ?) WHERE hash = ?",
                (_now() + REFRESH_GRACE, _hash(refresh_token.token)),
            )
            return self._issue(conn, client.client_id, row["grant_id"])

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self._token(token, "access")
        if row is None:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=[SCOPE],
            expires_at=row["expires_at"],
            resource=self.resource,
            subject="owner",
            claims={"grant": row["grant_id"]},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._db() as conn:
            conn.execute(
                "DELETE FROM grants WHERE id = (SELECT grant_id FROM tokens WHERE hash = ?)",
                (_hash(token.token),),
            )

    # --- record of use ----------------------------------------------------------

    def record_call(self, token: AccessToken | None, tool: str) -> None:
        grant = (token.claims or {}).get("grant") if token else None
        with self._db() as conn:
            row = conn.execute("SELECT client_name FROM grants WHERE id = ?", (grant,)).fetchone()
            conn.execute("UPDATE grants SET last_used = ? WHERE id = ?", (_now(), grant))
            conn.execute(
                "INSERT INTO calls (at, client_name, tool) VALUES (?, ?, ?)",
                (_now(), row["client_name"] if row else None, tool),
            )
            conn.execute("DELETE FROM calls WHERE at < ?", (_now() - 90 * _DAY,))

    # --- the owner's page ---------------------------------------------------------

    def _is_owner(self, request: Request) -> bool:
        sent = request.headers.get(OWNER_HEADER, "")
        return hmac.compare_digest(sent.encode(), self._owner_secret.encode())

    async def connections(self, request: Request) -> Response:
        """GET: approve a waiting request, or list connections. POST: act on one."""
        if not self._is_owner(request):
            return HTMLResponse("Not found", 404)
        if request.method == "GET":
            return self._page(request.query_params.get("request"))
        # The browser sends the tracker password by itself, so a form on another site
        # could post here. It can't fake this header or read the one-time value below.
        if request.headers.get("origin") != self.base_url:
            return HTMLResponse("Refused", 403)
        form = await request.form()
        action = str(form.get("action", ""))
        if action == "disconnect":
            with self._db() as conn:
                conn.execute("DELETE FROM grants WHERE id = ?", (str(form.get("grant", "")),))
            return RedirectResponse("/connections", 303)
        return self._decide(str(form.get("request", "")), str(form.get("csrf", "")), action)

    def _decide(self, request_id: str, csrf: str, action: str) -> Response:
        if action not in ("approve", "deny"):
            return HTMLResponse("Refused", 400)
        with self._db() as conn:
            row = conn.execute(
                "DELETE FROM requests WHERE id = ? AND csrf = ? AND expires_at >= ? RETURNING *",
                (request_id, csrf, _now()),
            ).fetchone()
            if row is None:
                return self._message("This request has expired", "Start again from Claude.", 400)
            params = AuthorizationParams.model_validate_json(row["params"])
            if action == "deny":
                reply = {"error": "access_denied"}
            else:
                code = secrets.token_urlsafe(32)
                data = {
                    "scopes": params.scopes or [SCOPE],
                    "expires_at": _now() + CODE_TTL,
                    "client_id": row["client_id"],
                    "code_challenge": params.code_challenge,
                    "redirect_uri": str(params.redirect_uri),
                    "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                    "resource": params.resource,
                    "subject": "owner",
                }
                conn.execute("DELETE FROM codes WHERE expires_at < ?", (_now(),))
                conn.execute(
                    "INSERT INTO codes VALUES (?, ?, ?)",
                    (_hash(code), json.dumps(data), _now() + CODE_TTL),
                )
                reply = {"code": code}
        target = construct_redirect_uri(str(params.redirect_uri), **reply, state=params.state)
        return RedirectResponse(target, 303, headers=_HEADERS)

    def _page(self, request_id: str | None) -> Response:
        if not request_id:
            return self._list()
        with self._db() as conn:
            row = conn.execute(
                "SELECT r.*, c.info FROM requests r JOIN clients c ON c.id = r.client_id "
                "WHERE r.id = ? AND r.expires_at >= ?",
                (request_id, _now()),
            ).fetchone()
        if row is None:
            return self._message("This request has expired", "Start again from Claude.", 400)
        name = html.escape(json.loads(row["info"]).get("client_name") or "An unnamed app")
        host = urlsplit(json.loads(row["params"])["redirect_uri"]).hostname or ""
        where = "a program on your own computer" if host in _LOOPBACK else html.escape(host)
        return _html(
            "Connect to your job tracker?",
            f"""<p><strong>{name}</strong> wants to connect. It will be sent back to
            <strong>{where}</strong>.</p>
            <p>It will be able to:</p><ul>
            <li>read your roles, CVs, cover letters, profile and interview prep</li>
            <li>add and update roles, and save CVs, cover letters and interview answers</li>
            <li>ask Claude to write CVs, letters and prep, using your daily allowance</li></ul>
            <p>It can't delete anything or send applications.</p>
            <p>Only approve this if you started it yourself just now.</p>
            <form method="post" action="/connections">
            <input type="hidden" name="request" value="{html.escape(row["id"])}">
            <input type="hidden" name="csrf" value="{html.escape(row["csrf"])}">
            <button name="action" value="approve" class="main">Approve</button>
            <button name="action" value="deny">Cancel</button></form>""",
        )

    def _list(self) -> Response:
        with self._db() as conn:
            grants = conn.execute("SELECT * FROM grants ORDER BY created_at DESC").fetchall()
            calls = conn.execute("SELECT * FROM calls ORDER BY id DESC LIMIT 25").fetchall()
        when = lambda t: time.strftime("%d %b %Y %H:%M", time.gmtime(t)) if t else "never"  # noqa: E731
        items = "".join(
            f"""<li><strong>{html.escape(g["client_name"])}</strong><br>
            <small>Connected {when(g["created_at"])} · last used {when(g["last_used"])}</small>
            <form method="post" action="/connections">
            <input type="hidden" name="grant" value="{html.escape(g["id"])}">
            <button name="action" value="disconnect">Disconnect</button></form></li>"""
            for g in grants
        )
        recent = "".join(
            f"<li>{when(c['at'])} · {html.escape(c['client_name'] or '?')}: "
            f"{html.escape(c['tool'])}</li>"
            for c in calls
        )
        body = f"<ul class=cards>{items}</ul>" if items else "<p>Nothing is connected.</p>"
        body += f"""<p>To connect Claude, add a custom connector with this address:<br>
            <code>{html.escape(self.resource)}</code></p>"""
        if recent:
            body += f"<h2>Recent activity (UTC)</h2><ul>{recent}</ul>"
        return _html("Connected apps", body + '<p><a href="/">Back to the tracker</a></p>')

    def _message(self, title: str, text: str, status: int) -> Response:
        return _html(title, f"<p>{html.escape(text)}</p>", status)


# "no-referrer" would make browsers send "Origin: null" and fail the check above.
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin"}


def _html(title: str, body: str, status: int = 200) -> HTMLResponse:
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 34rem; margin: 8vh auto; padding: 0 1rem }}
h1 {{ font-size: 1.5rem }} h2 {{ font-size: 1.1rem }}
.cards {{ list-style: none; padding: 0 }} .cards li {{ border: 1px solid #8886; border-radius: 8px;
padding: .8rem 1rem; margin-bottom: .6rem }}
button {{ font: inherit; padding: .5rem 1.1rem; border-radius: 6px; border: 1px solid #8888;
background: none; color: inherit; cursor: pointer; margin: .5rem .4rem 0 0 }}
.main {{ background: #b3262e; border-color: #b3262e; color: #fff }}
code {{ overflow-wrap: anywhere }}
</style></head><body><h1>{title}</h1>{body}</body></html>"""
    return HTMLResponse(
        page,
        status,
        headers={
            **_HEADERS,
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'",
        },
    )
