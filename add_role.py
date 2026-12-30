"""The "Add a role" box (ADR-014): paste a link or an advert, check, save.

Claude (the server's ``advert_extract`` profile) fills in the fields when it is
available; the form also works by hand. Nothing is saved until the person clicks
Save, and a role that looks tracked already needs an explicit tick.

The advert being worked on is the newest unfiled ``advert_extract`` row in
``ai_jobs``, not session state, so a page reload doesn't lose it.
"""

from __future__ import annotations

import datetime as dt
import sqlite3

import streamlit as st

import ai_panel
import claude_jobs as cj
import config
import db
from normalize import canonical_link, clean, norm_date, parse_job_id, tc_key

PROFILE = "advert_extract"
TYPES = ["", "Permanent", "Contract", "Fixed term", "Temporary", "Freelance"]
MIN_ADVERT = 40


# --------------------------------------------------------------------------- #
# Logic (no Streamlit)
# --------------------------------------------------------------------------- #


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


def pending(conn: sqlite3.Connection) -> dict | None:
    """The newest advert Claude was asked to read that is neither saved nor discarded."""
    row = conn.execute(
        "SELECT id FROM ai_jobs WHERE profile = ? AND applied_at IS NULL "
        "AND status != 'cancelled' ORDER BY id DESC LIMIT 1",
        (PROFILE,),
    ).fetchone()
    return cj.get(conn, row["id"]) if row else None


def close(conn: sqlite3.Connection, ai_id: int, note: str) -> None:
    """Mark this advert, and any older unfiled ones, as dealt with."""
    conn.execute(
        "UPDATE ai_jobs SET applied_at = datetime('now'), applied_note = ? "
        "WHERE profile = ? AND applied_at IS NULL AND id <= ?",
        (note, PROFILE, ai_id),
    )
    conn.commit()


def request(conn: sqlite3.Connection, link: str, advert_text: str) -> int:
    """Ask Claude to read an advert. Pasted text wins over fetching the link."""
    payload: dict = {
        "link": (canonical_link(link) or "")[:2000],
        "advert_text": advert_text.strip()[:30_000],
    }
    candidate, _ = cj.load_candidate()
    if candidate:
        payload["candidate"] = candidate
    return cj.submit(conn, PROFILE, payload)


def draft(item: dict | None) -> dict:
    """Form values from a finished job; blanks when there is nothing to use."""
    result = (item or {}).get("result") or {}
    fields = ("title", "company", "type", "rate", "location", "posted", "fit_notes")
    out = {f: cj.text(result.get(f)) for f in fields}
    out["posted"] = norm_date(out["posted"]) or ""
    sent = (item or {}).get("input") or {}
    out["link"], out["advert_text"] = cj.text(sent.get("link")), cj.text(sent.get("advert_text"))
    return out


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


# --------------------------------------------------------------------------- #
# Streamlit
# --------------------------------------------------------------------------- #


@st.cache_data(ttl=300, show_spinner=False)
def _server_can_read() -> bool:
    try:
        return PROFILE in cj.server_profiles()
    except cj.ClaudeWebError:
        return False


def _describe(rows: list[dict]) -> str:
    return "; ".join(
        f"#{r['id']} {r['title']} — {r['company'] or 'no company'} ({r['status']})"
        for r in rows[:3]
    )


def _finish() -> None:
    # The grid's unsaved edits are stored by row position; a new row would shift
    # them onto the wrong role, so the grid starts afresh.
    st.session_state.pop("grid", None)
    st.cache_data.clear()
    st.rerun()


def _grid_has_edits() -> bool:
    state = st.session_state.get("grid") or {}
    return any(state.get(k) for k in ("edited_rows", "added_rows", "deleted_rows"))


@st.fragment(run_every="3s")
def _waiting(ai_id: int, doing: str = "Claude is reading the advert…") -> None:
    try:
        with db.connect() as conn:
            cj.sync(conn)
            item = cj.get(conn, ai_id)
    except cj.ClaudeWebError as exc:
        st.warning(f"Couldn't check on it: {exc}")
        return
    if item is None or item["status"] not in cj.ACTIVE:
        st.cache_data.clear()
        st.rerun(scope="app")
    st.info(f"⏳ {doing} {item['progress'] or ''}")


def _ask() -> None:
    """Step 1: what to read."""
    with st.form("add_role_ask", clear_on_submit=False):
        link = st.text_input("Link to the advert", key="add_ask_link")
        text = st.text_area(
            "Advert text",
            key="add_ask_text",
            height=140,
            help="Copy the whole advert, including salary, location and any conditions. "
            "Indeed and LinkedIn usually block automatic reading, so paste the text for those.",
        )
        go = st.form_submit_button("🤖 Read it with Claude", type="primary")
    if not go:
        return
    if len(text.strip()) < MIN_ADVERT and not link.strip():
        st.error("Paste the advert text or a link first.")
        return
    try:
        with db.connect() as conn:
            same, _ = find_duplicates(conn, None, None, link)
            if same:
                st.warning(f"This link is already in the tracker: {_describe(same)}.")
                return
            request(conn, link, text)
    except cj.ClaudeWebError as exc:
        st.error(str(exc))
        return
    st.rerun()


