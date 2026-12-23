from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, model_validator

EntryType = Annotated[
    Literal["general", "gotcha", "decision", "reference", "open_question", "rule", "section", "status", "artifact"],
    # "practice" was the rule type's name before rules got scopes and audiences.
    BeforeValidator(lambda v: "rule" if v == "practice" else v),
]
ENTRY_TYPES: tuple[str, ...] = EntryType.__origin__.__args__  # type: ignore[attr-defined]
NOTE_TYPES = ("general", "gotcha", "decision", "reference", "open_question")
# One claim each, so the duplicate check covers them; sections, status items and artifacts are not facts.
FACT_TYPES = (*NOTE_TYPES, "rule")
PAGE_TYPES = ("section", "status", "rule", "artifact")  # a page's outline reads in this order, then its notes
Audience = Literal["all", "main", "subagent"]
State = Literal["now", "in_flight", "next", "done"]


class SearchRequest(BaseModel):
    concepts: list[str] = Field([], max_length=8)
    pattern: str | None = Field(None, min_length=1, max_length=200)
    regex: bool = False
    stores: list[str] | None = None
    types: list[EntryType] | None = None
    within: str | None = None
    nested: bool = True  # within covers the pages beneath it too; false keeps it to the page itself
    limit: int = Field(12, ge=1, le=50)
    offset: int = Field(0, ge=0, le=10_000)  # for listing: where the next page of entries starts
    drafts: bool = False  # only subagents' drafts, which ordinary searches leave out

    @model_validator(mode="after")
    def _one_way(self) -> SearchRequest:
        if not self.concepts and not self.pattern and not self.within and not self.types:
            raise ValueError("pass concepts, a pattern to grep for, or within and/or types to list entries")
        return self


class GrepHit(BaseModel):
    ref: str
    type: str
    title: str
    node_ref: str
    path: str
    lines: list[tuple[int, str]]


class HitOut(BaseModel):
    store: str
    ref: str
    type: str
    title: str
    verified_at: str
    node_ref: str
    node_title: str
    node_summary: str
    node_path: str
    team: str
    project: str
    matched: list[str]
    features: tuple[int, int, int, int, int]
    provenance: str | None = None


class NodeHitOut(BaseModel):
    store: str
    ref: str
    title: str
    summary: str
    path: str
    team: str
    project: str
    matched: list[str]
    features: tuple[int, int, int, int, int]


class Listed(BaseModel):
    store: str
    ref: str
    type: str
    title: str
    node_ref: str
    node_title: str
    path: str


class SearchResponse(BaseModel):
    hits: list[HitOut]
    nodes: list[NodeHitOut] = []
    grep: list[GrepHit] = []
    mode: Literal["rank", "grep", "list"] = "rank"  # concepts ranked, a pattern's lines, or a listing in page order
    listed: list[Listed] = []
    total: int = 0
    offset: int = 0
    common_only: bool = False
    unreachable: list[str] = []


class GetRequest(BaseModel):
    refs: list[str] = Field(min_length=1, max_length=20)
    history: bool = False
    offset: int = Field(1, ge=1)
    limit: int | None = Field(None, ge=1)


class Brief(BaseModel):
    ref: str
    title: str
    type: str | None = None
    summary: str | None = None
    state: str | None = None
    draft: bool = False


class LinkOut(BaseModel):
    ref: str
    title: str
    reason: str


class Revision(BaseModel):
    rev: int
    title: str
    body: str
    at: str


class Item(BaseModel):
    ref: str
    status: Literal["ok", "archived", "not_found"]
    tombstone: str | None = None
    type: str | None = None
    title: str | None = None
    body: str | None = None
    keywords: list[str] = []
    rev: int | None = None
    inject: bool = False
    meta: dict[str, Any] = {}
    provenance: str | None = None
    lines: int | None = None
    offset: int = 1
    binds: list[str] = []
    verified_at: str | None = None
    node_ref: str | None = None
    path: str | None = None
    summary: str | None = None
    children: list[Brief] = []
    entries: list[Brief] = []
    counts: dict[str, int] = {}
    history: list[Revision] = []
    links: list[LinkOut] = []
    linked_from: list[LinkOut] = []


class GetResponse(BaseModel):
    items: list[Item]
    unreachable: list[str] = []


class MapRequest(BaseModel):
    store: str | None = None
    root: str | None = None
    depth: int = Field(2, ge=1, le=8)
    filter: str | None = None


class MapNode(BaseModel):
    ref: str
    title: str
    summary: str
    entries: int
    inject: bool = False
    binds: list[str] = []
    children: list[MapNode] = []


class MapProject(BaseModel):
    ref: str
    team: str
    name: str
    role: str
    nodes: list[MapNode] = []


class MapStore(BaseModel):
    store: str
    user: str
    projects: list[MapProject] = []


class MapResponse(BaseModel):
    stores: list[MapStore]
    unreachable: list[str] = []


class LinkIn(BaseModel):
    to: str
    reason: str


