from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Row, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from ..db.schema import change_log, entries, entry_revisions, links, nodes, term_df, users, vocab
from ..models import ENTRY_TYPES, FACT_TYPES, Duplicate, EntryFields, NodeFields
from .access import AccessError, NotFound, Scope
from .analyzer import analyze, analyzed_text, is_opaque
from .search import candidates, doc_frequencies, safe_regex, token_concepts

MAX_TITLE, MAX_BODY, MAX_KEYWORDS, MAX_SUMMARY, MAX_NODE_KEYWORDS, MAX_DEPTH = 160, 1500, 8, 400, 12, 8
MAX_LINKS, MAX_REASON = 10, 200
# Body limits by type; a note's is MAX_BODY. Each type's error says what the limit is for.
BODY_LIMITS = {"rule": (400, "a rule is one imperative; link a note for the why"),
               "section": (20_000, "split it into more sections"),
               "status": (400, "a status item is one line, with at most a short note"),
               "artifact": (500_000, "attach a smaller text")}
MAX_ACTIONS, MAX_ACTION = 8, 200
type Links = tuple[list[tuple[str, int, str]], list[tuple[str, int]]] | None
DUP_THRESHOLD = 0.6
WRITE_QUOTA = 500  # changes per user per hour on a hosted store
_SLUG = re.compile(r"^[a-z0-9_]{1,48}$")
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿]")
_SECRETS = {
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "Stripe key": re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    "Cairn API key": re.compile(r"\bcairn_pat_[A-Za-z0-9_-]{20,}"),
    "OpenAI or Anthropic key": re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),
    # Not \b before the name: OPENAI_API_KEY has a word character there.
    "API key assignment": re.compile(
        r"(?i)(?<![a-z])(?:api[_-]?key|secret|password|passwd|token)\b\s*[:=]\s*['\"]?[A-Za-z0-9/+_\-]{16,}"
    ),
    "bearer token": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}"),
}


