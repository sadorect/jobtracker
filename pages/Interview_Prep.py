"""Interview prep page: questions, notes and rounds for one role (ADR-013).

Data logic lives in prep.py, and asking Claude for questions and answers in
prep_run.py. This page only draws them and saves your edits. Without the Claude
server it still works for questions and answers you write yourself.
"""

from __future__ import annotations

import datetime as dt

import streamlit as st

import claude_jobs as cj
import db
import prep
import prep_run

st.set_page_config(page_title="Interview prep", page_icon="🎤", layout="wide")
db.init_db()  # idempotent; this page can be opened before the main one


def _toast(message: str) -> None:
    st.session_state["prep_flash"] = message


@st.cache_data(ttl=300, show_spinner=False)
def _server_has_answer_draft() -> bool:
    """Whether the Claude server offers the answer_draft profile (checked every 5 min)."""
    try:
        return "answer_draft" in cj.server_profiles()
    except cj.ClaudeWebError:
        return False


CAN_CLAUDE = cj.enabled() and _server_has_answer_draft()


def _selected_role(roles: list[dict]) -> dict:
    ids = [r["id"] for r in roles]
    wanted = st.query_params.get("role")
    default = ids.index(int(wanted)) if wanted and wanted.isdigit() and int(wanted) in ids else 0
    return st.selectbox(
        "Role",
        roles,
        index=default,
        format_func=lambda r: (
            f"{r['title'] or '(untitled)'} — {r['company'] or '—'}  [{r['status']}]"
        ),
    )


st.title("🎤 Interview prep")
if msg := st.session_state.pop("prep_flash", None):
    st.toast(msg)

with db.connect() as conn:
    roles = prep.prep_roles(conn)
if not roles:
    st.info("No active roles yet. Add one on the main page first.")
    st.stop()

role = _selected_role(roles)
rid = role["id"]
st.query_params["role"] = str(rid)

if cj.enabled():
    try:
        with db.connect() as conn:
            if prep_run.active(conn, rid):
                cj.sync(conn)
            prep_run.settle(conn, rid)
    except (cj.ClaudeWebError, ValueError) as exc:
        st.warning(str(exc))

with db.connect() as conn:
    running = prep_run.active(conn, rid)
    failure = prep_run.last_failure(conn, rid)
    todo = prep_run.unanswered(conn, rid)
    ready, total = prep.readiness(conn, rid)
    questions = prep.list_questions(conn, rid)
    notes = prep.get_notes(conn, rid)
    rounds = prep.list_rounds(conn, rid)
    full_role = prep.get_role(conn, rid) or {}
    bank = prep.list_stories(conn)
    linked = {q['id']: [s['id'] for s in prep.stories_for_question(conn, q['id'])]
              for q in questions}

c1, c2, c3 = st.columns(3)
c1.metric("Questions ready", f"{ready} / {total}")
c2.metric("Interview rounds", len(rounds))
c3.metric("Status", role["status"] or "—")
if full_role.get("link"):
    cv = full_role.get("cv_version") or "none yet"
    st.caption(f"[Job posting]({full_role['link']}) · CV: {cv}")



@st.fragment(run_every="4s")
def _progress() -> None:
    """Follow running jobs; redraw the page when the questions arrive and at the end."""
    try:
        with db.connect() as conn:
            cj.sync(conn)
            prep_run.settle(conn, rid)
            now = prep_run.active(conn, rid)
    except (cj.ClaudeWebError, ValueError) as exc:
        st.warning(str(exc))
        return
    if not now or ("interview_prep" in running and "interview_prep" not in now):
        st.rerun(scope="app")
    if "interview_prep" in now:
        st.info("⏳ Claude is working out what they are likely to ask. This takes a few minutes.")
    else:
        st.info(
            f"⏳ Claude is writing answers: {now['answer_draft']} to go. They fill in below when "
            "all are done, so wait before typing in an empty answer."
        )


def _ask_claude(has_questions: bool) -> None:
    if not has_questions:
        st.markdown("#### Get ready for this interview")
        st.write(
            "Claude reads the advert, looks up the employer, and gives you the questions you're "
            "likely to face, including \"what would you do if…\" scenarios for this job. Each "
            "comes with a written answer based on your CV, for you to check and put in your words."
        )
    if not full_role.get("advert_text"):
        st.caption(
            "Paste the advert if the link is from Indeed or LinkedIn, because Claude usually "
            "can't open those."
        )
    with st.form("prep_ask"):
        advert = ""
        if not full_role.get("advert_text"):
            advert = st.text_area("Advert text", height=120)
        a, b = st.columns(2)
        fmt = a.text_input("Interview format (if known)", placeholder="30-min video call")
        people = b.text_input("Interviewers (if known, separated by commas)")
        label = "🎤 Get more questions" if has_questions else "🎤 Prepare me for this interview"
        go = st.form_submit_button(label, type="primary")
    if not go:
        return
    if not (advert.strip() or full_role.get("advert_text") or full_role.get("link")):
        st.error("This role has no link, so paste the advert text first.")
        return
    try:
        with db.connect() as conn:
            if advert.strip():
                db.update_job(conn, rid, {"advert_text": advert.strip()})
            names = [p.strip() for p in people.split(",") if p.strip()]
            prep_run.request_prep(conn, rid, fmt, names)
    except (cj.ClaudeWebError, ValueError) as exc:
        st.error(str(exc))
        return
    st.rerun()


