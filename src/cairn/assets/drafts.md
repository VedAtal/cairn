---
name: cairn-drafts
description: Review the drafts subagents added to Cairn in this session, then promote each one worth keeping and archive the rest. Use when Cairn reports subagent drafts, and before ending a session that ran subagents.
---

Subagents' Cairn writes are drafts: kept, but out of search and injection until this session decides.

1. Run `cairn drafts --session ${CLAUDE_SESSION_ID}` for this session's drafts, then `get` them in one call.
2. Keep a draft only if it passes the write bar: it helps a different task, isn't in the code, git or the ticket,
   will still be true in six months, and would be costly to rediscover (not a quirk an agent finds in minutes from the
   docs, a quick try or the code, nor a decision that isn't pivotal or whose reason is obvious, nor a quirk of an
   external tool or library). It must state the fact or rule itself, not a session log. Search Cairn for an entry
   that already says it.
3. For each draft:
   - worth keeping as written: `write` op=promote;
   - worth keeping with fixes: `write` op=update first (a sharper title, a shorter body, or a move to the right
     page), then promote;
   - a duplicate: fold anything new into the existing entry with update, then archive the draft;
   - not worth keeping: `write` op=archive, with a one-line reason.
4. Tell the user in one short list what you kept and what you dropped, with refs.
