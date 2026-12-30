"""Adding one role safely: duplicate check, clean-up and insert. No Streamlit, so the
Add a role box (ADR-014) and the MCP server (ADR-017) share it."""

from __future__ import annotations

import datetime as dt
import sqlite3

import db
from normalize import canonical_link, clean, norm_date, parse_job_id, tc_key


def find_duplicates(
    conn: sqlite3.Connection, title: str | None, company: str | None, link: str | None
) -> tuple[list[dict], list[dict]]:
    """``(same, similar)`` roles already tracked, archived ones included.

    same: equal job-id, link, or title + company. similar: equal title only, since
    the same job is often listed under both the employer and a recruiter.
    """
    link = canonical_link(link)
    sid, key, name = parse_job_id(link), tc_key(title, company), tc_key(title, None)
    same, similar = [], []
    for row in map(dict, db.fetch_all(conn)):
        row_link = canonical_link(row["link"])
        row_sid = row["source_job_id"] or parse_job_id(row_link)
        if (
            (sid and sid == row_sid)
            or (link and link == row_link)
            or (clean(title) and key == tc_key(row["title"], row["company"]))
        ):
            same.append(row)
        elif clean(title) and name == tc_key(row["title"], None):
            similar.append(row)
    return same, similar


def save(conn: sqlite3.Connection, values: dict) -> int:
    """Insert the checked form as a 'Found' role dated today."""
    data = {f: clean(values.get(f)) for f in (*db.FIELDS, "advert_text")}
    if not data["title"]:
        raise ValueError("Give the role a title.")
    data["link"] = canonical_link(data["link"])
    if data["link"] and not data["link"].startswith(("http://", "https://")):
        raise ValueError("The link should start with http:// or https://.")
    data.update(
        date_found=dt.date.today().isoformat(),
        posted=norm_date(data["posted"]),
        status="Found",
        source_job_id=parse_job_id(data["link"]),
    )
    rid = db.insert_job(conn, data)
    conn.commit()
    return rid
