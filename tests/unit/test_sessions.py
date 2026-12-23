from __future__ import annotations

from cairn.models import EntryFields, StampRequest
from tests.conftest import Org, outcome


async def stamp(org: Org, session: str, *refs: str, agent: str | None = None) -> int:
    return await org.w.store.stamp(org.admin, StampRequest(refs=list(refs), session=session, agent=agent))


async def test_a_subagents_adds_are_drafts_until_promoted(org: Org) -> None:
    await org.w.admin(org.admin, "flag", ref=org.node)
    rule = await org.w.add(org.admin, org.node, "Refunds go through the ledger service", type="rule")
    assert await stamp(org, "s1", rule, agent="a7") == 1
    [item] = await org.w.get(org.admin, rule)
    injected = {i.ref for g in await org.w.inject(org.admin) for i in g.items}
    assert item.provenance == "draft" and rule not in injected
    await org.w.write(org.admin, "promote", ref=rule)
    assert rule in {i.ref for g in await org.w.inject(org.admin) for i in g.items}
    assert await stamp(org, "s2", rule) == 1  # only the promote: the add keeps its first session


async def test_drafts_stay_out_of_search_until_asked_for(org: Org) -> None:
    note = await org.w.add(org.admin, org.node, "Chargebacks settle on the fifth business day")
    await stamp(org, "s1", note, agent="a7")
    assert await org.w.search(org.admin, "chargebacks") == []
    assert [h.ref for h in await org.w.search(org.admin, "chargebacks", drafts=True)] == [note]
    assert [d.ref for d in await org.w.store.drafts(org.admin, "s1", "a7")] == [note]
    assert await org.w.store.drafts(org.admin, "s1", "other") == []
    other = await org.w.add(org.admin, org.node, "Refunds settle overnight")
    drawn = {n.ref: n.draft for n in (await org.w.store.graph(org.admin, org.project)).nodes}
    assert (drawn[note], drawn[other]) == (True, False)


async def test_changesets_group_by_session_and_review_clears_them(org: Org) -> None:
    a = await org.w.add(org.admin, org.node, "Payout files are CSV with a BOM")
    b = await org.w.add(org.admin, org.node, "Disputes close after 120 days")
    await stamp(org, "s1", a, b, agent="a7")
    [latest, *_] = await org.w.store.changesets(org.admin, 30)
    assert (latest.session, latest.agents, latest.unreviewed) == ("s1", ["a7"], 2)
    assert {c.ref for c in latest.changes} == {a, b}
    assert (await org.w.store.session_op(org.admin, "review", "s1")) == {"reviewed": 2}
    [latest, *_] = await org.w.store.changesets(org.admin, 30)
    assert latest.unreviewed == 0


async def test_review_and_revert_reach_only_the_callers_own_changes(org: Org) -> None:
    mine = await org.w.add(org.admin, org.node, "Payout files are CSV with a BOM")
    theirs = await org.w.add(org.writer, org.node, "Disputes close after 120 days")
    await stamp(org, "s1", mine)
    await org.w.store.stamp(org.writer, StampRequest(refs=[theirs], session="s1"))  # the same label, another writer
    assert await org.w.store.session_op(org.admin, "review", "s1") == {"reviewed": 1}
    assert (await org.w.store.session_op(org.admin, "revert", "s1"))["reverted"] == [mine]
    [still] = await org.w.get(org.reader, theirs)
    assert (still.status, still.provenance) == ("ok", "unreviewed")
    unstamped = await org.w.add(org.admin, org.node, "Tax ids are validated nightly")
    not_mine = await org.w.add(org.writer, org.node, "Refund webhooks arrive twice")
    assert await org.w.store.session_op(org.admin, "review", "", [unstamped, not_mine]) == {"reviewed": 1}


async def test_revert_undoes_a_session_unless_something_later_touched_it(org: Org) -> None:
    kept = await org.w.add(org.admin, org.node, "Invoices are numbered per account", body="Per account.")
    await stamp(org, "s0", kept)
    added = await org.w.add(org.admin, org.node, "Refund webhooks arrive twice")
    await org.w.write(org.admin, "update", ref=kept, base_revision=1, entry=EntryFields(body="Globally."))
    touched = await org.w.add(org.admin, org.node, "Tax ids are validated nightly")
    await stamp(org, "s1", added, kept, touched)
    await org.w.write(org.admin, "update", ref=touched, base_revision=1, entry=EntryFields(body="Later fix."))
    result = await org.w.store.session_op(org.admin, "revert", "s1")
    assert result == {"reverted": [added, kept], "conflicts": [touched]}
    [gone, back] = await org.w.get(org.admin, added, kept)
    assert gone.status == "archived" and back.body == "Per account." and back.rev == 3
    assert await outcome(org.w.store.session_op(org.admin, "revert", "nope")) == "not_found"


async def test_revert_brings_back_an_entry_the_session_changed_then_archived(org: Org) -> None:
    fact = await org.w.add(org.admin, org.node, "Payout files are CSV with a BOM")
    await stamp(org, "s0", fact)
    await org.w.write(org.admin, "update", ref=fact, base_revision=1, entry=EntryFields(title="Payout files are TSV"))
    await org.w.write(org.admin, "archive", ref=fact, reason="wrong")
    await stamp(org, "s1", fact)
    assert (await org.w.store.session_op(org.admin, "revert", "s1"))["reverted"] == [fact]
    [back] = await org.w.get(org.reader, fact)
    assert (back.status, back.title) == ("ok", "Payout files are CSV with a BOM")


async def test_revert_restores_a_rules_meta_exactly(org: Org) -> None:
    rule = await org.w.add(org.admin, org.node, "Dry-run payouts first", type="rule")
    await stamp(org, "s0", rule)
    await org.w.write(org.admin, "update", ref=rule, base_revision=1,
                      entry=EntryFields(actions=[r"\bpayout run\b"], audience="main"))
    await stamp(org, "s1", rule)
    await org.w.store.session_op(org.admin, "revert", "s1")
    [back] = await org.w.get(org.admin, rule)
    assert not back.meta
