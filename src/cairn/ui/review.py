from __future__ import annotations

import difflib
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from ..core.access import Principal
from ..models import ChangesetOut, GetRequest, SessionOp
from ..routers.api import federation
from .base import OPS, form, mark, problem, render, user

router = APIRouter(prefix="/ui")


def key(cs: ChangesetOut) -> str:
    return cs.session or f"{cs.by}@{cs.last}"


def day(at: str) -> str:
    today = date.today()
    return {str(today): "Today", str(today - timedelta(days=1)): "Yesterday"}.get(at[:10], at[:10])


def _diff(old: str, new: str) -> list[tuple[str, str]]:
    return [(line[0], line[2:]) for line in difflib.ndiff(old.splitlines(), new.splitlines()) if line[0] in "+- "]


async def _details(request: Request, p: Principal, cs: ChangesetOut) -> list[dict[str, Any]]:
    refs = list(dict.fromkeys(c.ref for c in cs.changes if ":e" in c.ref))[:20]
    found = {i.ref: i for i in (await federation(request).get(p, GetRequest(refs=refs, history=True))).items
             if i.status == "ok"} if refs else {}
    out = []
    for c in reversed(cs.changes):
        item = found.get(c.ref)
        lines: list[tuple[str, str]] = []
        if item and c.op == "add" and item.body:
            lines = [("+", line) for line in item.body.splitlines()]
        elif item and c.op == "update" and len(item.history) > 1:
            lines = _diff(item.history[1].body, item.history[0].body)
        cls, label = mark(item.provenance if item else None)
        out.append({"change": c, "item": item, "label": OPS.get(c.op, c.op), "lines": lines, "pv": cls,
                    "state": label})
    return out


async def _page(request: Request, p: Principal, store: str | None, show: str, s: str,
                notice: dict[str, Any] | None = None) -> Response:
    fed = federation(request)
    store = store or fed.stores[0].alias
    try:
        sets = await fed.changesets(p, store, 30)
    except Exception as exc:
        return render(request, "review.html", error=problem(exc), sets=[], store=store, show=show, notice=notice)
    shown = [cs for cs in sets if show == "all" or cs.unreviewed or key(cs) == s]
    cur = next((cs for cs in shown if key(cs) == s), shown[0] if shown else None)
    at = shown.index(cur) if cur else 0
    waiting = sum(cs.unreviewed for cs in sets)
    return render(request, "review.html", sets=shown, cur=cur, details=await _details(request, p, cur) if cur else [],
                  key=key, day=day, store=store, show=show, notice=notice, waiting=waiting, all_waiting=waiting,
                  next=shown[at + 1] if at + 1 < len(shown) else None, prev=shown[at - 1] if at else None)


@router.get("/review")
async def review_page(request: Request, store: str | None = None, show: str = "unreviewed", s: str = "") -> Response:
    return await _page(request, await user(request), store, show, s)


@router.post("/review/{op}")
async def review_op(request: Request, op: str, store: str | None = None, show: str = "unreviewed") -> Response:
    p = await user(request)
    f = await form(request)
    session, refs = f.get("session", ""), f.get("refs", "").split()
    try:
        if op not in ("review", "revert"):
            raise ValueError(f"unknown action {op!r}")
        result = await federation(request).session_op(p, op, SessionOp(session=session, refs=refs, store=store))
        notice: dict[str, Any] = {"result": result}
    except Exception as exc:
        notice = {"error": str(exc) if isinstance(exc, ValueError) else problem(exc)}
    return await _page(request, p, store, show, session or f.get("s", ""), notice)