def _send_drafts(question_ids: list[int]) -> None:
    try:
        with db.connect() as conn:
            prep_run.draft_answers(conn, rid, question_ids)
    except (cj.ClaudeWebError, ValueError) as exc:
        st.error(str(exc))
        return
    st.rerun()


if cj.enabled():
    has_ai = any(q["source"] == "ai" for q in questions)
    if running:
        _progress()
    else:
        if failure:
            st.error(f"The last request for questions failed: {failure}")
        if has_ai:
            with st.expander("🎤 Get more questions for this role"):
                _ask_claude(True)
        else:
            with st.container(border=True):
                _ask_claude(False)

tab_q, tab_d, tab_n, tab_r, tab_x = st.tabs(
    ["Questions", "Claude drafts", "Notes", "Interviews", "Export"]
)

with tab_q:
    if CAN_CLAUDE and todo and not running:
        if st.button(f"✍️ Write answers for {len(todo)} unanswered question(s)", key="prep_todo"):
            _send_drafts([q["id"] for q in todo])
    if not questions:
        st.caption("No questions yet.")
    for q in questions:
        mark = {"Ready": "✅", "Drafted": "✏️"}.get(q["status"], "⬜")
        yours = "" if q["source"] == "ai" else "  ·  _yours_"
        with st.expander(f"{mark} {q['question']}{yours}"):
            if q["why_asked"]:
                st.markdown(f"**Why they ask:** {q['why_asked']}")
            if q["answer_outline"]:
                st.markdown(f"**Outline:** {q['answer_outline']}")
            if q["evidence"]:
                st.markdown(f"**Draw on:** {q['evidence']}")
            if prep.has_placeholders(q["my_answer"]):
                st.warning("Replace each [FILL IN: …] with the real detail, or cut that part.")
            with st.form(f"prep_q_{q['id']}"):
                answer = st.text_area("Answer (edit it into your own words)",
                                      q["my_answer"] or "", height=280)
                status = st.selectbox(
                    "Status", prep.QUESTION_STATUSES,
                    index=prep.QUESTION_STATUSES.index(q["status"]),
                )
                picked = st.multiselect(
                    "Stories to use (from your Story bank)",
                    [s["id"] for s in bank],
                    default=linked.get(q["id"], []),
                    format_func=lambda sid: next(s["title"] for s in bank if s["id"] == sid),
                    help="Your own examples. Add them on the Story bank page.",
                )
                save, draft, claude, drop = st.columns(4)
                if save.form_submit_button("Save", type="primary"):
                    try:
                        with db.connect() as conn:
                            prep.update_question(conn, q["id"], my_answer=answer, status=status)
                            prep.set_question_stories(conn, q["id"], picked)
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        _toast("Saved.")
                        st.rerun()
                if draft.form_submit_button("Draft from stories"):
                    with db.connect() as conn:
                        prep.set_question_stories(conn, q["id"], picked)
                        chosen = prep.stories_for_question(conn, q["id"])
                        text = prep.compose_answer(chosen)
                        if text:
                            # Never overwrite your wording: add the draft underneath.
                            merged = f"{answer.strip()}\n\n---\n{text}" if answer.strip() else text
                            # [add: ...] gaps mean it is not Ready yet.
                            new_status = "Drafted" if prep.has_placeholders(merged) else status
                            prep.update_question(
                                conn, q["id"], my_answer=merged, status=new_status
                            )
                    _toast("Draft added from your stories." if text else "Pick a story first.")
                    st.rerun()
                if claude.form_submit_button(
                    "Draft with Claude",
                    disabled=not CAN_CLAUDE,
                    help="Sends this question, your linked stories and your profile to the Claude "
                    "server. Unknown details come back as [FILL IN] gaps, never invented."
                    if CAN_CLAUDE else "Needs the Claude server with the answer_draft profile.",
                ):
                    with db.connect() as conn:
                        prep.update_question(conn, q["id"], my_answer=answer)
                        prep.set_question_stories(conn, q["id"], picked)
                    _send_drafts([q["id"]])
                if drop.form_submit_button("Delete question"):
                    with db.connect() as conn:
                        prep.delete_question(conn, q["id"])
                    _toast("Question deleted.")
                    st.rerun()
    st.divider()
    with st.form("prep_add_question", clear_on_submit=True):
        new_q = st.text_input("Ask or add your own question")
        a, b = st.columns(2)
        ask = a.form_submit_button("✍️ Add and have Claude answer it", disabled=not CAN_CLAUDE)
        add = b.form_submit_button("Add without an answer")
    if (ask or add) and new_q.strip():
        with db.connect() as conn:
            added = prep.add_question(conn, rid, new_q)
        if added and ask:
            _send_drafts([added])
        else:
            _toast("Question added." if added else "That question is already on the list.")
            st.rerun()

