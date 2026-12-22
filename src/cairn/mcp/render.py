from __future__ import annotations

import json
from typing import Any

from ..models import PAGE_TYPES, GetResponse, MapNode, MapResponse, SearchResponse, WriteResponse

CAP = 8000
MAX_HITS, MAX_GROUPS = 12, 6


def _cap(text: str) -> str:
    return text if len(text) <= CAP else text[: CAP - 40].rsplit("\n", 1)[0] + "\n… (truncated; narrow the request)"


def search(resp: SearchResponse) -> str:
    if resp.mode == "grep":
        return _grep(resp)
    if resp.mode == "list":
        return _listing(resp)
    groups: dict[str, list[Any]] = {}
    for hit in resp.hits:
        if hit.node_ref not in groups and len(groups) >= MAX_GROUPS:
            continue
        groups.setdefault(hit.node_ref, []).append(hit)
        if sum(len(g) for g in groups.values()) >= MAX_HITS:
            break
    lines = []
    for hits in groups.values():
        h = hits[0]
        lines.append(f"{h.store} · {h.team}/{h.project} · {h.node_title} ({h.node_ref}) — {h.node_summary[:160]}")
        for hit in hits:
            lines.append(f"  {hit.ref}  {hit.type:<13} {hit.title}")
            mark = f" · {hit.provenance}" if hit.provenance in ("draft", "unreviewed") else ""
            lines.append(f"      matched: {', '.join(hit.matched)} · verified {hit.verified_at}{mark}")
    if resp.nodes:
        lines.append("Nodes that match on their own (read the outline with get):")
        lines += [f"  {n.ref}  {n.title} — {n.summary[:120]}" for n in resp.nodes]
    if resp.common_only:
        lines.append("Every term here is common, so results had to match all of them: add a more specific term.")
    if not resp.hits and not resp.nodes:
        lines.append("No matches in Cairn. An empty result is a normal answer: reformulate once at most, then proceed.")
    if resp.hits:
        refs = [h.ref for g in groups.values() for h in g]
        more = ", …" if len(refs) > 5 else ""
        lines.append(f"Next: get(refs=[{', '.join(refs[:5])}{more}]) for the entries you need.")
    if resp.unreachable:
        lines.append(f"(unreachable: {', '.join(resp.unreachable)})")
    return _cap("\n".join(lines))


def _listing(resp: SearchResponse) -> str:
    lines, page = [], None
    for e in resp.listed:
        if e.node_ref != page:
            page = e.node_ref
            lines.append(f"{e.store} · {e.node_title} ({e.node_ref}) · {e.path}")
        lines.append(f"  {e.ref}  {e.type:<13} {e.title}")
    end = resp.offset + len(resp.listed)
    if resp.listed:
        more = f" Next: the same call with offset={end}." if end < resp.total else ""
        lines.append(f"Entries {resp.offset + 1}-{end} of {resp.total}.{more} Read any with get.")
    else:
        lines.append(f"No entries past offset {resp.offset}; there are {resp.total}." if resp.total
                     else "No entries here.")
    if resp.unreachable:
        lines.append(f"(unreachable: {', '.join(resp.unreachable)})")
    return _cap("\n".join(lines))


def _grep(resp: SearchResponse) -> str:
    lines = []
    for g in resp.grep:
        lines.append(f"{g.ref} · {g.type} · {g.title} ({g.path})")
        lines += [f"  {n}: {line}" for n, line in g.lines]
    if not resp.grep:
        lines.append("No lines match.")
    else:
        lines.append("Next: get(refs=[…], offset=<line>) to read around a match.")
    if resp.unreachable:
        lines.append(f"(unreachable: {', '.join(resp.unreachable)})")
    return _cap("\n".join(lines))


GROUPS = tuple(zip(PAGE_TYPES, ("Sections", "Status", "Rules", "Artifacts"), strict=True))


def _entry(item: Any) -> str:
    meta = item.meta or {}
    facts = [f"{item.ref} · {item.type}", f"rev {item.rev}", f"verified {item.verified_at}",
             f"node {item.node_ref} ({item.path})"]
    if item.provenance:
        facts.append(item.provenance)
    if item.inject:
        facts.append("injected")
    if meta.get("state"):
        facts.append(f"state {meta['state']}")
    if meta.get("audience"):
        facts.append(f"for {meta['audience']} sessions")
    block = " · ".join(facts) + f"\n{item.title}"
    if meta.get("actions"):
        block += f"\nfires before: {' | '.join(meta['actions'])}"
    if item.type == "artifact":
        where = meta.get("file") or meta.get("url") or ""
        block += f"\nfile: {meta.get('name')} · {meta.get('mime') or '?'}" + (
            f" · {meta['size']:,} bytes" if meta.get("size") else "") + (f" · {where}" if where else "")
    if item.lines:
        last = item.offset + item.body.count("\n")
        more = f"; get with offset={last + 1} for more" if last < item.lines else ""
        block += f"\nlines {item.offset}–{last} of {item.lines}{more}"
    block += f"\n{item.body}"
    if item.keywords:
        block += f"\nkeywords: {', '.join(item.keywords)}"
    block += _links(item)
    for rev in item.history:
        block += f"\n  rev {rev.rev} ({rev.at}): {rev.title} — {rev.body[:200]}"
    return block


