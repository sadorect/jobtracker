"""Delete buttons, each behind a confirmation (ADR-016)."""

from __future__ import annotations

import pandas as pd
import streamlit as st

import db
import documents


def _done(message: str) -> None:
    st.session_state["delete_flash"] = message
    st.cache_data.clear()
    st.rerun()


def flash() -> None:
    if msg := st.session_state.pop("delete_flash", None):
        st.toast(msg, icon="🗑️")


def role_box() -> None:
    """Drawn before the grid, whose unsaved edits (kept by row position) it resets."""
    with db.connect() as conn:
        roles = [dict(r) for r in db.fetch_all(conn)]
    if not roles:
        return
    with st.expander("🗑️ Delete a role"):
        labels = {f"{r['id']} · {r['title']} — {r['company'] or '—'}": r["id"] for r in roles}
        pick = st.selectbox(
            "Role to delete", list(labels), index=None, placeholder="Choose a role", key="del_role"
        )
        if pick is None:
            return
        files = st.checkbox("Also delete its CVs and cover letters", True, key="del_role_files")
        st.caption("Its interview prep and Claude results go too. This can't be undone.")
        with st.popover("🗑️ Delete this role"):
            st.write(f"Delete **{pick}** for good?")
            if st.button("Yes, delete it", type="primary", key="del_role_yes"):
                try:
                    with db.connect() as conn:
                        documents.delete_role(conn, labels[pick], files)
                except (ValueError, OSError) as exc:
                    st.error(str(exc))
                    return
                st.session_state.pop("grid", None)
                _done(f"Deleted {pick}")


def files_box() -> None:
    with db.connect() as conn:
        files = documents.list_files(conn)
    if not files:
        return
    old = [f for f in files if f["superseded"]]
    title = f"🗂️ Files ({len(files)})" + (f" · {len(old)} old version(s)" if old else "")
    with st.expander(title):
        st.dataframe(
            pd.DataFrame(
                {
                    "File": f["name"],
                    "Kind": f["kind"],
                    "Used by": "; ".join(
                        f"{r['id']} · {r['company'] or r['title']}" for r in f["used_by"]
                    )
                    or ("old version" if f["superseded"] else "no role"),
                    "Saved": f["modified"].strftime("%Y-%m-%d %H:%M"),
                }
                for f in files
            ),
            hide_index=True,
            width="stretch",
        )
        names = {str(f["path"]): f for f in files}
        picked = st.multiselect(
            "Files to delete",
            list(names),
            default=[str(f["path"]) for f in old],
            format_func=lambda p: names[p]["name"],
            help="Old versions are chosen for you. Remove any you want to keep.",
            # New files or deletions start a fresh choice.
            key=f"del_files_{hash(tuple(names))}",
        )
        if not picked:
            return
        with st.popover(f"🗑️ Delete {len(picked)} file(s)"):
            st.write("Delete for good?")
            for p in picked:
                in_use = " (**in use by a role**)" if names[p]["used_by"] else ""
                st.markdown(f"- {names[p]['name']}{in_use}")
            if st.button("Yes, delete", type="primary", key="del_files_yes"):
                try:
                    with db.connect() as conn:
                        n = documents.delete_files(conn, [names[p]["path"] for p in picked])
                except OSError as exc:
                    st.error(str(exc))
                    return
                _done(f"Deleted {n} file(s)")


def result_button(item: dict) -> None:
    with st.popover("🗑️ Delete this result"):
        st.write("Delete it for good? Its file goes too, unless a role is using it.")
        if st.button("Yes, delete it", type="primary", key=f"del_result_{item['id']}"):
            try:
                with db.connect() as conn:
                    message = documents.delete_result(conn, item["id"])
            except (ValueError, OSError) as exc:
                st.error(str(exc))
                return
            _done(message)
