# ADR-014 — Add a role from an advert, checked before it is saved

**Status:** Accepted

**Context.** Roles spotted by hand (often on Indeed) had to be typed into the grid's
blank bottom row, with no duplicate check. Indeed links were not recognised as job-ids.

**Decision.** An *Add a role* box above the grid (`add_role.py`). Paste the advert text or
a link; the server's `advert_extract` profile returns the tracker's fields, and the person
checks and saves them. Fields the advert doesn't state come back empty. The same form
works by hand when the server doesn't offer the profile.

- **Pasted text first.** Boards often block automatic reading, so text is used when given
  and an unreadable link asks for it.
- **Duplicates** (same job-id, link, or title and company, archive included) need an
  explicit tick. The same title under another company is only mentioned, because
  recruiters repost employers' jobs.
- **State lives in `ai_jobs`,** not the browser session: the newest unfiled
  `advert_extract` job is the one in the box, so a reload doesn't lose it.
- **Job-ids** now cover Indeed (`jk`, `vjk`) and LinkedIn, and links copied from their
  search pages are stored as the advert's own address. `to.indeed.com` codes are not ids:
  the same job gets a new one on every lookup. This extends ADR-005.

**Consequences.** Nothing is saved without a click. Reading an advert costs about $0.02.
An unedited `profile.example.json` is no longer sent to Claude as if it described you;
the uploaded CV is used instead.
