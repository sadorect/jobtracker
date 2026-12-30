"""Delete roles, generated files and Claude results (ADR-016).

Everything here is permanent, so the UI asks first. A file still attached to a
role is never removed as a side effect of deleting something else.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import claude_jobs as cj
import config
import db

_SUFFIXES = (".docx", ".pdf")
_SAVED = "saved "  # how claude_jobs records the file a result was filed as


def _folders() -> list[tuple[str, Path]]:
    out, seen = [], set()
    for kind, folder in (
        ("CV", config.CV_DIR),
        ("Cover letter", config.COVER_LETTER_DIR),
        ("CV", config.RESUME_DIR),
    ):
        path = Path(folder).resolve() if folder else None
        if path and path not in seen and path.is_dir():
            seen.add(path)
            out.append((kind, path))
    return out


def _users(conn: sqlite3.Connection, name: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, title, company FROM jobs WHERE cv_version = ? OR cover_letter = ? ORDER BY id",
        (name, name),
    )
    return [dict(r) for r in rows]


def list_files(conn: sqlite3.Connection) -> list[dict]:
    """CVs and letters on disk, newest first. ``superseded``: Claude made it and no
    role uses it any more, usually because a newer version replaced it."""
    made = {
        r[0].removeprefix(_SAVED)
        for r in conn.execute(
            "SELECT applied_note FROM ai_jobs WHERE applied_note LIKE 'saved %' "
            "AND profile IN ('cv_tailor', 'cover_letter')"
        )
    }
    out = []
    for kind, folder in _folders():
        for path in folder.iterdir():
            if path.suffix.lower() not in _SUFFIXES or not path.is_file():
                continue
            used = _users(conn, path.name)
            out.append(
                {
                    "path": path,
                    "name": path.name,
                    "kind": kind,
                    "used_by": used,
                    "superseded": not used and path.name in made,
                    "modified": dt.datetime.fromtimestamp(path.stat().st_mtime),
                }
            )
    return sorted(out, key=lambda f: f["modified"], reverse=True)


def delete_files(conn: sqlite3.Connection, paths: list[Path]) -> int:
    """Delete files that ``list_files`` offers, and clear them from any role using them."""
    known = {f["path"]: f for f in list_files(conn)}
    count = 0
    for path in paths:
        if path not in known:
            continue
        path.unlink(missing_ok=True)
        count += 1
        for column in ("cv_version", "cover_letter"):
            conn.execute(
                f"UPDATE jobs SET {column} = NULL, updated_at = datetime('now') WHERE {column} = ?",
                (path.name,),
            )
    conn.commit()
    return count


def _drop_unused(conn: sqlite3.Connection, names: set[str]) -> int:
    return delete_files(
        conn, [f["path"] for f in list_files(conn) if f["name"] in names and not f["used_by"]]
    )


def delete_result(conn: sqlite3.Connection, ai_id: int) -> str:
    """Delete one finished result, with its file unless a role or another result has it."""
    item = cj.get(conn, ai_id)
    if item is None:
        return "Already deleted."
    if item["status"] in cj.ACTIVE:
        raise ValueError("It is still running.")
    note = item["applied_note"] or ""
    name = note.removeprefix(_SAVED) if note.startswith(_SAVED) else ""
    shared = conn.execute(
        "SELECT 1 FROM ai_jobs WHERE applied_note = ? AND id != ?", (note, ai_id)
    ).fetchone()
    removed = 0
    if name and not shared and item["profile"] in ("cv_tailor", "cover_letter"):
        removed = _drop_unused(conn, {name})
    conn.execute("DELETE FROM prep_drafts WHERE ai_job_id = ?", (ai_id,))
    conn.execute("DELETE FROM ai_jobs WHERE id = ?", (ai_id,))
    conn.commit()
    return f"Deleted the result and {name}." if removed else "Deleted the result."


def delete_role(conn: sqlite3.Connection, role_id: int, with_files: bool = True) -> int:
    """Delete a role, its interview prep and its Claude results. Returns files removed."""
    row = conn.execute(
        "SELECT cv_version, cover_letter FROM jobs WHERE id = ?", (role_id,)
    ).fetchone()
    if row is None:
        return 0
    if conn.execute(
        "SELECT 1 FROM ai_jobs WHERE role_id = ? AND status IN ('queued', 'running')", (role_id,)
    ).fetchone():
        raise ValueError("Claude is still working on this role. Try again when it has finished.")
    names = {n for n in row if n} | {
        r[0].removeprefix(_SAVED)
        for r in conn.execute(
            "SELECT applied_note FROM ai_jobs WHERE role_id = ? AND applied_note LIKE 'saved %'",
            (role_id,),
        )
    }
    conn.execute(
        "DELETE FROM prep_drafts WHERE ai_job_id IN (SELECT id FROM ai_jobs WHERE role_id = ?)",
        (role_id,),
    )
    conn.execute("DELETE FROM ai_jobs WHERE role_id = ?", (role_id,))
    db.delete_job(conn, role_id)
    conn.commit()
    return _drop_unused(conn, names) if with_files else 0