class WriteError(Exception):
    def __init__(self, message: str, code: str = "invalid", duplicates: list[Duplicate] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.duplicates = duplicates or []


def now() -> datetime:
    return datetime.now(UTC)


def clean(value: str) -> str:
    value = unicodedata.normalize("NFC", value).replace("\r\n", "\n").replace("\r", "\n")
    return _INVISIBLE.sub("", value).strip()


def _keywords(values: list[str], limit: int) -> list[str]:
    out: list[str] = []
    for kw in (clean(v) for v in values):
        if kw and kw.lower() not in (o.lower() for o in out):
            out.append(kw[:64])
    if len(out) > limit:
        raise WriteError(f"at most {limit} keywords")
    return out


# Three variables per term: one upsert must stay under SQLite's default cap of 32766.
DF_CHUNK = 5000
_RANDOMISH = re.compile(r"[A-Za-z0-9+/=_-]{32,}")
_SEPARATORS = re.compile(r"[/+=_-]+")
_PIECES = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_VOWELED = re.compile(r"(?i)[a-z]*[aeiouy][a-z]*")


def _entropy(value: str) -> float:
    return -sum(n / len(value) * math.log2(n / len(value)) for n in Counter(value).values())


def _readable(segment: str) -> bool:
    pieces = _PIECES.findall(segment)
    words = all(p.isdigit() or (p.isupper() and len(p) <= 4) or (len(p) > 1 and _VOWELED.fullmatch(p)) for p in pieces)
    # Keys switch case and digits far more often than names do.
    return words and len(pieces) <= max(len(segment), 8) / 4


# Paths and identifiers split into readable words; keys don't.
def _wordlike(token: str) -> bool:
    bad = [s for s in _SEPARATORS.split(token) if len(s) >= 3 and not _readable(s)]
    return all(len(s) < 8 for s in bad) and sum(map(len, bad)) <= len(token) / 5


def _check_secrets(*texts: str) -> None:
    for value in texts:
        for m in _RANDOMISH.findall(value):
            if _entropy(m) >= 4.0 and not _wordlike(m):
                raise WriteError(f'refused: "{m[:6]}…" ({len(m)} characters) looks like a random token (a key or '
                                 "secret?). Never store credentials; if it isn't one, reword it.", "secret")
        _check_patterns(value)


def _check_patterns(value: str) -> None:
    for name, pattern in _SECRETS.items():
        if pattern.search(value):
            raise WriteError(f"refused: looks like it contains a secret ({name}). Never store credentials.", "secret")


def validate_entry(fields: EntryFields, current: dict[str, Any] | None = None,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    merged = dict(current or {}) | {k: v for k, v in fields.model_dump().items() if v is not None}
    title, body = clean(merged.get("title") or ""), clean(merged.get("body") or "")
    kind = merged.get("type")
    if kind not in ENTRY_TYPES:
        raise WriteError(f"type must be one of {', '.join(ENTRY_TYPES)}")
    if not title:
        raise WriteError("title is required: one line stating the fact")
    limit, why = BODY_LIMITS.get(kind, (MAX_BODY, "one fact per entry, in one to three sentences"))
    # A body written under an earlier, larger limit stays editable until it is rewritten.
    if len(title) > MAX_TITLE or (fields.body is not None and len(body) > limit):
        raise WriteError(f"title must be ≤ {MAX_TITLE} characters and body ≤ {limit:,}: {why}")
    keywords = _keywords(merged.get("keywords") or [], MAX_KEYWORDS)
    title_words = set(analyze(title))
    keywords = [k for k in keywords if not set(analyze(k)) <= title_words]
    # An artifact's text is data (ids, hashes), so only credential patterns are refused there.
    _check_secrets(title, *keywords, *([] if kind == "artifact" else [body]))
    if kind == "artifact":
        _check_patterns(body)
    return {"type": kind, "title": title, "body": body, "keywords": keywords,
            "meta": _meta(kind, fields, (current or {}).get("meta"), extra)}


def _meta(kind: str, fields: EntryFields, current: dict[str, Any] | None, extra: dict[str, Any] | None
          ) -> dict[str, Any] | None:
    if fields.state is not None and kind != "status":
        raise WriteError("state is for status items (type status)")
    if (fields.audience is not None or fields.actions is not None) and kind != "rule":
        raise WriteError("audience and actions are for rules (type rule)")
    old = dict(current or {} if extra is None else extra)  # given meta replaces the stored one, so reverts are exact
    if kind == "rule":
        actions = fields.actions if fields.actions is not None else old.get("actions", [])
        for action in actions:
            if len(action) > MAX_ACTION:
                raise WriteError(f"an action pattern is at most {MAX_ACTION} characters")
            try:
                safe_regex(action)  # every Bash command of every session in reach runs it
            except ValueError as exc:
                raise WriteError(f"action: {exc}") from exc
        audience = fields.audience or old.get("audience") or "all"
        return {"audience": audience, "actions": actions[:MAX_ACTIONS]} if audience != "all" or actions else None
    if kind == "status":
        return {"state": fields.state or old.get("state") or "now"}
    if kind in ("section", "artifact"):
        return old or None
    return None


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48]


def validate_node(fields: NodeFields, current: dict[str, Any] | None = None) -> dict[str, Any]:
    merged = dict(current or {}) | {k: v for k, v in fields.model_dump().items() if v is not None}
    title, summary = clean(merged.get("title") or ""), clean(merged.get("summary") or "")
    slug = merged.get("slug") or ""
    if not _SLUG.match(slug):
        raise WriteError("slug must match [a-z0-9_]{1,48}")
    if not title or len(title) > MAX_TITLE or len(summary) > MAX_SUMMARY:
        raise WriteError(f"node needs a title ≤ {MAX_TITLE} characters and a summary ≤ {MAX_SUMMARY}")
    keywords = _keywords(merged.get("keywords") or [], MAX_NODE_KEYWORDS)
    _check_secrets(title, summary, *keywords)
    return {"slug": slug, "title": title, "summary": summary, "keywords": keywords}


async def _apply_df(conn: AsyncConnection, project_id: int, deltas: Counter[str]) -> None:
    """Sorted upserts: rows locked out of order across transactions could deadlock."""
    changed = sorted(t for t, d in deltas.items() if d)
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    for i in range(0, len(changed), DF_CHUNK):
        chunk = changed[i : i + DF_CHUNK]
        stmt = insert(term_df).values([{"term": t, "project_id": project_id, "df": deltas[t]} for t in chunk])
        await conn.execute(stmt.on_conflict_do_update(index_elements=["term", "project_id"],
                                                      set_={"df": term_df.c.df + stmt.excluded.df}))
        words = [{"term": t} for t in chunk if deltas[t] > 0 and not is_opaque(t)]
        if words:
            await conn.execute(insert(vocab).values(words).on_conflict_do_nothing())


def _delta(tokens: set[str], sign: int) -> Counter[str]:
    return Counter({t: sign for t in tokens})


def _entry_tokens(row: Any) -> set[str]:
    return set(row["an_head"].split()) | set(row["an_body"].split())


async def _fts(conn: AsyncConnection, table: str, row_id: int, cols: dict[str, str] | None) -> None:
    if conn.dialect.name != "sqlite":
        return
    await conn.execute(text(f"DELETE FROM {table}_fts WHERE rowid = :id"), {"id": row_id})
    if cols is not None:
        names = ", ".join(cols)
        await conn.execute(text(f"INSERT INTO {table}_fts (rowid, {names}) VALUES (:id, :{', :'.join(cols)})"),
                           {"id": row_id, **cols})


async def _log(conn: AsyncConnection, project_id: int, ref: str, op: str, user: int, summary: str,
               session: str | None = None) -> None:
    await conn.execute(change_log.insert().values(project_id=project_id, ref=ref, op=op, by=user, at=now(),
                                                  summary=summary[:200], session=session))


async def lock_writer(conn: AsyncConnection, user_id: int) -> None:
    await conn.execute(select(users.c.id).where(users.c.id == user_id).with_for_update())


async def check_quota(conn: AsyncConnection, user_id: int, limit: int) -> None:
    recent = (await conn.execute(select(func.count()).select_from(change_log).where(
        change_log.c.by == user_id, change_log.c.at > now() - timedelta(hours=1)))).scalar_one()
    if recent >= limit:
        raise WriteError(f"write quota reached ({limit} changes an hour); try again later", "quota")


async def get_node(conn: AsyncConnection, scope: Scope, node_id: int, lock: bool = False) -> Row[Any]:
    q = select(nodes).where(nodes.c.id == node_id)
    node = (await conn.execute(q.with_for_update() if lock else q)).first()
    if node is None:
        raise NotFound()
    scope.require_read(node.project_id)
    return node


async def get_entry(conn: AsyncConnection, scope: Scope, entry_id: int, lock: bool = False
                    ) -> tuple[Row[Any], Row[Any]]:
    q = select(entries).where(entries.c.id == entry_id)
    entry = (await conn.execute(q.with_for_update() if lock else q)).first()
    if entry is None:
        raise NotFound()
    return entry, await get_node(conn, scope, entry.node_id)


async def _guard(conn: AsyncConnection, scope: Scope, node: Row[Any], entry: Row[Any] | None = None,
                 subtree: bool = False, briefed: bool = False) -> None:
    scope.require_write(node.project_id)
    if scope.is_team_admin(scope.project_team[node.project_id]):
        return
    briefed = briefed or subtree or (entry is not None and entry.type == "rule")
    locked = (entry is not None and entry.inject) or node.inject or (briefed and bool(node.binds))
    if not locked and subtree:
        below = nodes.c.path.startswith(f"{node.path}/", autoescape=True)  # autoescape: "_" is a LIKE wildcard
        kids = await conn.execute(select(nodes.c.inject, nodes.c.binds).where(
            nodes.c.project_id == node.project_id, below))
        sub = select(nodes.c.id).where(nodes.c.project_id == node.project_id, (nodes.c.path == node.path) | below)
        flagged_entry = select(entries.c.id).where(entries.c.node_id.in_(sub), entries.c.inject).limit(1)
        locked = any(k.inject or k.binds for k in kids) or (await conn.execute(flagged_entry)).first() is not None
    if locked:
        raise AccessError("this content is injected into every session, so only admins can change it", "inject_locked")


def _live(node: Row[Any]) -> None:
    if not node.is_searchable:
        raise WriteError("that node is archived (or inside an archived node); unarchive it first", "archived")


async def _dedup(conn: AsyncConnection, scope: Scope, fields: dict[str, Any], exclude: list[int]) -> None:
    head = analyze(f"{fields['title']} {' '.join(fields['keywords'])}")
    pids = sorted(scope.readable)
    df = await doc_frequencies(conn, set(head), pids)
    rare = sorted(set(head), key=lambda t: (df.get(t, 0), t))[:12]
    ids = await candidates(conn, token_concepts(rare), pids, exclude=exclude, limit=20, drafts=None)
    if not ids:
        return
    new_head, new_body = set(head), set(analyze(fields["body"]))
    rows = await conn.execute(select(entries.c.id, entries.c.title, entries.c.an_head, entries.c.an_body)
                              .where(entries.c.id.in_(ids)))
    dups = []
    for row in rows.mappings():
        score = similarity(new_head, fields["title"], new_body, set(row["an_head"].split()), row["title"],
                           set(row["an_body"].split()))
        if score >= DUP_THRESHOLD:
            dups.append(Duplicate(ref=f"e{row['id']}", title=row["title"], score=round(score, 2)))
    if dups:
        dups.sort(key=lambda d: (-d.score, int(d.ref[1:])))
        raise WriteError("possible duplicates found; update one of them, or resend with distinct_from",
                         "duplicate", dups[:5])


def similarity(head: set[str], title: str, body: set[str], other_head: set[str], other_title: str,
               other_body: set[str]) -> float:
    jaccard = len(head & other_head) / len(head | other_head) if head | other_head else 0.0
    a, b = _trigrams(title), _trigrams(other_title)
    dice = 2 * len(a & b) / (len(a) + len(b)) if a and b else 0.0
    containment = len(body & other_body) / len(body) if body else 0.0
    return max(jaccard, dice, 0.8 * containment)


def _trigrams(value: str) -> set[str]:
    value = f"  {value.lower()} "
    return {value[i : i + 3] for i in range(len(value) - 2)}


def position(meta: dict[str, Any] | None, entry_id: int) -> float:
    return float((meta or {}).get("position", entry_id))


async def section_positions(conn: AsyncConnection, node_id: int) -> list[tuple[int, float]]:
    rows = await conn.execute(select(entries.c.id, entries.c.meta).where(
        entries.c.node_id == node_id, entries.c.type == "section", entries.c.is_searchable))
    return sorted(((r.id, position(r.meta, r.id)) for r in rows), key=lambda p: (p[1], p[0]))


async def add_entry(conn: AsyncConnection, scope: Scope, node_id: int, fields: EntryFields,
                    distinct_from: list[int], new_links: Links = None, *, extra: dict[str, Any] | None = None,
                    session: str | None = None) -> int:
    node = await get_node(conn, scope, node_id, lock=True)
    values = validate_entry(fields, extra=extra)
    await _guard(conn, scope, node, briefed=values["type"] == "rule")
    _live(node)
    if values["type"] == "section" and "position" not in (values["meta"] or {}):  # a new section goes last
        order = await section_positions(conn, node.id)
        values["meta"] = {**(values["meta"] or {}), "position": order[-1][1] + 1 if order else 1.0}
    if values["type"] in FACT_TYPES:
        await _dedup(conn, scope, values, distinct_from)
    user, ts = scope.principal.user_id, now()
    an = {"an_head": analyzed_text(values["title"], *values["keywords"]), "an_body": analyzed_text(values["body"])}
    entry_id = (await conn.execute(entries.insert().values(
        node_id=node.id, project_id=node.project_id, **values, **an, rev=1, inject=False, is_searchable=True,
        draft=False, created_at=ts, created_by=user, updated_at=ts, updated_by=user, verified_at=ts,
        verified_by=user, reviewed_at=None, reviewed_by=None,
    ).returning(entries.c.id))).scalar_one()
    await conn.execute(entry_revisions.insert().values(entry_id=entry_id, rev=1, by=user, at=ts, **values))
    await _fts(conn, "entries", entry_id, an)
    await _apply_df(conn, node.project_id, _delta(_entry_tokens(an), +1))
    await set_links(conn, scope, "e", int(entry_id), node.project_id, new_links)
    await _log(conn, node.project_id, f"e{entry_id}", "add", user, values["title"], session)
    return int(entry_id)


async def update_entry(conn: AsyncConnection, scope: Scope, entry_id: int, base_revision: int | None,
                       fields: EntryFields, distinct_from: list[int], new_links: Links = None,
                       extra: dict[str, Any] | None = None) -> int:
    entry, node = await get_entry(conn, scope, entry_id, lock=True)
    await _guard(conn, scope, node, entry, briefed=fields.type == "rule")
    if entry.archived_at is not None:
        raise WriteError("that entry is archived; unarchive it first", "archived")
    _live(node)
    if base_revision != entry.rev:
        raise WriteError(f"conflict: entry is at revision {entry.rev}; read it again and resend with that "
                         "base_revision", "conflict")
    current = {"type": entry.type, "title": entry.title, "body": entry.body, "keywords": entry.keywords,
               "meta": entry.meta}
    values = validate_entry(fields, current, extra)
    await set_links(conn, scope, "e", entry_id, node.project_id, new_links)
    if values == current:
        return int(entry.rev)
    if values["type"] in FACT_TYPES:
        await _dedup(conn, scope, values, [entry_id, *distinct_from])
    user, ts, rev = scope.principal.user_id, now(), entry.rev + 1
    an = {"an_head": analyzed_text(values["title"], *values["keywords"]), "an_body": analyzed_text(values["body"])}
    await conn.execute(update(entries).where(entries.c.id == entry_id)
                       .values(**values, **an, rev=rev, updated_at=ts, updated_by=user,
                               verified_at=ts, verified_by=user, reviewed_at=None, reviewed_by=None))
    await conn.execute(entry_revisions.insert().values(entry_id=entry_id, rev=rev, by=user, at=ts, **values))
    await _fts(conn, "entries", entry_id, an)
    if entry.is_searchable:
        before, after = _entry_tokens(entry._mapping), _entry_tokens(an)
        deltas = _delta(after - before, +1)
        deltas.update(_delta(before - after, -1))  # update(), not +: Counter arithmetic drops negative counts
        await _apply_df(conn, node.project_id, deltas)
    await _log(conn, node.project_id, f"e{entry_id}", "update", user, values["title"])
    return int(rev)


async def promote(conn: AsyncConnection, scope: Scope, entry_id: int) -> bool:
    entry, node = await get_entry(conn, scope, entry_id, lock=True)
    await _guard(conn, scope, node, entry)
    if not entry.draft:
        return False
    await conn.execute(update(entries).where(entries.c.id == entry_id).values(draft=False))
    await _log(conn, node.project_id, f"e{entry_id}", "promote", scope.principal.user_id, entry.title)
    return True


async def verify_entry(conn: AsyncConnection, scope: Scope, entry_id: int) -> None:
    entry, node = await get_entry(conn, scope, entry_id, lock=True)
    await _guard(conn, scope, node, entry)
    if entry.archived_at is not None:
        raise WriteError("that entry is archived", "archived")
    _live(node)
    await conn.execute(update(entries).where(entries.c.id == entry_id)
                       .values(verified_at=now(), verified_by=scope.principal.user_id))


async def archive(conn: AsyncConnection, scope: Scope, kind: str, item_id: int, reason: str | None,
                  restore: bool = False) -> None:
    user, ts = scope.principal.user_id, now()
    reason = clean(reason or "") or None
    if reason:
        _check_secrets(reason)
    values = {"archived_at": None, "archived_by": None, "archive_reason": None} if restore else \
        {"archived_at": ts, "archived_by": user, "archive_reason": reason}
    op = "unarchive" if restore else "archive"
    if kind == "e":
        entry, node = await get_entry(conn, scope, item_id, lock=True)
        await _guard(conn, scope, node, entry)
        await set_archived(conn, entry, values, restore and node.is_searchable, op, user)
        return
    node = await get_node(conn, scope, item_id, lock=True)
    await _guard(conn, scope, node, subtree=True)
    await conn.execute(update(nodes).where(nodes.c.id == item_id).values(**values))
    await refresh_searchable(conn, node.project_id, node.path)
    await _log(conn, node.project_id, f"n{item_id}", op, user, node.title)


async def set_archived(conn: AsyncConnection, entry: Row[Any], values: dict[str, Any], searchable: bool, op: str,
                       by: int) -> None:
    await conn.execute(update(entries).where(entries.c.id == entry.id).values(**values, is_searchable=searchable))
    if searchable != entry.is_searchable:
        await _apply_df(conn, entry.project_id, _delta(_entry_tokens(entry._mapping), +1 if searchable else -1))
    await _log(conn, entry.project_id, f"e{entry.id}", op, by, entry.title)


async def purge_entry(conn: AsyncConnection, scope: Scope, entry_id: int) -> None:
    entry, node = await get_entry(conn, scope, entry_id, lock=True)
    scope.require_team_admin(scope.project_team[node.project_id])
    tokens = _entry_tokens(entry._mapping)
    if entry.is_searchable:
        await _apply_df(conn, entry.project_id, _delta(tokens, -1))
    await conn.execute(delete(links).where(((links.c.from_kind == "e") & (links.c.from_id == entry_id))
                                           | ((links.c.to_kind == "e") & (links.c.to_id == entry_id))))
    for r in await conn.execute(select(entry_revisions).where(entry_revisions.c.entry_id == entry_id)):
        tokens |= set(analyzed_text(r.title, *r.keywords, r.body).split())  # an edit leaves old words at df 0
    await conn.execute(delete(entry_revisions).where(entry_revisions.c.entry_id == entry_id))
    await _fts(conn, "entries", entry_id, None)
    await conn.execute(delete(entries).where(entries.c.id == entry_id))
    # Purges are for leaked secrets and legal requests, so drop the words that only this entry used.
    words = sorted(tokens)
    for i in range(0, len(words), DF_CHUNK):
        chunk = words[i : i + DF_CHUNK]
        await conn.execute(delete(term_df).where(term_df.c.term.in_(chunk), term_df.c.df <= 0))
        await conn.execute(delete(vocab).where(vocab.c.term.in_(chunk),
                                               ~select(term_df.c.term).where(term_df.c.term == vocab.c.term).exists()))
    ref = f"e{entry_id}"
    # Any project: a moved entry's title is still in its old project's log.
    await conn.execute(update(change_log).where(change_log.c.ref == ref).values(summary="(purged)"))
    await _log(conn, entry.project_id, ref, "purge", scope.principal.user_id, "(purged)")


async def refresh_searchable(conn: AsyncConnection, project_id: int, path: str) -> None:
    parts = path.split("/")
    ancestors = ["/".join(parts[:i]) for i in range(1, len(parts))]
    archived_above = (await conn.execute(select(nodes.c.id).where(
        nodes.c.project_id == project_id, nodes.c.path.in_(ancestors), nodes.c.archived_at.is_not(None)
    ))).first() is not None
    subtree = (await conn.execute(select(nodes.c.id, nodes.c.path, nodes.c.archived_at, nodes.c.is_searchable).where(
        nodes.c.project_id == project_id, (nodes.c.path == path) | nodes.c.path.startswith(f"{path}/", autoescape=True)
    ).order_by(nodes.c.depth, nodes.c.id).with_for_update())).all()
    deltas: Counter[str] = Counter()
    dead: set[str] = set()
    for n in subtree:
        if n.archived_at is not None:
            dead.add(n.path)
        searchable = not archived_above and not any(n.path == d or n.path.startswith(d + "/") for d in dead)
        if searchable != n.is_searchable:
            await conn.execute(update(nodes).where(nodes.c.id == n.id).values(is_searchable=searchable))
        rows = await conn.execute(select(entries).where(entries.c.node_id == n.id).order_by(entries.c.id)
                                  .with_for_update())
        for e in rows.mappings():
            want = searchable and e["archived_at"] is None
            if want != e["is_searchable"]:
                await conn.execute(update(entries).where(entries.c.id == e["id"]).values(is_searchable=want))
                deltas.update(_delta(_entry_tokens(e), +1 if want else -1))
    await _apply_df(conn, project_id, deltas)


async def move(conn: AsyncConnection, scope: Scope, kind: str, item_id: int, target_node: int | None,
               target_project: int | None, across: bool = False) -> None:
    user = scope.principal.user_id
    target = await get_node(conn, scope, target_node) if target_node else None
    if target is not None and not target.is_searchable:
        raise WriteError("target node is archived", "archived")
    if kind == "e":
        if target is None:
            raise WriteError("an entry moves into a node: pass node")
        entry, node = await get_entry(conn, scope, item_id, lock=True)
        await _guard(conn, scope, node, entry)
        await _guard(conn, scope, target, briefed=entry.type == "rule")  # as if it were added there
        _live(node)
        project_id = _crossing(scope, node.project_id, target.project_id, across)
        await conn.execute(update(entries).where(entries.c.id == item_id).values(node_id=target.id))
        if project_id != node.project_id:
            await _rehome(conn, node.project_id, project_id, [], [item_id])
            if entry.archived_at is None:
                await conn.execute(update(entries).where(entries.c.id == item_id).values(is_searchable=True))
                await _apply_df(conn, project_id, _delta(_entry_tokens(entry._mapping), +1))
            await _log(conn, project_id, f"e{item_id}", "move", user, f"from n{node.id}")
        await _log(conn, node.project_id, f"e{item_id}", "move", user, f"to n{target.id}")
        return
    node = await get_node(conn, scope, item_id, lock=True)
    await _guard(conn, scope, node, subtree=True)
    if target is not None:
        await _guard(conn, scope, target)
    _live(node)
    if target_project and not target:
        scope.require_write(target_project)
    project_id = _crossing(scope, node.project_id, target.project_id if target else (target_project or node.project_id),
                           across)
    if target and target.project_id == node.project_id and (target.path == node.path
                                                            or target.path.startswith(node.path + "/")):
        raise WriteError("can't move a node into its own subtree")
    new_path = f"{target.path}/{node.slug}" if target else node.slug
    moved = await _reparent(conn, node, target.id if target else None, new_path, (target.depth + 1) if target else 1,
                            project_id)
    if project_id != node.project_id:
        held = (await conn.execute(select(entries.c.id).where(entries.c.node_id.in_(moved)))).scalars().all()
        await _rehome(conn, node.project_id, project_id, moved, list(held))
        await _log(conn, node.project_id, f"n{item_id}", "move", user, "to another project")
    await refresh_searchable(conn, project_id, new_path)
    await _log(conn, project_id, f"n{item_id}", "move", user, f"to {new_path}")


def _crossing(scope: Scope, source: int, target: int, across: bool) -> int:
    if source != target:
        if not across:
            raise WriteError("moving across projects is an admin op: admin move")
        for pid in (source, target):
            scope.require_team_admin(scope.project_team[pid])
    return target


async def _rehome(conn: AsyncConnection, source: int, target: int, node_ids: list[int], entry_ids: list[int]) -> None:
    rows = (await conn.execute(select(entries).where(entries.c.id.in_(entry_ids), entries.c.is_searchable))).mappings()
    deltas: Counter[str] = Counter()
    for e in rows:
        deltas.update(_delta(_entry_tokens(e), -1))
    await _apply_df(conn, source, deltas)
    # Searchability is recomputed in the target project, which adds the entries' terms there.
    await conn.execute(update(entries).where(entries.c.id.in_(entry_ids)).values(project_id=target,
                                                                                  is_searchable=False))
    if node_ids:
        await conn.execute(update(nodes).where(nodes.c.id.in_(node_ids)).values(is_searchable=False))
    owned = ((links.c.from_kind == "e") & links.c.from_id.in_(entry_ids)) | (
        (links.c.from_kind == "n") & links.c.from_id.in_(node_ids))
    await conn.execute(update(links).where(owned).values(project_id=target))
    # Their log rows hold titles, which readers of the project they left must no longer see.
    refs = [f"n{i}" for i in node_ids] + [f"e{i}" for i in entry_ids]
    await conn.execute(update(change_log).where(change_log.c.project_id == source, change_log.c.ref.in_(refs))
                       .values(project_id=target))
    for n in (await conn.execute(select(nodes.c.id, nodes.c.path).where(nodes.c.id.in_(node_ids)))).all():
        await conn.execute(update(change_log).where(  # these name the page's path, which was in the project it left
            change_log.c.project_id == target, change_log.c.ref == f"n{n.id}",
            change_log.c.op.in_(("create_node", "move"))).values(summary=n.path))


async def _reparent(conn: AsyncConnection, node: Row[Any], parent_id: int | None, new_path: str, depth: int,
                    project_id: int) -> list[int]:
    subtree = (await conn.execute(select(nodes).where(
        nodes.c.project_id == node.project_id,
        (nodes.c.path == node.path) | nodes.c.path.startswith(f"{node.path}/", autoescape=True),
    ))).all()
    shift = depth - node.depth
    if max(n.depth for n in subtree) + shift > MAX_DEPTH:
        raise WriteError(f"nodes nest at most {MAX_DEPTH} levels")
    clash = await conn.execute(select(nodes.c.id).where(nodes.c.project_id == project_id,
                                                        nodes.c.path == new_path, nodes.c.id != node.id))
    if clash.first():
        raise WriteError(f"a node already exists at {new_path}", "conflict")
    for n in subtree:
        path = new_path + n.path[len(node.path):]
        an_desc = analyzed_text(n.summary, path.replace("/", " "))
        values: dict[str, Any] = {"path": path, "depth": n.depth + shift, "an_desc": an_desc, "project_id": project_id}
        if n.id == node.id:
            values["parent_id"] = parent_id
        await conn.execute(update(nodes).where(nodes.c.id == n.id).values(**values))
        await _fts(conn, "nodes", n.id, {"an_head": n.an_head, "an_desc": an_desc})
    return [n.id for n in subtree]


async def create_node(conn: AsyncConnection, scope: Scope, project_id: int | None, parent_id: int | None,
                      fields: NodeFields, new_links: Links = None) -> int:
    parent = await get_node(conn, scope, parent_id, lock=True) if parent_id else None
    if parent is not None:  # a page beneath a flagged or bound one isn't injected, so any writer may add it
        scope.require_write(parent.project_id)
        _live(parent)
        project_id = parent.project_id
    if project_id is None:
        raise WriteError("create_node needs node (the parent) or project")
    scope.require_write(project_id)
    values = validate_node(fields)
    path = f"{parent.path}/{values['slug']}" if parent else values["slug"]
    depth = parent.depth + 1 if parent else 1
    if depth > MAX_DEPTH:
        raise WriteError(f"nodes nest at most {MAX_DEPTH} levels")
    if (await conn.execute(select(nodes.c.id).where(nodes.c.project_id == project_id, nodes.c.path == path))).first():
        raise WriteError(f"a node already exists at {path}", "conflict")
    user, ts = scope.principal.user_id, now()
    an = {"an_head": analyzed_text(values["title"], *values["keywords"]),
          "an_desc": analyzed_text(values["summary"], path.replace("/", " "))}
    node_id = (await conn.execute(nodes.insert().values(
        project_id=project_id, parent_id=parent_id, path=path, depth=depth, **values, **an, rev=1, inject=False,
        is_searchable=True, created_at=ts, created_by=user, updated_at=ts, updated_by=user,
    ).returning(nodes.c.id))).scalar_one()
    await _fts(conn, "nodes", node_id, an)
    await set_links(conn, scope, "n", int(node_id), project_id, new_links)
    await _log(conn, project_id, f"n{node_id}", "create_node", user, path)
    return int(node_id)


async def update_node(conn: AsyncConnection, scope: Scope, node_id: int, base_revision: int | None,
                      fields: NodeFields, new_links: Links = None) -> int:
    node = await get_node(conn, scope, node_id, lock=True)
    await _guard(conn, scope, node, briefed=bool(node.binds))  # a bound page's summary opens its briefing
    _live(node)
    if base_revision != node.rev:
        raise WriteError(f"conflict: node is at revision {node.rev}; read it again", "conflict")
    if fields.slug and fields.slug != node.slug:
        raise WriteError("renaming a slug isn't supported yet; change the title instead")
    current = {"slug": node.slug, "title": node.title, "summary": node.summary, "keywords": node.keywords}
    values = validate_node(fields, current)
    an = {"an_head": analyzed_text(values["title"], *values["keywords"]),
          "an_desc": analyzed_text(values["summary"], node.path.replace("/", " "))}
    user = scope.principal.user_id
    await conn.execute(update(nodes).where(nodes.c.id == node_id)
                       .values(**values, **an, rev=node.rev + 1, updated_at=now(), updated_by=user))
    await _fts(conn, "nodes", node_id, an)
    await set_links(conn, scope, "n", node_id, node.project_id, new_links)
    await _log(conn, node.project_id, f"n{node_id}", "update_node", user, values["title"])
    return int(node.rev + 1)


async def set_links(conn: AsyncConnection, scope: Scope, kind: str, item_id: int, project_id: int,
                    new_links: Links) -> None:
    if new_links is None:
        return
    add, remove = new_links
    for to_kind, to_id in remove:
        table = entries if to_kind == "e" else nodes
        readable = select(table.c.id).where(table.c.id == to_id, table.c.project_id.in_(scope.readable))
        await conn.execute(delete(links).where(links.c.from_kind == kind, links.c.from_id == item_id,
                                               links.c.to_kind == to_kind, links.c.to_id.in_(readable)))
    added = False
    for to_kind, to_id, raw_reason in add:
        reason = clean(raw_reason)
        if not reason or len(reason) > MAX_REASON:
            raise WriteError(f"each link needs a reason (≤ {MAX_REASON} characters): what the dependency does to you")
        _check_secrets(reason)
        if (to_kind, to_id) == (kind, item_id):
            continue
        table = entries if to_kind == "e" else nodes
        target = (await conn.execute(select(table.c.project_id, table.c.is_searchable)
                                     .where(table.c.id == to_id))).first()
        if target is None or target.project_id not in scope.readable or not target.is_searchable:
            raise WriteError(f"link target {to_kind}{to_id} not found, archived, or not visible to you", "not_found")
        same = (links.c.from_kind == kind, links.c.from_id == item_id, links.c.to_kind == to_kind,
                links.c.to_id == to_id)
        if not (await conn.execute(update(links).where(*same).values(reason=reason))).rowcount:
            await conn.execute(links.insert().values(project_id=project_id, from_kind=kind, from_id=item_id,
                                                     to_kind=to_kind, to_id=to_id, reason=reason,
                                                     created_by=scope.principal.user_id, created_at=now()))
            added = True
    if not added:
        return
    shown = 0
    for to_kind, table in (("e", entries), ("n", nodes)):  # hidden links don't count: the writer can't unlink them
        shown += (await conn.execute(select(func.count()).select_from(links.join(table, table.c.id == links.c.to_id))
                                     .where(links.c.from_kind == kind, links.c.from_id == item_id,
                                            links.c.to_kind == to_kind, table.c.is_searchable,
                                            table.c.project_id.in_(scope.readable)))).scalar_one()
    if shown > MAX_LINKS:
        raise WriteError(f"at most {MAX_LINKS} links per item; unlink some first")
