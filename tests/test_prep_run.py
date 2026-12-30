"""One-click interview prep: questions arrive, get answers, and your text is safe."""

import json
from pathlib import Path

import pytest
from test_add_role import _button
from test_claude_jobs import PROFILE, env  # noqa: F401 - fixture
from test_prep import AI_RESULT

import claude_jobs as cj
import db
import prep
import prep_run

ANSWER = {"answer": "I would check the logs first.", "fill_ins": [], "stories_used": []}


@pytest.fixture
def role(env):  # noqa: F811
    (env["tmp"] / "profile.json").write_text(json.dumps(PROFILE))
    rid = db.insert_job(
        env["conn"],
        {"title": "CloudOps", "company": "Acme", "status": "Found", "advert_text": "K8s " * 20},
    )
    env["conn"].commit()
    return rid


def test_remembered_advert_reaches_the_server(env, role):  # noqa: F811
    conn = env["conn"]
    prep.add_question(conn, role, "Why us?")
    prep_run.request_prep(conn, role, "video", ["CTO"])
    sent = env["server"].posts[0]["input"]
    assert sent["role"]["description"].startswith("K8s")
    assert "scenario" in sent["notes"] and "Why us?" in sent["notes"]
    assert cj.role_input({"title": "x", "advert_text": "old"}, "new")["description"] == "new"


def test_questions_then_answers(env, role):  # noqa: F811
    conn, server = env["conn"], env["server"]
    mine = prep.add_question(conn, role, "My own question")
    prep_run.request_prep(conn, role)
    server.finish("job_1", AI_RESULT)
    cj.sync(conn)
    prep_run.settle(conn, role)
    prep_run.settle(conn, role)  # a second tab does nothing more
    assert [p["profile"] for p in server.posts] == ["interview_prep"] + ["answer_draft"] * 2
    assert "I would" in server.posts[1]["input"]["notes"]
    assert prep_run.active(conn, role) == {"answer_draft": 2}
    assert [q["id"] for q in prep_run.unanswered(conn, role)] == [mine]

    first, second = [q["id"] for q in prep.list_questions(conn, role) if q["source"] == "ai"]
    prep.update_question(conn, second, my_answer="Mine, typed meanwhile.")
    conn.commit()
    server.finish("job_2", ANSWER)
    server.finish("job_3", ANSWER)
    cj.sync(conn)
    prep_run.settle(conn, role)
    got = {q["id"]: q for q in prep.list_questions(conn, role)}
    assert got[first]["my_answer"] == ANSWER["answer"] and got[first]["status"] == "Drafted"
    assert got[second]["my_answer"] == "Mine, typed meanwhile."
    waiting = [d for d in prep.list_answer_drafts(conn, role) if not d["applied_at"]]
    assert [d["question_id"] for d in waiting] == [second]


def test_failed_answer_can_be_asked_for_again(env, role):  # noqa: F811
    conn, server = env["conn"], env["server"]
    qid = prep.add_question(conn, role, "Why us?")
    prep_run.draft_answers(conn, role, [qid])
    assert prep_run.unanswered(conn, role) == []
    server.finish("job_1", None, status="failed", error="timed out")
    cj.sync(conn)
    prep_run.settle(conn, role)
    assert [q["id"] for q in prep_run.unanswered(conn, role)] == [qid]


def test_no_cv_says_so(env):  # noqa: F811
    rid = db.insert_job(env["conn"], {"title": "Dev", "status": "Found"})
    with pytest.raises(ValueError, match="Upload your CV"):
        prep_run.request_prep(env["conn"], rid)


@pytest.fixture
def pages(env, role, monkeypatch):  # noqa: F811
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    st.cache_data.clear()
    monkeypatch.setattr(cj, "server_profiles", lambda: ["advert_extract", "answer_draft"])
    real, path = db.connect, env["tmp"] / "t.db"
    monkeypatch.setattr(db, "connect", lambda p=path: real(p))
    monkeypatch.setattr(db, "init_db", lambda p=path: None)
    root = Path(prep_run.__file__).parent
    return lambda name: AppTest.from_file(str(root / name), default_timeout=60)


