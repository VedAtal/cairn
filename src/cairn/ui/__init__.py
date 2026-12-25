from fastapi import APIRouter

from . import admin, base, brief, connect, graph, pages, review

router = APIRouter()
for module in (base, connect, brief, pages, review, admin, graph):
    router.include_router(module.router)
