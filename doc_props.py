"""Document properties an employer can see (File > Info in Word)."""

from __future__ import annotations

import datetime as dt


def set_properties(doc, author: str, title: str) -> None:
    """Name the candidate as author, replacing python-docx's own defaults."""
    props = doc.core_properties
    props.author = props.last_modified_by = author or ""
    props.title = title
    props.comments = ""
    # python-docx's template otherwise says it was created in 2013.
    props.created = props.modified = dt.datetime.now(dt.timezone.utc)
