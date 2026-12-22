from __future__ import annotations

import pytest

from cairn.models import EntryFields, PageRequest, SearchRequest
from tests.conftest import Org


@pytest.mark.parametrize(("query", "title"), [("apns", "APNs tokens rotate after a restore"),
                                              ("ios", "iOS widgets refresh every 15 minutes")])
async def test_lowercase_query_finds_mixed_case_word(org: Org, query: str, title: str) -> None:
    ref = await org.w.add(org.writer, org.node, title)
    assert [h.ref for h in await org.w.search(org.reader, query)] == [ref]


async def test_listing_without_terms_pages_through_a_page_its_subtree_or_a_kind(org: Org) -> None:
    w = org.w
    child = await w.node(org.writer, org.node, "webhooks", "Webhooks")
    gotchas = [await w.add(org.writer, org.node, title) for title in (
        "Invoices finalize an hour after creation", "Proration rounds down to the cent",
        "Disputes close after 120 days")]
    rule = await w.add(org.writer, org.node, "Refunds need two approvals", type="rule")
    below = await w.add(org.writer, child, "Webhook secrets rotate every 90 days")

    async def listed(**kw: object) -> tuple[list[str], int]:
        res = await w.store.search(org.reader, SearchRequest(**kw))  # type: ignore[arg-type]
        assert res.mode == "list"
        return [e.ref for e in res.listed], res.total

    assert await listed(within=org.node, nested=False) == ([rule, *gotchas], 4)  # rules before notes, as outlined
    assert await listed(within=org.node) == ([rule, *gotchas, below], 5)
    assert await listed(types=["rule"]) == ([rule], 1)
    assert await listed(within=org.node, types=["general"], limit=2, offset=2) == ([gotchas[2], below], 4)
    with pytest.raises(ValueError, match="within and/or types"):
        SearchRequest()

    # nested=false keeps every kind of search to the page itself
    ranked = await w.store.search(org.reader, SearchRequest(concepts=["webhook|invoice"], within=org.node,
                                                             nested=False))
    assert [h.ref for h in ranked.hits] == [gotchas[0]]
    grepped = await w.store.search(org.reader, SearchRequest(pattern="e", within=org.node, nested=False, limit=50))
    assert below not in [g.ref for g in grepped.grep] and gotchas[0] in [g.ref for g in grepped.grep]


async def test_sections_list_in_page_order_however_they_were_added(org: Org) -> None:
    def section(title: str) -> EntryFields:
        return EntryFields(type="section", title=title, body=f"How to {title.lower()}.")

    first = (await org.w.write(org.writer, "add", node=org.node, entry=section("Prepare the refund"))).ref
    last = (await org.w.write(org.writer, "add", node=org.node, entry=section("Send the refund"))).ref
    middle = (await org.w.store.page(org.writer, PageRequest(op="add_section", page=org.node, heading="Approve it",
                                                             body="Two approvals.", after=first))).ref
    res = await org.w.store.search(org.reader, SearchRequest(within=org.node, types=["section"]))
    assert [e.ref for e in res.listed] == [first, middle, last]
    [outline] = await org.w.get(org.reader, org.node)
    assert [e.ref for e in outline.entries] == [first, middle, last]
