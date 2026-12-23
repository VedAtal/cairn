from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from ..cli.hooks import MAX_COMMAND, START_BUDGET, START_PARTS, SUBAGENT_BUDGET, matches
from ..core.access import Principal
from ..core.inject import HEADER, assign, heading, item_size, reaches, render_report
from ..core.store import Federation, RemoteError, StoreUnavailable
from ..models import Change, InjectGroup, InjectItem, InjectRequest, MapNode, MapRequest, Rule
from ..routers.api import federation
from .base import OPS, all_pages, items, mark, problem, render, user, walk

router = APIRouter(prefix="/ui")
BUDGETS = {"main": START_BUDGET, "subagent": SUBAGENT_BUDGET}
SCALE = 10_000
UNBOUND = "none"


@dataclass
class Stone:
    name: str
    ref: str
    size: int
    cls: str
    state: str  # full, title (body cut) or dropped


@dataclass
class Preview:  # what one start hook sends
    audience: str
    budget: int
    wanted: int
    sent: int
    text: str
    stones: list[Stone]
    number: int = 1
    pages: list[str] = field(default_factory=list)

    def where(self, size: int) -> float:
        return round(size / max(SCALE, self.wanted) * 100, 2)

    def cut(self, state: str) -> list[Stone]:
        return [s for s in self.stones if s.state == state]


@dataclass
class Briefing:  # every start hook's share, each with its own budget
    audience: str
    budget: int
    hooks: list[Preview]

    @property
    def wanted(self) -> int:
        return sum(h.wanted for h in self.hooks)

    @property
    def sent(self) -> int:
        return sum(h.sent for h in self.hooks)

    @property
    def text(self) -> str:
        return "\n".join(h.text for h in self.hooks)

    @property
    def stones(self) -> list[Stone]:
        return [s for h in self.hooks for s in h.stones]

    def cut(self, state: str) -> list[Stone]:
        return [s for h in self.hooks for s in h.cut(state)]


def preview(groups: list[InjectGroup], audience: str) -> Briefing:
    budget = BUDGETS[audience]
    parts = assign(groups, START_PARTS)
    shares = [(k, [g for g, j in zip(groups, parts, strict=True) if j == k]) for k in range(START_PARTS)]
    return Briefing(audience, budget, [_one(mine, audience, budget, k + 1) for k, mine in shares if mine])


def _one(groups: list[InjectGroup], audience: str, budget: int, number: int) -> Preview:
    text, sent = render_report(groups, budget)
    heads = len(HEADER.encode()) + sum(len(heading(g.label).encode()) for g in groups)
    stones = [Stone("Header and group titles", "", heads, "g3", "full")] if groups else []
    for g in groups:
        for i in g.items:
            got = sent.get((i.type, i.ref))
            cls = {"flagged": "g1", "areas": "g3"}.get(g.kind, "g2" if i.type == "rule" else "g3")
            state = "full" if got == "body" or (got and not i.body) else "title" if got else "dropped"
            stones.append(Stone(i.title, i.ref, item_size(i), cls, state))
    return Preview(audience, budget, sum(s.size for s in stones), len(text.encode()), text, stones, number,
                   [g.label for g in groups])


async def changes(fed: Federation, p: Principal, store: str, within: set[str] | None, names: dict[str, str],
                  limit: int) -> tuple[list[dict[str, Any]], int]:
    sets = await fed.changesets(p, store, 30)
    flat: list[Change] = [c for cs in sets for c in cs.changes][:200]
    found = await items(fed, p, [c.ref for c in flat if ":e" in c.ref][:60])
    rows, waiting = [], set()
    for c in flat:
        item = found.get(c.ref)
        page = item.node_ref if item else c.ref if ":n" in c.ref else None
        if within is not None and page not in within:
            continue
        cls, label = mark(item.provenance if item else None)
        if cls == "n":
            waiting.add(c.ref)
        rows.append({"change": c, "page": page, "page_title": names.get(page or "", ""), "pv": cls, "state": label})
    return rows[:limit], len(waiting) if within is not None else sum(cs.unreviewed for cs in sets)


@router.get("")
async def briefing(request: Request, area: str = "", aud: str = "main") -> Response:
    p = await user(request)
    fed = federation(request)
    aud = aud if aud in BUDGETS else "main"
    try:
        pages = await all_pages(fed, p)
        areas = [n for n in pages if n.binds]
        area = area or (areas[0].ref if areas else UNBOUND)
        page = next((n for n in areas if n.ref == area), None)
        groups, unreachable = await fed.inject(p, InjectRequest(
            remote=page.binds[0] if page else None, audience=aud))
        names = {n.ref: n.title for n in pages}
        store = page.ref.split(":")[0] if page else fed.stores[0].alias
        recent, waiting = await changes(fed, p, store, {n.ref for n in walk([page])} if page else None, names, 8)
    except Exception as exc:
        return render(request, "home.html", error=problem(exc), areas=[], area=UNBOUND, aud=aud)
    pv = preview(groups, aud)
    sizes = {s.ref: s for s in pv.stones}
    by_page: dict[str, dict[str, Any]] = {}
    for g in groups:
        for r in (i for i in g.items if i.type == "rule"):
            row = by_page.setdefault(r.page or "", {
                "ref": r.page, "title": names.get(r.page or "", "Unknown page"), "cls": sizes[r.ref].cls, "count": 0,
                "size": 0, "where": "this area" if g.kind == "area" else "every session"})
            row["count"] += 1
            row["size"] += sizes[r.ref].size
    summary = next((i.body for g in groups for i in g.items if (i.ref, i.type) == (area, "node")), "")
    now = [i for g in groups if g.kind == "area" for i in g.items if i.type == "status"]
    return render(request, "home.html", areas=areas, area=area, page=page, summary=summary, aud=aud, pv=pv,
                  rules=list(by_page.values()), now=now, recent=recent, waiting=waiting, unreachable=unreachable,
                  ops=OPS)


