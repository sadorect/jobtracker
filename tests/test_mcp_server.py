"""The MCP server: sign-in can't be bypassed, and the tools do what they say."""

import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient  # noqa: E402
from test_claude_jobs import env  # noqa: E402, F401 - fixture
from test_prep_run import role  # noqa: E402, F401 - fixture

import cv_preview  # noqa: E402
import db  # noqa: E402
import mcp_auth  # noqa: E402
import mcp_server  # noqa: E402
import prep  # noqa: E402

URL = "https://tracker.example"
SECRET = "s" * 40
OWNER = {"x-tracker-owner": SECRET}
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 60
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


@pytest.fixture
def web(env, role, monkeypatch):  # noqa: F811
    real, path = db.connect, env["tmp"] / "t.db"
    monkeypatch.setattr(db, "connect", lambda p=path: real(p))
    monkeypatch.setattr(cv_preview, "SEARCH_DIRS", (env["tmp"] / "cvs",))
    auth = mcp_auth.TrackerAuth(env["tmp"] / "auth.db", URL, SECRET)
    with TestClient(mcp_server.http_app(auth), base_url=URL, follow_redirects=False) as client:
        client.auth_store = auth
        yield client


def _register(web, uri=CALLBACK):
    return web.post(
        "/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [uri],
            "token_endpoint_auth_method": "none",
        },
    )


def _ask(web, client_id, **extra):
    return web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "xyz",
            "resource": f"{URL}/mcp",
            **extra,
        },
    )


def _form(web, client_id):
    page = web.get(_ask(web, client_id).headers["location"], headers=OWNER)
    assert page.status_code == 200 and "Claude" in page.text
    return dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]+)"', page.text))


def _decide(web, form, action="approve", **headers):
    return web.post(
        "/connections",
        data={**form, "action": action},
        headers={**OWNER, "origin": URL, **headers},
    )


def _token(web, client_id, **data):
    return web.post("/token", data={"client_id": client_id, **data})


def _connect(web):
    client_id = _register(web).json()["client_id"]
    back = urlsplit(_decide(web, _form(web, client_id)).headers["location"])
    query = parse_qs(back.query)
    assert back.hostname == "claude.ai" and query["state"] == ["xyz"]
    grant = {
        "grant_type": "authorization_code",
        "code": query["code"][0],
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
    }
    reply = _token(web, client_id, **grant)
    assert reply.status_code == 200, reply.text
    return client_id, reply.json(), grant


def _rpc(web, token, method, params=None):
    return web.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={
            "authorization": f"Bearer {token}",
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": "2025-06-18",
        },
    )


def _call(web, token, tool, **arguments):
    reply = _rpc(web, token, "tools/call", {"name": tool, "arguments": arguments})
    assert reply.status_code == 200, reply.text
    result = reply.json()["result"]
    if result.get("isError"):
        return result["content"][0]["text"]
    return result["structuredContent"]


# --- sign-in -------------------------------------------------------------------


def test_nothing_without_a_token(web):
    for token in ("", "nope"):
        reply = _rpc(web, token, "tools/list")
        assert reply.status_code == 401
        assert "resource_metadata" in reply.headers["www-authenticate"]
    meta = web.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == f"{URL}/mcp"
    assert web.get("/.well-known/oauth-authorization-server").json()["issuer"] == URL


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/api/mcp/auth_callback",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://claude.ai/somewhere/else",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "https://user@claude.ai/api/mcp/auth_callback",
        "http://claude.ai/api/mcp/auth_callback",
        "http://localhost.evil.example/callback",
        "http://localhost@evil.example/callback",
        "javascript:alert(1)",
    ],
)
def test_only_claude_can_register(web, uri):
    assert _register(web, uri).status_code == 400


def test_claude_code_on_your_own_computer_can_register(web):
    assert _register(web, "http://localhost:51234/callback").status_code == 201


def test_approval_page_needs_the_owner(web):
    where = _ask(web, _register(web).json()["client_id"]).headers["location"]
    assert where.startswith(f"{URL}/connections?request=")
    assert web.get(where).status_code == 404
    assert web.get(where, headers={"x-tracker-owner": "wrong"}).status_code == 404
    page = web.get(where, headers=OWNER)
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_forged_approvals_are_refused(web):
    form = _form(web, _register(web).json()["client_id"])
    assert _decide(web, form, origin="https://evil.example").status_code == 403
    assert _decide(web, form, origin="null").status_code == 403
    assert web.post("/connections", data={**form, "action": "approve"}).status_code == 404
    assert _decide(web, {**form, "csrf": "guess"}).status_code == 400
    assert _decide(web, form).status_code == 303
    assert _decide(web, form).status_code == 400  # one use only