def _outline(item: Any) -> str:
    block = f"{item.ref} · {item.title}" + (f" ({item.path}) · rev {item.rev}" if item.path else "")
    if item.summary:
        block += f"\n{item.summary}"
    if item.binds:
        block += f"\nbound to: {', '.join(item.binds)}"
    for child in item.children:
        block += f"\n  child {child.ref}  {child.title} — {child.summary or ''}"
    grouped = {t for t, _ in GROUPS}
    for kind, heading in (*GROUPS, (None, "Notes")):
        mine = [e for e in item.entries if (e.type == kind if kind else e.type not in grouped)]
        if mine:
            block += f"\n  {heading}:"
            for e in mine:
                tag = e.state if kind == "status" else "" if kind else e.type
                block += f"\n    {e.ref}  {tag:<13} {e.title}{' (draft)' if e.draft else ''}"
    block += _links(item)
    extra = item.counts.get("entries", 0) - len(item.entries)
    if extra > 0:
        block += f"\n  … {extra} more entries: search(within={item.ref}, nested=false) lists them all"
    return block


def get(resp: GetResponse) -> str:
    blocks: list[str] = []
    cut: list[Any] = []
    used = 0
    for item in resp.items:
        if item.status != "ok":
            block = item.tombstone or f"{item.ref} — not found (or not visible to you)"
        else:
            block = _entry(item) if item.type else _outline(item)
        if used + len(block) > CAP:
            if not blocks and item.type and item.body:  # one item too long alone: its first lines, and how to go on
                block = _first_lines(item, CAP - 200)
            else:
                cut.append(item)
                block = f"{item.ref} · {item.type or 'page'} · {item.title} (not shown: get it alone)"
        blocks.append(block)
        used += len(block) + 2
    text = "\n\n".join(blocks)
    if cut:
        text = (f"{len(cut)} of {len(resp.items)} refs passed the {CAP:,}-character cap and show as headlines. "
                f"Call get again for: {', '.join(i.ref for i in cut)}\n\n{text}")
    if resp.unreachable:
        text += f"\n(unreachable: {', '.join(resp.unreachable)})"
    return text


def _first_lines(item: Any, room: int) -> str:
    lines = item.body.split("\n")
    total = item.lines or len(lines)
    head = _entry(item.model_copy(update={"body": "", "lines": None}))
    kept: list[str] = []
    for line in lines:
        if len(head) + sum(len(k) + 1 for k in kept) + len(line) + 80 > room:
            break
        kept.append(line)
    return _entry(item.model_copy(update={"body": "\n".join(kept), "lines": total}))


def _links(item: Any) -> str:
    out = "".join(f"\n  links to {link.ref} ({link.title}): {link.reason}" for link in item.links)
    return out + "".join(f"\n  linked from {link.ref} ({link.title}): {link.reason}" for link in item.linked_from)


def map_(resp: MapResponse) -> str:
    lines = []

    def walk(node: MapNode, indent: int) -> None:
        lines.append(f"{'  ' * indent}{node.ref}  {node.title} [{node.entries}] — {node.summary}")
        for child in node.children:
            walk(child, indent + 1)

    for store in resp.stores:
        lines.append(f"store {store.store} (you: {store.user})")
        for p in store.projects:
            lines.append(f"  project {p.ref}  {p.team}/{p.name} (role: {p.role})")
            for node in p.nodes:
                walk(node, 2)
        if not store.projects:
            lines.append("  (no projects visible to you)")
    if resp.unreachable:
        lines.append(f"(unreachable: {', '.join(resp.unreachable)})")
    return _cap("\n".join(lines))


def write(resp: WriteResponse) -> str:
    return f"{resp.message}: {resp.ref}" + (f" (rev {resp.rev})" if resp.rev else "")


def error(code: str, message: str, duplicates: list[Any] | None = None) -> str:
    text = f"error ({code}): {message}"
    for d in duplicates or []:
        text += f"\n  {d.ref}  (similarity {d.score})  {d.title}"
    return text


def admin(result: dict[str, Any]) -> str:
    return _cap(json.dumps(result, indent=1, default=str))