with tab_d:
    if not cj.enabled():
        st.caption("The Claude server isn't connected (set CLAUDE_WEB_URL and CLAUDE_WEB_API_KEY).")
    elif not CAN_CLAUDE:
        st.info(
            "The server doesn't offer the `answer_draft` profile yet. Apply "
            "`docs/server/claude-web-answer_draft.patch` to the server, then enable the "
            "profile on your key."
        )
    with db.connect() as conn:
        drafts = prep.list_answer_drafts(conn, rid)
        if any(d["status"] in ("queued", "running") for d in drafts):
            try:
                cj.sync(conn)
                conn.commit()
            except cj.ClaudeWebError as exc:
                st.warning(str(exc))
            drafts = prep.list_answer_drafts(conn, rid)
    if st.button("Refresh", key="prep_drafts_refresh"):
        st.rerun()
    if not drafts:
        st.caption("No drafts yet. A draft for a question you have already answered waits here.")
    for d in drafts:
        res = d["result"] or {}
        with st.expander(f"{d['question']}  ·  {d['status']}", expanded=d["status"] == "succeeded"):
            if d["status"] == "failed":
                st.error(d["error"] or "The draft failed.")
            elif d["status"] != "succeeded":
                st.caption(d["progress"] or "Working…")
            else:
                st.text(res.get("answer", ""))
                for f in res.get("fill_ins") or []:
                    st.warning(f"{f.get('marker')}: {f.get('needed')}")
                for g in res.get("gaps") or []:
                    st.caption(f"Not in your profile or stories: {g}")
                if res.get("honesty_check"):
                    st.info(res["honesty_check"])
                if d["applied_at"]:
                    st.caption(f"Added to your answer ({d['applied_at']}).")
                elif st.button("Add to my answer", key=f"prep_apply_{d['id']}"):
                    try:
                        with db.connect() as conn:
                            info = prep.apply_answer_draft(conn, d["id"])
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        _toast(
                            "Added under your answer. "
                            f"{info['fill_ins']} gap(s) to fill before it can be Ready."
                        )
                        st.rerun()

with tab_n:
    with st.form("prep_notes"):
        values = {
            "employer": st.text_area("Employer", notes["employer"], height=140),
            "role_focus": st.text_area(
                "What they need to hear (one per line)", notes["role_focus"]
            ),
            "talking_points": st.text_area(
                "Talking points (one per line)", notes["talking_points"]
            ),
            "risks": st.text_area("Handle honestly: gaps (one per line)", notes["risks"]),
            "questions_to_ask": st.text_area(
                "Questions to ask them (one per line)", notes["questions_to_ask"]
            ),
        }
        if st.form_submit_button("Save notes", type="primary"):
            with db.connect() as conn:
                prep.save_notes(conn, rid, values)
            _toast("Notes saved.")
            st.rerun()

with tab_r:
    with st.form("prep_add_round", clear_on_submit=True):
        a, b, c = st.columns(3)
        day = a.date_input("Date", value=None)
        at = b.time_input("Time", value=None)
        fmt = c.text_input("Format", placeholder="phone / video / on-site / test")
        people = st.text_input("Interviewers")
        if st.form_submit_button("Add round"):
            when = None
            if day and at:
                when = dt.datetime.combine(day, at).isoformat(sep=" ", timespec="minutes")
            elif day:
                when = day.isoformat()
            with db.connect() as conn:
                prep.add_round(
                    conn, rid, scheduled_at=when, format=fmt.strip(), interviewers=people.strip()
                )
            _toast("Round added.")
            st.rerun()
    for r in rounds:
        label = f"Round {r['round_no']} — {r['scheduled_at'] or 'date TBC'}"
        with st.expander(label):
            with st.form(f"prep_r_{r['id']}"):
                x, y = st.columns(2)
                f_when = x.text_input("When", r["scheduled_at"] or "")
                f_fmt = y.text_input("Format", r["format"] or "")
                f_people = st.text_input("Interviewers", r["interviewers"] or "")
                f_notes = st.text_area("Notes after the interview", r["notes"] or "")
                f_out = st.text_input("Outcome", r["outcome"] or "")
                s, d = st.columns(2)
                if s.form_submit_button("Save", type="primary"):
                    with db.connect() as conn:
                        prep.update_round(
                            conn, r["id"], scheduled_at=f_when.strip(), format=f_fmt.strip(),
                            interviewers=f_people.strip(), notes=f_notes,
                            outcome=f_out.strip(),
                        )
                    _toast("Round saved.")
                    st.rerun()
                if d.form_submit_button("Delete round"):
                    with db.connect() as conn:
                        prep.delete_round(conn, r["id"])
                    _toast("Round deleted.")
                    st.rerun()

with tab_x:
    with db.connect() as conn:
        sheet = prep.export_markdown(conn, rid)
    st.download_button(
        "⬇️ Download prep sheet (.md)", sheet,
        file_name=f"Interview prep - {role['company'] or 'role'} - {role['title'] or ''}.md",
    )
    st.markdown(sheet)
