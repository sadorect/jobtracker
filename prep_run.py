"""Running interview prep end to end (ADR-015).

One click asks the server for likely questions (``interview_prep``); when they
arrive they are added to the role and each gets a written answer (``answer_draft``).
``settle`` moves finished work along and is safe to call from several open tabs.
"""

from __future__ import annotations

import sqlite3

import claude_jobs as cj
import prep

_NOTES_LIMIT = 2000  # the server's limit on the free-text notes

QUESTION_NOTES = (
    "At least half of the likely questions must be scenario questions specific to this role "
    "('X has just happened, what do you do?'), built from the duties, tools and problems in the "
    "advert. Make the rest a mix of technical, competency and motivation questions. For a "
    "scenario, the outline gives the steps a strong candidate would take, in order. Never say "
    "the candidate has done something the profile does not show."
)
ANSWER_NOTES = (
    "If the question is a hypothetical scenario, answer with what I would do: the first action, "
    "what I check, how I decide, who I tell, and how I stop it happening again. Sound method is "
    "welcome even for a tool my profile does not show, but phrase it as 'I would' and never "
    "claim I have done it. Mention a real example only where one fits, and use no [FILL IN] "
    "markers for hypothetical steps. If the question is really me asking for advice (for example "
    "'what should I expect?'), answer me directly as an interview coach instead."
)

_ACTIVE = f"status IN ({','.join(repr(s) for s in cj.ACTIVE)})"


def _candidate() -> dict:
    candidate, _ = cj.load_candidate()
    if candidate is None:
        raise ValueError("Upload your CV on the main page first, so answers are based on you.")
    return candidate


def request_prep(
    conn: sqlite3.Connection, role_id: int, interview_format: str = "", interviewers=()
) -> int:
    """Ask for likely questions. Questions already on the list are not asked for again."""
    role = prep.get_role(conn, role_id)
    if role is None:
        raise ValueError("Unknown role.")
    candidate, _, _ = cj.with_story_bank(conn, _candidate())
    notes = QUESTION_NOTES
    existing = [q["question"] for q in prep.list_questions(conn, role_id)]
    if existing:
        notes += " Do not repeat or reword these: " + " | ".join(existing)
    return cj.submit(
        conn,
        "interview_prep",
        {
            "candidate": candidate,
            "role": cj.role_input(role),
            "interview_format": interview_format.strip()[:300],
            "interviewers": [i[:200] for i in interviewers][:6],
            "notes": notes[:_NOTES_LIMIT],
        },
        role_id,
    )


def unanswered(conn: sqlite3.Connection, role_id: int) -> list[dict]:
    """Questions with no answer and no draft on its way."""
    rows = conn.execute(
        f"""SELECT * FROM prep_questions q WHERE role_id = ? AND TRIM(COALESCE(my_answer, '')) = ''
            AND NOT EXISTS (SELECT 1 FROM prep_drafts d JOIN ai_jobs a ON a.id = d.ai_job_id
                            WHERE d.question_id = q.id AND a.{_ACTIVE})
            ORDER BY id""",
        (role_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def draft_answers(conn: sqlite3.Connection, role_id: int, question_ids: list[int]) -> int:
    """Ask for a written answer to each question. Returns how many were sent."""
    if not question_ids:
        return 0
    candidate, _, _ = cj.with_story_bank(conn, _candidate())
    role = cj.role_input(prep.get_role(conn, role_id) or {})
    for sent, qid in enumerate(question_ids):
        payload = prep.answer_draft_payload(conn, qid, candidate, role)
        payload["notes"] = ANSWER_NOTES
        try:
            ai_id = cj.submit(conn, "answer_draft", payload, role_id)
        except cj.ClaudeWebError as exc:
            raise cj.ClaudeWebError(f"{exc} ({sent} sent before the error)", exc.status) from exc
        prep.record_draft_job(conn, ai_id, qid)
        conn.commit()
    return len(question_ids)


def active(conn: sqlite3.Connection, role_id: int) -> dict[str, int]:
    """How many question / answer jobs are still running for this role."""
    rows = conn.execute(
        f"SELECT profile, COUNT(*) FROM ai_jobs WHERE role_id = ? AND {_ACTIVE} "
        "AND profile IN ('interview_prep', 'answer_draft') GROUP BY profile",
        (role_id,),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def last_failure(conn: sqlite3.Connection, role_id: int) -> str | None:
    """Why the newest request for questions failed, if it did."""
    row = conn.execute(
        "SELECT status, error FROM ai_jobs WHERE role_id = ? AND profile = 'interview_prep' "
        "ORDER BY id DESC LIMIT 1",
        (role_id,),
    ).fetchone()
    return (row["error"] or "no reason given") if row and row["status"] == "failed" else None


def settle(conn: sqlite3.Connection, role_id: int) -> None:
    """File finished questions and answers, then request answers for new questions.

    An answer goes straight in only when the question has none; otherwise it waits
    in the drafts tab, so text you wrote is never touched.
    """
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")  # another tab waits here, then finds nothing to do
    before = {q["id"] for q in prep.list_questions(conn, role_id)}
    for row in conn.execute(
        "SELECT id FROM ai_jobs WHERE role_id = ? AND profile = 'interview_prep' "
        "AND status = 'succeeded' AND applied_at IS NULL ORDER BY id",
        (role_id,),
    ).fetchall():
        try:
            note = f"added {prep.import_ai_prep(conn, row['id'])['questions_added']} question(s)"
        except ValueError as exc:
            note = str(exc)
        conn.execute(
            "UPDATE ai_jobs SET applied_at = datetime('now'), applied_note = ? WHERE id = ?",
            (note, row["id"]),
        )
    for row in conn.execute(
        "SELECT a.id FROM ai_jobs a JOIN prep_drafts d ON d.ai_job_id = a.id "
        "JOIN prep_questions q ON q.id = d.question_id WHERE q.role_id = ? "
        "AND a.status = 'succeeded' AND a.applied_at IS NULL "
        "AND TRIM(COALESCE(q.my_answer, '')) = '' ORDER BY a.id",
        (role_id,),
    ).fetchall():
        try:
            prep.apply_answer_draft(conn, row["id"])
        except ValueError:
            pass  # an empty or second draft: it stays in the drafts tab
    new = [q["id"] for q in prep.list_questions(conn, role_id) if q["id"] not in before]
    conn.commit()
    draft_answers(conn, role_id, new)
