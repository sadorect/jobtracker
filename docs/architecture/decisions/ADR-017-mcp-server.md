# ADR-017 — An MCP server, so Claude can use the tracker in a chat

**Status:** Accepted.

**Context.** Working on a role with Claude meant copying adverts, CVs and answers between
the chat and the tracker.

**Decision.** `mcp_server.py` offers the tracker's existing functions as MCP tools, from the
same code and database. Run plainly it speaks stdio on your own computer. With
`JOBTRACKER_MCP_URL` set it serves HTTP on port 8000, protected by OAuth (`mcp_auth.py`):

- Claude registers itself. Only Claude's own callback addresses and programs on your own
  computer are accepted.
- You approve it on `/connections`. The reverse proxy keeps that page behind the tracker's
  password and adds the header `X-Tracker-Owner` with `JOBTRACKER_MCP_OWNER_SECRET`; the
  server refuses the page without it.
- Tokens are stored as hashes in `mcp_auth.db`. Access lasts 8 hours and renews itself; an
  unused connection ends after 90 days. `/connections` also lists recent use and disconnects.

Rules in the tools, not just in the instructions: no deleting; a duplicate role isn't added,
or a role's CV or letter replaced, without a flag that means the user agreed; a saved CV may
only name employers in the profile; nothing with a `[FILL IN]` marker is filed or marked ready.

**Reverse proxy.** Without the password: `/mcp`, `/authorize`, `/token`, `/register`,
`/revoke`, `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource/mcp`.
With it: `/connections` (plus the header) and the app itself.

**Consequences.** Anyone you approve can read everything in the tracker. Adverts are written
by strangers, so Claude is told to treat them as information; the missing delete tool and
the checks above limit what a hostile advert could cause.