class EntryFields(BaseModel):
    type: EntryType | None = None
    title: str | None = None
    body: str | None = None
    keywords: list[str] | None = None
    audience: Audience | None = None
    actions: list[str] | None = Field(None, max_length=8)
    state: State | None = None
    links: list[LinkIn] | None = None
    unlink: list[str] | None = None


class NodeFields(BaseModel):
    slug: str | None = None
    title: str | None = None
    summary: str | None = None
    keywords: list[str] | None = None
    links: list[LinkIn] | None = None
    unlink: list[str] | None = None


WriteOp = Literal["add", "update", "archive", "unarchive", "verify", "move", "create_node", "update_node", "promote"]


class WriteRequest(BaseModel):
    op: WriteOp
    ref: str | None = None
    node: str | None = None
    project: str | None = None
    base_revision: int | None = None
    entry: EntryFields | None = None
    node_fields: NodeFields | None = None
    reason: str | None = None
    distinct_from: list[str] = []
    op_id: str | None = Field(None, max_length=64)


class Duplicate(BaseModel):
    ref: str
    title: str
    score: float


class WriteResponse(BaseModel):
    ok: bool
    ref: str | None = None
    rev: int | None = None
    message: str = ""
    duplicates: list[Duplicate] = []


class AdminRequest(BaseModel):
    op: str
    store: str | None = None
    args: dict[str, Any] = {}


class AdminResponse(BaseModel):
    result: dict[str, Any]


class InjectRequest(BaseModel):
    budget: int = Field(8000, ge=500, le=20000)
    render: bool = True
    remote: str | None = Field(None, max_length=300)
    audience: Literal["main", "subagent"] = "main"
    area_only: bool = False
    # Session and subagent starts run several hooks, each with its own budget: one renders only this part.
    part: int | None = Field(None, ge=0)
    parts: int = Field(1, ge=1, le=16)
    only: list[str] | None = Field(None, max_length=500)  # render just these pages (InjectPage keys)


PageOp = Literal["create", "add_section", "edit", "set_status", "attach"]


class PageRequest(BaseModel):
    op: PageOp
    page: str | None = None
    ref: str | None = None
    title: str | None = None
    summary: str | None = None
    slug: str | None = None
    content: str | None = None
    heading: str | None = None
    body: str | None = None
    after: str | None = None
    old: str | None = None
    new: str | None = None
    base_revision: int | None = None
    text: str | None = None
    state: State | None = None
    name: str | None = None
    path: str | None = None
    url: str | None = None
    mime: str | None = None


class StampRequest(BaseModel):
    refs: list[str] = Field(min_length=1, max_length=50)
    session: str = Field(min_length=1, max_length=64)
    agent: str | None = Field(None, max_length=64)


class SessionOp(BaseModel):
    session: str = Field("", max_length=64)
    refs: list[str] = []  # to review changes that came without a session
    store: str | None = None


class Rule(BaseModel):
    ref: str
    title: str
    body: str
    page: str
    audience: str
    actions: list[str]
    provenance: str
    verified_at: str


class Draft(BaseModel):
    ref: str
    type: str
    title: str
    page: str


class InjectItem(BaseModel):
    ref: str
    type: str
    title: str
    body: str
    verified_at: str
    page: str | None = None
    actions: list[str] = []


class InjectGroup(BaseModel):
    label: str
    kind: Literal["flagged", "areas", "area"] = "flagged"
    page: str | None = None  # the flagged page or bound area it comes from
    items: list[InjectItem]


class InjectPage(BaseModel):
    key: str
    label: str
    digest: str  # changes with the page's standing instructions only, not with status lines or verified dates


class InjectResponse(BaseModel):
    text: str = ""
    groups: list[InjectGroup] = []
    pages: list[InjectPage] = []
    actions: list[InjectItem] = []


class BootstrapRequest(BaseModel):
    token: str
    email: str
    name: str


class ErrorBody(BaseModel):
    code: str
    message: str
    duplicates: list[Duplicate] = []


class Change(BaseModel):
    seq: int
    ref: str
    op: str
    by: str
    at: str
    summary: str
    session: str | None = None
    agent: str | None = None


class ChangesetOut(BaseModel):
    session: str | None
    agents: list[str]
    by: str
    first: str
    last: str
    changes: list[Change]
    unreviewed: int


class Archived(BaseModel):
    ref: str
    title: str
    reason: str | None
    by: str
    at: str


class GraphNode(BaseModel):
    ref: str
    title: str
    parent: str | None
    entries: int
    inject: bool
    type: str = "page"  # or project, or an entry's type
    draft: bool = False
    at: str = ""


class GraphEdge(BaseModel):
    source: str
    target: str
    count: int
    reasons: list[str]
    kind: Literal["link", "terms"] = "link"  # terms: nobody linked them, but they share words few others use


class Graph(BaseModel):
    nodes: list[GraphNode]
    edges: list[GraphEdge]
