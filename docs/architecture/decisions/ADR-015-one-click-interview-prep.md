# ADR-015 — One-click interview prep, and adverts remembered per role

**Status:** Accepted. Extends ADR-013.

**Context.** Claude's likely questions were requested on the main page and imported on
another, so the Interview Prep page looked as if it expected you to know the questions.
Adverts pasted once had to be pasted again for each tool.

**Decision.**
- *Prepare me for this interview* asks for likely questions, at least half of them
  scenarios for that role. They are added to the role as they arrive and each gets a
  written answer (`prep_run.py`). Your own questions can be answered the same way.
- An answer goes straight in only when the question has none. Otherwise it waits in the
  drafts tab, so text you wrote is never changed. `[FILL IN]` markers still block *Ready*.
- Scenario answers say "I would". They may describe sound method for tools the profile
  doesn't show, but never claim experience of them.
- Both instructions travel in the server's existing `notes` field, so the server is unchanged.
- `jobs.advert_text` keeps the pasted advert. Every tool uses it; the CSV export omits it.
- After adding a role, *Tailor CV for this role* appears on the spot. While no profile is
  saved, a notice offers to save the one read from the CV, because without it a tailored
  CV has no name or contact line.

**Consequences.** One prep run is about a dozen small jobs against the key's daily budget.
