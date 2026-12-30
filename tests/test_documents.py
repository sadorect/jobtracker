"""Deleting: only what was asked for goes, and files in use are kept."""

import pytest
from test_add_role import _button
from test_claude_jobs import env  # noqa: F401 - fixture
from test_prep_run import pages, role  # noqa: F401 - fixtures

import config
import db
import documents
import prep


@pytest.fixture
def world(env, role, monkeypatch):  # noqa: F811
    """Role with a current CV, the older version it replaced, and a CV made by hand."""
    monkeypatch.setattr(config, "RESUME_DIR", env["tmp"] / "resumes")
    for folder in (config.CV_DIR, config.RESUME_DIR):
        folder.mkdir()
    for path in (
        config.CV_DIR / "old.docx",
        config.CV_DIR / "new.docx",
        config.RESUME_DIR / "mine.docx",
    ):
        path.write_bytes(b"x")
    conn = env["conn"]
    db.update_job(conn, role, {"cv_version": "new.docx"})
    for name in ("old.docx", "new.docx"):
        conn.execute(
            "INSERT INTO ai_jobs (role_id, profile, status, result, applied_at, applied_note) "
            "VALUES (?, 'cv_tailor', 'succeeded', '{}', 'x', ?)",
            (role, f"saved {name}"),
        )
    conn.commit()
    return conn


def _names(conn):
    return {f["name"] for f in documents.list_files(conn)}


def test_only_the_replaced_version_counts_as_old(world):
    assert [f["name"] for f in documents.list_files(world) if f["superseded"]] == ["old.docx"]


def test_delete_result(world):
    assert "old.docx" in documents.delete_result(world, 1)
    assert _names(world) == {"new.docx", "mine.docx"}
    assert documents.delete_result(world, 2) == "Deleted the result."  # its file is in use
    assert "new.docx" in _names(world)
    assert world.execute("SELECT COUNT(*) FROM ai_jobs").fetchone()[0] == 0


def test_delete_files_stays_in_its_folders_and_clears_the_role(world, env, role):  # noqa: F811
    outside = env["tmp"] / "profile.json"
    assert documents.delete_files(world, [outside, config.CV_DIR / ".." / "profile.json"]) == 0
    assert outside.exists()
    new = next(f["path"] for f in documents.list_files(world) if f["name"] == "new.docx")
    assert documents.delete_files(world, [new]) == 1
    assert world.execute("SELECT cv_version FROM jobs").fetchone()[0] is None


def test_delete_role_keeps_a_file_another_role_uses(world, role):  # noqa: F811
    prep.add_question(world, role, "Why?")
    other = db.insert_job(world, {"title": "B", "status": "Found", "cv_version": "new.docx"})
    world.commit()
    documents.delete_role(world, role)
    assert _names(world) == {"new.docx", "mine.docx"}
    assert [r[0] for r in world.execute("SELECT id FROM jobs")] == [other]
    for table in ("prep_questions", "ai_jobs"):
        assert world.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_delete_role_waits_for_running_work(world, role):  # noqa: F811
    world.execute("UPDATE ai_jobs SET status = 'running'")
    with pytest.raises(ValueError):
        documents.delete_role(world, role)


def test_buttons(world, pages, role):  # noqa: F811
    at = pages("app.py").run()
    assert not at.exception
    at.button(key="del_files_yes").click().run()
    assert not at.exception and _names(world) == {"new.docx", "mine.docx"}
    at.button(key="del_result_2").click().run()
    assert not at.exception
    assert [r[0] for r in world.execute("SELECT id FROM ai_jobs")] == [1]
    box = at.selectbox(key="del_role")
    box.set_value(box.options[0]).run()
    at.button(key="del_role_yes").click().run()
    assert not at.exception
    assert world.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert _button(at, "💾 Save role")