def _shown(rule: Rule, reach: set[str], scope: str, who: str, q: str, cmd: str) -> bool:
    text = f"{rule.title} {rule.body}".lower()
    return ((scope == "all" or scope in reach)
            and (who not in BUDGETS or reaches(rule.audience, who))
            and all(w in text for w in q.lower().split())
            and (not cmd or any(matches(a, cmd) for a in rule.actions)))


@router.get("/rules")
async def rules_page(request: Request, scope: str = "all", who: str = "any", q: str = "", cmd: str = "",
                     area: str = UNBOUND, aud: str = "main") -> Response:
    p = await user(request)
    fed = federation(request)
    cmd = cmd[:MAX_COMMAND]  # what the hook tests too
    ctx: dict[str, Any] = {"scope": scope, "who": who, "q": q, "cmd": cmd, "area": area,
                           "aud": aud if aud in BUDGETS else "main"}
    try:
        pages = await all_pages(fed, p)
        rules = await fed.rules(p)
        # A session in a bound repo also gets everything flagged, so its inject gives the unbound session too.
        sessions: dict[str, dict[str, list[InjectGroup]]] = {UNBOUND: {}}
        targets: list[MapNode | None] = [n for n in pages if n.binds] or [None]
        for page in targets:
            for a in BUDGETS:
                groups, _ = await fed.inject(p, InjectRequest(
                    remote=page.binds[0] if page else None, audience=a))
                sessions[UNBOUND].setdefault(a, [g for g in groups if g.kind != "area"])
                if page:
                    sessions.setdefault(page.ref, {})[a] = groups
    except Exception as exc:
        return render(request, "rules.html", error=problem(exc), groups=[], scopes=[], combos=[], **ctx)
    names = {n.ref: n.title for n in pages}
    repos = {n.ref: n.binds for n in pages}
    reached: dict[str, set[str]] = {r.ref: set() for r in rules}
    for by_aud in sessions.values():
        for g in (g for groups in by_aud.values() for g in groups):
            for i in (i for i in g.items if i.ref in reached):
                reached[i.ref].add(UNBOUND if g.kind == "flagged" else g.page or "")
    counts = {key: sum(key in r for r in reached.values()) for key in sessions} | {"all": len(rules)}
    on_page: dict[str, list[dict[str, Any]]] = {}
    for r in rules:
        if _shown(r, reached[r.ref], scope, who, q, cmd):
            cls, label = mark(r.provenance)
            on_page.setdefault(r.page, []).append({"item": r, "pv": cls, "state": label, "size": item_size(InjectItem(
                ref=r.ref, type="rule", title=r.title, body=r.body, verified_at=r.verified_at))})
    groups_out = []
    for ref in [n.ref for n in pages if n.ref in on_page] + [ref for ref in on_page if ref not in names]:
        rows = on_page[ref]
        keys = set().union(*(reached[row["item"].ref] for row in rows))
        groups_out.append({"ref": ref, "title": names.get(ref, ref), "rows": rows,
                           "size": sum(row["size"] for row in rows), "every": UNBOUND in keys,
                           "areas": [r for k in keys if k != UNBOUND for r in repos.get(k, [k])]})
    scopes = [("all", "All", counts["all"]), (UNBOUND, "Every session", counts[UNBOUND])] + [
        (key, names.get(key, key), counts[key]) for key in sessions if key != UNBOUND]
    combos = [(key, a, names.get(key, ""), preview(groups, a)) for key, by_aud in sessions.items()
              for a, groups in by_aud.items()]
    chosen = next((pv for key, a, _, pv in combos if key == area and a == ctx["aud"]), combos[0][3])
    return render(request, "rules.html", groups=groups_out, scopes=scopes, combos=combos, pv=chosen,
                  shown=sum(len(g["rows"]) for g in groups_out), total=len(rules), **ctx)


@router.get("/rail")
async def rail(request: Request, here: str = "") -> Response:
    p = await user(request)
    fed = federation(request)
    try:
        found = await fed.map(p, MapRequest(depth=3))
    except Exception as exc:
        return render(request, "rail.html", error=problem(exc), here=here)
    waiting = 0
    for s in fed.stores:
        with suppress(StoreUnavailable, RemoteError):
            waiting += sum(cs.unreviewed for cs in await fed.changesets(p, s.alias, 30))
    return render(request, "rail.html", found=found, here=here, waiting=waiting)
