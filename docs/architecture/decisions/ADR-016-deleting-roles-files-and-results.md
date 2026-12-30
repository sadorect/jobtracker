# ADR-016 — Deleting roles, files and results

**Status:** Accepted. Adds to ADR-011 (archiving stays the choice for ended roles).

**Context.** Roles could only be deleted with a keyboard shortcut in the grid, and
generated files and Claude results not at all, so replaced CVs piled up.

**Decision.** Visible delete buttons, each behind a confirmation: *Delete a role*, *Files*
and *Delete this result*. A file goes along with a deleted role or result only when no
other role uses it. Files that Claude made and no role uses any more are marked as old
versions and chosen by default. A file not made by Claude is never chosen for you.

**Consequences.** Deletion is permanent; the app has no recycle bin.
