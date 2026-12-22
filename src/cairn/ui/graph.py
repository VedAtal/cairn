from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from ..core.store import EVERYTHING
from ..models import MapRequest
from ..routers.api import federation
from .base import problem, render, user

router = APIRouter(prefix="/ui")


@router.get("/graph")
async def graph_page(request: Request) -> Response:
    p = await user(request)
    try:
        found = await federation(request).map(p, MapRequest(depth=1))
    except Exception as exc:
        return render(request, "graph.html", error=problem(exc))
    return render(request, "graph.html", projects=any(s.projects for s in found.stores), unreachable=found.unreachable)


@router.get("/graph.json")
async def graph_json(request: Request) -> Response:
    p = await user(request)
    return JSONResponse((await federation(request).graph(p, EVERYTHING)).model_dump())
