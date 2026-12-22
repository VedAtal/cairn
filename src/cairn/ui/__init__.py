from fastapi import APIRouter

from . import admin, base, brief, graph, pages, review

router = APIRouter()
for module in (base, brief, pages, review, admin, graph):
    router.include_router(module.router)