def _check(item: dict | None) -> None:
    """Step 2: the editable form. ``item`` is the finished job, or None by hand."""
    key = f"add_{item['id'] if item else 'manual'}_{st.session_state.get('add_round', 0)}"
    values = draft(item)
    types = TYPES if values["type"] in TYPES else [*TYPES, values["type"]]
    with st.form(key):
        c1, c2 = st.columns(2)
        values["title"] = c1.text_input("Title", values["title"], key=f"{key}_title")
        values["company"] = c2.text_input(
            "Company / recruiter", values["company"], key=f"{key}_company"
        )
        c1, c2, c3, c4 = st.columns([1, 1.3, 1.6, 1])
        values["type"] = c1.selectbox(
            "Type", types, index=types.index(values["type"]), key=f"{key}_type"
        )
        values["rate"] = c2.text_input("Rate / salary", values["rate"], key=f"{key}_rate")
        values["location"] = c3.text_input("Location", values["location"], key=f"{key}_location")
        values["posted"] = c4.text_input(
            "Posted", values["posted"], key=f"{key}_posted", placeholder="YYYY-MM-DD"
        )
        values["link"] = st.text_input("Link", values["link"], key=f"{key}_link")
        values["fit_notes"] = st.text_area(
            "Fit notes", values["fit_notes"], key=f"{key}_fit", height=80
        )
        if item is None:
            values["advert_text"] = st.text_area(
                "Advert text (optional)",
                key=f"{key}_advert",
                height=100,
                help="Remembered, so Claude can use it for your CV, cover letter and interview.",
            )
        anyway = st.checkbox("Save even if it looks like a duplicate", key=f"{key}_anyway")
        go = st.form_submit_button("💾 Save role", type="primary")

    with db.connect() as conn:
        same, similar = find_duplicates(conn, values["title"], values["company"], values["link"])
        if same and not (go and anyway):
            st.warning(f"Already in the tracker: {_describe(same)}.")
        elif similar and not go:
            st.info(f"Same title, different company: {_describe(similar)}. Could be the same job.")
        if not go or (same and not anyway):
            return
        try:
            rid = save(conn, values)
        except ValueError as exc:
            st.error(str(exc))
            return
        if item:
            close(conn, item["id"], f"added as role {rid}")
    st.session_state["add_round"] = st.session_state.get("add_round", 0) + 1
    st.session_state["add_next"] = {"role": rid, "title": values["title"], "job": None}
    for k in ("add_ask_link", "add_ask_text"):
        st.session_state.pop(k, None)
    _finish()


def _discard_button(item: dict, label: str) -> None:
    if st.button(label, key=f"add_discard_{item['id']}"):
        with db.connect() as conn:
            if item["status"] in cj.ACTIVE:
                try:
                    cj.cancel(conn, item["id"])
                except cj.ClaudeWebError:
                    pass  # it ends by itself on the server; stop following it here
            close(conn, item["id"], "discarded")
        st.rerun()


def _whats_next() -> None:
    """After saving: tailor a CV for the new role without hunting for the button."""
    state = st.session_state.get("add_next")
    if not state:
        return
    with db.connect() as conn:
        role = conn.execute("SELECT * FROM jobs WHERE id = ?", (state["role"],)).fetchone()
        job = cj.get(conn, state["job"]) if state["job"] else None
    if role is None:
        del st.session_state["add_next"]
        return
    with st.container(border=True):
        st.success(f"Added **{state['title']}** as role {state['role']}.")
        candidate, source = cj.load_candidate() if cj.enabled() else (None, "")
        if job and job["status"] in cj.ACTIVE:
            _waiting(job["id"], "Claude is tailoring your CV…")
        elif job and job["status"] == "succeeded":
            st.caption("Your CV is ready. Read it before you send it.")
            ai_panel.file_download(job, config.CV_DIR, "next")
        else:
            if job:
                st.error(f"The CV didn't work: {job['error'] or job['status']}")
            if source == "cv":
                ai_panel.profile_notice("next")
            if candidate and st.button("📄 Tailor CV for this role", key="add_next_cv"):
                payload = {"candidate": candidate, "role": cj.role_input(dict(role))}
                try:
                    with db.connect() as conn:
                        state["job"] = cj.submit(conn, "cv_tailor", payload, state["role"])
                except cj.ClaudeWebError as exc:
                    st.error(str(exc))
                    return
                st.rerun()
        if st.button("Done", key="add_next_done"):
            del st.session_state["add_next"]
            st.rerun()


def render() -> None:
    _whats_next()
    can_read = cj.enabled() and _server_can_read()
    with db.connect() as conn:
        item = pending(conn) if cj.enabled() else None
    with st.expander("➕ Add a role", expanded=item is not None):
        if _grid_has_edits():
            st.warning("You have unsaved edits in the table below. Save them before adding a role.")
        if item and item["status"] in cj.ACTIVE:
            _waiting(item["id"])
            _discard_button(item, "Stop")
            return
        if item:
            result = item["result"] or {}
            notes = [str(w) for w in result.get("warnings") or []]
            if item["status"] == "succeeded" and result.get("readable"):
                st.caption("Check what Claude read, correct anything, then save.")
                for note in notes:
                    st.warning(note)
                _check(item)
                _discard_button(item, "Discard")
            else:
                st.error(
                    "Claude couldn't read that advert. Copy the text from the page and paste it in."
                )
                for note in [*notes, *([item["error"]] if item["error"] else [])]:
                    st.caption(note)
                _discard_button(item, "Try again")
            return
        if not can_read:
            if cj.enabled():
                st.caption(
                    "Reading adverts with Claude isn't switched on at the server yet, "
                    "so fill this in by hand."
                )
            _check(None)
            return
        by_claude, by_hand = st.tabs(["From an advert", "By hand"])
        with by_claude:
            _ask()
        with by_hand:
            _check(None)
