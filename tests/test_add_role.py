"""The Add a role box: dedupe, saving, and the page driven end to end."""

import datetime as dt
from pathlib import Path

import pytest
from test_claude_jobs import env  # noqa: F401 - fixture

import add_role
import claude_jobs as cj
import db
from normalize import canonical_link, parse_job_id

JK = "0123456789abcdef"
READ = {
    "readable": True,
    "title": "Web Developer",
    "company": "Acme Ltd",
    "type": "Permanent",
    "rate": "£40k",
    "location": "Leeds (office only)",
    "posted": "2026-12-22",
    "fit_notes": "Good PHP match.",
    "warnings": ["Driving licence required"],
}


@pytest.mark.parametrize(
    "link, job_id",
    [
        (f"https://uk.indeed.com/viewjob?jk={JK}&from=serp", JK),
        (f"https://uk.indeed.com/jobs?q=web+developer&vjk={JK}", JK),
        ("https://to.indeed.com/aabbccddeeff", None),  # changes on every lookup
        ("https://www.linkedin.com/jobs/view/dev-at-acme-4012345678/?x=1", "4012345678"),
        ("https://www.linkedin.com/jobs/search/?currentJobId=4012345678", "4012345678"),
        ("https://www.reed.co.uk/jobs/dev/57624090", "57624090"),
        (f"https://notindeed.com/viewjob?jk={JK}", None),
        ("http://[broken", None),
    ],
)
def test_job_ids(link, job_id):
    assert parse_job_id(link) == job_id


def test_canonical_link():
    want = f"https://uk.indeed.com/viewjob?jk={JK}"
    assert canonical_link(f" https://uk.indeed.com/jobs?q=dev&vjk={JK} ") == want
    reed = "https://www.reed.co.uk/jobs/dev/57624090"
    assert canonical_link(reed) == reed
    assert canonical_link("") is None


def test_save_and_duplicates(env):  # noqa: F811
    conn = env["conn"]
    search = f"https://uk.indeed.com/jobs?q=dev&vjk={JK}"
    rid = add_role.save(conn, {**READ, "link": search})
    row = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (rid,)).fetchone())
    assert row["source_job_id"] == JK and row["link"].endswith(f"/viewjob?jk={JK}")
    assert row["status"] == "Found" and row["date_found"] == dt.date.today().isoformat()

    def found(*args):
        same, similar = add_role.find_duplicates(conn, *args)
        return [r["id"] for r in same], [r["id"] for r in similar]

    assert found(None, None, f"https://uk.indeed.com/viewjob?jk={JK}") == ([rid], [])
    assert found(" web  developer", "ACME LTD", None) == ([rid], [])
    assert found("Web Developer", "Some Recruiter", None) == ([], [rid])
    assert found(None, None, None) == ([], [])
    with pytest.raises(ValueError):
        add_role.save(conn, {"title": " "})
    with pytest.raises(ValueError):
        add_role.save(conn, {"title": "Dev", "link": "javascript:alert(1)"})


def test_example_profile_is_not_the_candidate(env):  # noqa: F811
    (env["tmp"] / "profile.json").write_text('{"name": "Your Name"}')
    assert cj.load_candidate() == (None, "")


@pytest.fixture
def page(env, monkeypatch):  # noqa: F811
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    st.cache_data.clear()
    monkeypatch.setattr(cj, "server_profiles", lambda: ["advert_extract"])
    real = db.connect
    path = env["tmp"] / "t.db"
    monkeypatch.setattr(db, "connect", lambda p=path: real(p))
    monkeypatch.setattr(db, "init_db", lambda p=path: None)
    app = Path(add_role.__file__).with_name("app.py")
    return AppTest.from_file(str(app), default_timeout=60)


def _button(at, label):
    return next(b for b in at.button if b.label == label)


def test_page_reads_checks_and_saves(env, page):  # noqa: F811
    conn, server = env["conn"], env["server"]
    db.insert_job(conn, {"title": "Seed", "date_found": "2026-01-01", "status": "Found"})
    conn.commit()
    at = page.run()
    assert not at.exception
    at.text_area(key="add_ask_text").set_value("Web developer wanted. " * 5)
    _button(at, "🤖 Read it with Claude").click().run()
    assert not at.exception
    assert server.posts[0]["profile"] == "advert_extract"
    server.finish("job_1", READ)
    cj.sync(conn)
    at.run()
    assert not at.exception
    assert any("Driving licence" in w.value for w in at.warning)
    assert next(t for t in at.text_input if t.label == "Title").value == "Web Developer"
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1  # nothing saved yet
    _button(at, "💾 Save role").click().run()
    assert not at.exception
    assert any("Added **Web Developer**" in s.value for s in at.success)
    advert = conn.execute("SELECT advert_text FROM jobs WHERE id = 2").fetchone()[0]
    assert advert.startswith("Web developer wanted.")
    assert conn.execute("SELECT company FROM jobs WHERE id = 2").fetchone()[0] == "Acme Ltd"
    assert add_role.pending(conn) is None

    # The same role by hand is stopped until the box is ticked.
    def fill():
        next(t for t in at.text_input if t.label == "Title").set_value("Web Developer")
        next(t for t in at.text_input if t.label == "Company / recruiter").set_value("Acme Ltd")

    fill()
    _button(at, "💾 Save role").click().run()
    assert any("Already in the tracker" in w.value for w in at.warning)
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
    next(c for c in at.checkbox if c.label.startswith("Save even")).check()
    _button(at, "💾 Save role").click().run()
    assert not at.exception
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 3


def test_page_unreadable_advert_can_be_retried(env, page):  # noqa: F811
    conn, server = env["conn"], env["server"]
    at = page.run()
    at.text_input(key="add_ask_link").set_value("https://uk.indeed.com/viewjob?jk=" + JK)
    _button(at, "🤖 Read it with Claude").click().run()
    server.finish("job_1", {**dict.fromkeys(READ, ""), "readable": False, "warnings": ["Blocked"]})
    cj.sync(conn)
    at.run()
    assert not at.exception
    assert any("couldn't read" in e.value for e in at.error)
    _button(at, "Try again").click().run()
    assert not at.exception and add_role.pending(conn) is None
    assert _button(at, "🤖 Read it with Claude")


def test_page_without_the_server_profile_offers_the_manual_form(env, page, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cj, "server_profiles", lambda: [])
    at = page.run()
    assert not at.exception
    assert _button(at, "💾 Save role")
    assert not [b for b in at.button if b.label == "🤖 Read it with Claude"]


def test_grid_save_keeps_an_id_the_link_does_not_show(env, page):  # noqa: F811
    import pandas as pd

    conn = env["conn"]
    page.run()
    import app

    rid = db.insert_job(
        conn,
        {
            "title": "Dev",
            "link": "https://to.indeed.com/abc",
            "status": "Found",
            "source_job_id": JK,
        },
    )
    conn.commit()
    row = {f: None for f in db.FIELDS} | {
        "id": rid,
        "title": "Dev",
        "link": "https://to.indeed.com/abc",
        "status": "Applied",
    }
    assert app.persist_changes(pd.DataFrame([row]), {rid})["updated"] == 1
    got = conn.execute("SELECT status, source_job_id FROM jobs").fetchone()
    assert tuple(got) == ("Applied", JK)