def test_denying_sends_an_error_back(web):
    form = _form(web, _register(web).json()["client_id"])
    assert "error=access_denied" in _decide(web, form, "deny").headers["location"]


def test_other_resources_are_refused(web):
    reply = _ask(web, _register(web).json()["client_id"], resource="https://other.example/mcp")
    assert "error=invalid_target" in reply.headers["location"]


def test_a_client_name_cannot_inject_markup(web):
    reply = web.post(
        "/register",
        json={
            "client_name": "<script>x</script>",
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "none",
        },
    )
    page = web.get(_ask(web, reply.json()["client_id"]).headers["location"], headers=OWNER)
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text


def test_codes_work_once_and_need_the_verifier(web):
    client_id = _register(web).json()["client_id"]
    back = parse_qs(urlsplit(_decide(web, _form(web, client_id)).headers["location"]).query)
    grant = {
        "grant_type": "authorization_code",
        "code": back["code"][0],
        "redirect_uri": CALLBACK,
    }
    assert _token(web, client_id, **grant, code_verifier="w" * 60).status_code == 400
    other = _register(web).json()["client_id"]
    assert _token(web, other, **grant, code_verifier=VERIFIER).status_code == 400
    assert _token(web, client_id, **grant, code_verifier=VERIFIER).status_code == 200
    assert _token(web, client_id, **grant, code_verifier=VERIFIER).status_code == 400


def test_refresh_expiry_and_disconnect(web, monkeypatch):
    client_id, tokens, _ = _connect(web)
    old = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
    other = _register(web).json()["client_id"]
    assert _token(web, other, **old).status_code == 400
    fresh = _token(web, client_id, **old).json()
    assert _rpc(web, fresh["access_token"], "tools/list").status_code == 200

    now = mcp_auth._now()
    monkeypatch.setattr(mcp_auth, "_now", lambda: now + mcp_auth.REFRESH_GRACE + 5)
    assert _token(web, client_id, **old).status_code == 400  # replaced a while ago

    grants = web.auth_store._db
    with grants() as conn:
        grant_id = conn.execute("SELECT id FROM grants").fetchone()[0]
        stored = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM tokens")])
    assert tokens["access_token"] not in stored  # hashes only
    assert _decide(web, {"grant": grant_id}, "disconnect").status_code == 303
    assert _rpc(web, fresh["access_token"], "tools/list").status_code == 401
    again = {"grant_type": "refresh_token", "refresh_token": fresh["refresh_token"]}
    assert _token(web, client_id, **again).status_code == 400


def test_access_expires(web, monkeypatch):
    _, tokens, _ = _connect(web)
    now = mcp_auth._now()
    monkeypatch.setattr(mcp_auth, "_now", lambda: now + mcp_auth.ACCESS_TTL + 1)
    assert _rpc(web, tokens["access_token"], "tools/list").status_code == 401


def test_flooding_registrations_keeps_approved_clients(web, monkeypatch):
    monkeypatch.setattr(mcp_auth, "MAX_CLIENTS", 3)
    client_id, tokens, _ = _connect(web)
    for _ in range(6):
        _register(web)
    with web.auth_store._db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 4
    refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
    assert _token(web, client_id, **refresh).status_code == 200


# --- tools ----------------------------------------------------------------------