def test_prep_page(env, role, pages):  # noqa: F811
    conn, server = env["conn"], env["server"]
    at = pages("pages/Interview_Prep.py").run()
    assert not at.exception
    _button(at, "🎤 Prepare me for this interview").click().run()
    assert not at.exception and any("likely to ask" in i.value for i in at.info)
    server.finish("job_1", AI_RESULT)
    at.run()
    assert not at.exception and any("2 to go" in i.value for i in at.info)
    server.finish("job_2", ANSWER)
    server.finish("job_3", {**ANSWER, "answer": "I cut it by [FILL IN: how much]."})
    at.run()
    assert not at.exception
    answers = [t.value for t in at.text_area if t.label.startswith("Answer")]
    assert answers == [ANSWER["answer"], "I cut it by [FILL IN: how much]."]
    assert any("FILL IN" in w.value for w in at.warning)
    assert not any("Prepare me" in b.label for b in at.button)

    own = next(t for t in at.text_input if t.label == "Ask or add your own question")
    own.set_value("What should I expect?")
    _button(at, "✍️ Add and have Claude answer it").click().run()
    assert not at.exception
    assert server.posts[-1]["input"]["question"] == "What should I expect?"
    assert conn.execute("SELECT COUNT(*) FROM prep_questions").fetchone()[0] == 3


def test_tailor_cv_right_after_adding(env, role, pages):  # noqa: F811
    from test_claude_jobs import TAILORED

    conn, server = env["conn"], env["server"]
    at = pages("app.py").run()
    next(t for t in at.text_input if t.label == "Title").set_value("PHP Dev")
    next(t for t in at.text_area if t.label == "Advert text (optional)").set_value("Laravel job")
    _button(at, "💾 Save role").click().run()
    assert not at.exception
    _button(at, "📄 Tailor CV for this role").click().run()
    assert not at.exception
    assert server.posts[-1]["input"]["role"]["description"] == "Laravel job"
    server.finish("job_1", TAILORED)
    cj.sync(conn)
    at.run()
    assert not at.exception and any("CV is ready" in c.value for c in at.caption)
    _button(at, "Done").click().run()
    assert not any("Tailor CV for this" in b.label for b in at.button)


def test_same_title_at_two_companies_gets_two_cvs(tmp_path):
    from test_claude_jobs import TAILORED

    import cv_builder

    paths = {
        cv_builder.generate_tailored_cv(
            {"title": "PHP Dev", "company": c}, TAILORED, PROFILE, tmp_path
        ).name
        for c in ("Acme / UK", "Beta", None)
    }
    assert paths == {
        "Ada Example - PHP Dev - Acme  UK.docx",
        "Ada Example - PHP Dev - Beta.docx",
        "Ada Example - PHP Dev.docx",
    }


def test_template_letter_only_without_claude(env, role, pages, monkeypatch):  # noqa: F811
    template = "✍️ Generate cover letter"
    at = pages("app.py").run()
    assert not at.exception and template not in [b.label for b in at.button]
    monkeypatch.setattr(cj, "enabled", lambda: False)
    at = pages("app.py").run()
    assert not at.exception and template in [b.label for b in at.button]


def test_nothing_internal_reaches_the_employer(tmp_path):
    from docx import Document
    from test_claude_jobs import TAILORED

    import cover_letter
    import cv_builder

    job = {"title": "Dev", "company": "Acme", "fit_notes": "Gaps: no Kubernetes"}
    letter = {"paragraphs": ["Hello."]}
    made = [
        cv_builder.generate_tailored_cv(job, TAILORED, PROFILE, tmp_path),
        cover_letter.write_ai_cover_letter(job, letter, tmp_path, "Ada Example"),
        cover_letter.generate_cover_letter(job, tmp_path),
    ]
    assert len(set(made)) == 3
    for path in made:
        doc = Document(path)
        props = doc.core_properties
        seen = [path.name, props.author, props.comments, props.title, props.last_modified_by]
        seen += [p.text for p in doc.paragraphs]
        for word in ("claude", "python-docx", "kubernetes"):
            assert word not in " ".join(seen).lower(), path.name
    assert Document(made[0]).core_properties.author == "Ada Example"