def test_tools_over_http(web, env, role):  # noqa: F811
    _, tokens, _ = _connect(web)
    token = tokens["access_token"]
    listed = _rpc(web, token, "tools/list").json()["result"]["tools"]
    assert len(listed) == len(mcp_server.TOOLS)
    assert not [t["name"] for t in listed if "delete" in t["name"]]

    assert _call(web, token, "tracker_overview")["by_status"] == {"Found": 1}
    jk = "https://uk.indeed.com/jobs?vjk=0123456789abcdef"
    added = _call(web, token, "add_role", title="PHP Dev", company="Beta", link=jk)["added"]
    assert added["status"] == "Found"
    assert "Already in the tracker" in _call(web, token, "add_role", title="x y", link=jk)
    found = _call(web, token, "list_roles", search="beta php")
    assert [r["id"] for r in found["roles"]] == [added["id"]]

    done = _call(
        web, token, "update_role", role_id=added["id"], status="Applied", date_applied="30/12/2026"
    )
    assert done["changed"]["status"] == {"from": "Found", "to": "Applied"}
    assert done["role"]["date_applied"] == "2026-12-30"
    full = _call(web, token, "get_role", role_id=added["id"])
    assert full["link"].endswith("viewjob?jk=0123456789abcdef")
    assert "validation error" in _call(
        web, token, "update_role", role_id=added["id"], status="Hired"
    )
    assert "no role 999" in _call(web, token, "get_role", role_id=999)
    assert "no cv yet" in _call(web, token, "get_document", role_id=role)

    page = web.get("/connections", headers=OWNER).text
    assert "Claude: update_role" in page


def test_interview_tools(web, env, role):  # noqa: F811
    token = _connect(web)[1]["access_token"]
    qid = _call(web, token, "add_interview_question", role_id=role, question="Why this job?")[
        "question_id"
    ]
    gap = "I did [FILL IN: what]."
    refused = _call(web, token, "save_interview_answer", question_id=qid, answer=gap, ready=True)
    assert "FILL IN" in refused
    _call(web, token, "save_interview_answer", question_id=qid, answer="Because.", ready=True)
    assert prep.list_questions(env["conn"], role)[0]["status"] == "Ready"
    _call(web, token, "add_interview_round", role_id=role, scheduled_at="2099-01-05 10:00")
    seen = _call(web, token, "get_interview_prep", role_id=role)
    assert seen["questions"][0]["my_answer"] == "Because." and len(seen["rounds"]) == 1


def test_tasks(web, env, role):  # noqa: F811
    from test_claude_jobs import TAILORED

    token = _connect(web)[1]["access_token"]
    task = _call(web, token, "start_task", role_id=role, task="tailor_cv")
    again = _call(web, token, "start_task", role_id=role, task="tailor_cv")
    assert again == {"task_id": task["task_id"], "status": "already running"}
    assert _call(web, token, "check_task", task_id=task["task_id"])["status"] == "queued"
    env["server"].finish("job_1", TAILORED)
    done = _call(web, token, "check_task", task_id=task["task_id"])
    assert done["status"] == "succeeded" and "saved" in done["applied_note"]
    text = _call(web, token, "get_document", role_id=role)
    assert "Business analyst with claims experience." in text["result"]


def test_saving_documents(web, env, role):  # noqa: F811
    from test_claude_jobs import PROFILE, TAILORED

    (env["tmp"] / "profile.json").write_text(json.dumps(PROFILE))
    token = _connect(web)[1]["access_token"]
    keys = ("headline", "summary", "competencies", "jobs", "achievements")
    cv = {k: TAILORED[k] for k in keys}
    invented = [{**cv["jobs"][0], "company": "Never Worked There"}]
    assert "Never Worked There" in _call(
        web, token, "save_cv", role_id=role, **{**cv, "jobs": invented}
    )
    gap = {**cv, "summary": "I delivered [FILL IN: number] projects."}
    assert "FILL IN" in _call(web, token, "save_cv", role_id=role, **gap)
    assert not list((env["tmp"] / "cvs").glob("*"))

    saved = _call(web, token, "save_cv", role_id=role, **cv)["saved"]
    assert saved.startswith(PROFILE["name"]) and "claude" not in saved.lower()
    assert "claims experience" in _call(web, token, "get_document", role_id=role)["result"]
    again = {**cv, "summary": "A different summary, long enough."}
    assert "already has" in _call(web, token, "save_cv", role_id=role, **again)
    done = _call(web, token, "save_cv", role_id=role, replace_existing=True, **again)
    assert done["replaced"] == saved
    assert "different summary" in _call(web, token, "get_document", role_id=role)["result"]

    letter = _call(web, token, "save_cover_letter", role_id=role, paragraphs=["I can help."])
    path = env["tmp"] / "letters" / letter["saved"]
    text = cv_preview.docx_to_markdown(path)
    assert "I can help." in text and PROFILE["name"] in text
