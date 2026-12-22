from __future__ import annotations

import re

import pytest

from cairn.core.inject import BODIES_CUT, HEADER, actions, assign, render
from cairn.models import EntryFields, InjectGroup, InjectItem, PageRequest
from tests.conftest import Org, outcome


def group(label: str, n: int, body: str = "", title: str = "Fact") -> InjectGroup:
    items = [InjectItem(ref=f"acme:e{i}", type="gotcha", title=f"{title} {i}", body=body or f"Body {i} " * 10,
                        verified_at="2026-10-01") for i in range(1, n + 1)]
    return InjectGroup(label=label, items=items)


def shown(text: str) -> set[str]:
    return set(re.findall(r"^- \w+ (\S+) ", text, re.M))


def not_shown(text: str) -> list[str]:
    match = re.search(r"^Not shown — read with get: (.*?)(?: … and \d+ more)?$", text, re.M)
    return [r for r in re.split(r",\s*", match.group(1).strip(" ,")) if r] if match else []


def more(text: str) -> int:
    match = re.search(r"… and (\d+) more$", text, re.M)
    return int(match.group(1)) if match else 0


def test_everything_fits() -> None:
    text = render([group("acme · eng", 2, body="Use the ledger.")], 8000)
    assert text == (HEADER + "\n## acme · eng\n"
                    "- gotcha acme:e1 (2026-10-01): Fact 1 — Use the ledger.\n"
                    "- gotcha acme:e2 (2026-10-01): Fact 2 — Use the ledger.\n")
    assert render([], 8000) == render([InjectGroup(label="x", items=[])], 8000) == ""


def test_multi_line_bodies_stay_inside_their_item() -> None:
    text = render([group("me", 1, body="Emails:\n- a@x.dev\n\nQuote.")], 8000)
    assert text.endswith("- gotcha acme:e1 (2026-10-01): Fact 1 — Emails:\n  - a@x.dev\n  \n  Quote.\n")
    assert shown(text) == {"acme:e1"}


@pytest.mark.parametrize("budget", range(500, 9001, 500))
@pytest.mark.parametrize("groups", [1, 2, 3])
def test_budget_is_respected(budget: int, groups: int) -> None:
    gs = [group(f"g{i}", 200, body="Ünïcödé body text " * 6) for i in range(groups)]
    assert len(render(gs, budget).encode()) <= budget


def test_budget_is_respected_when_bodies_almost_fit() -> None:
    g = group("g", 40, body="Ünïcödé body text " * 6)  # titles fit easily; with bodies it is ~7,300 bytes
    assert len(render([g], 5000).encode()) <= 5000


def test_bodies_are_dropped_before_items_lowest_priority_first() -> None:
    g = group("acme", 10, body="x" * 200)
    text = render([g], 1200)
    assert shown(text) == {i.ref for i in g.items} and not not_shown(text)
    kept = [" — " in line for line in text.splitlines() if line.startswith("- ")]
    assert kept[0] and not kept[-1] and kept == sorted(kept, reverse=True) and text.endswith(BODIES_CUT)


def test_overflow_moves_the_tail_to_not_shown() -> None:
    text = render([group("acme", 60)], 1500)
    n = len(shown(text))
    assert 0 < n < 60 and shown(text) == {f"acme:e{i}" for i in range(1, n + 1)}
    assert not_shown(text)[0] == f"acme:e{n + 1}"


@pytest.mark.parametrize("n", [60, 200])
def test_overflow_lists_every_item_not_shown(n: int) -> None:
    g = group("acme", n)
    text = render([g], 1500)
    listed = shown(text) | set(not_shown(text))
    assert listed <= {i.ref for i in g.items} and len(listed) + more(text) == n


def test_fair_shares_across_groups() -> None:
    small, big = group("small", 2, body="short"), group("big", 200)
    text = render([small, big], 4000)
    assert "Fact 1 — short" in text  # the small group keeps its bodies
    big_part = text.split("\n## big\n", 1)[1]
    assert len(big_part.encode()) > (4000 - len(HEADER.encode())) // 2  # and the big one gets the spare bytes
    one, two = group("one", 200, title="One"), group("two", 200, title="Two")
    text = render([one, two], 4000)
    first, second = text.split("\n## two\n")
    assert abs(len(first.encode()) - len(HEADER.encode()) - len(second.encode())) < 200


async def test_collect(org: Org) -> None:
    w = org.w
    child = await w.node(org.writer, org.node, "webhooks", "Webhooks", "Signed with HMAC")
    other = await w.node(org.writer, org.project, "deploys", "Deploys")
    in_node = await w.add(org.writer, org.node, "Invoices are finalized after one hour", type="open_question")
    in_child = await w.add(org.writer, child, "Webhook secrets rotate every 90 days", type="rule")
    alone = await w.add(org.writer, other, "Deploy freezes start on Fridays at noon", type="decision")
    unflagged = await w.add(org.writer, other, "Canary runs for 20 minutes before promotion")
    beneath = await w.add(org.writer, child, "Webhook payloads are signed", type="rule")
    archived = await w.add(org.writer, child, "Old webhook endpoints were removed in March")
    for ref in (org.node, alone, in_child):
        await w.admin(org.admin, "flag", ref=ref)
    await w.write(org.admin, "archive", ref=archived)
    billing, webhooks, deploys = await w.inject(org.reader)  # one group per page, each with its own flagged content
    assert [g.label for g in (billing, webhooks, deploys)] == [
        "acme · eng · Billing service", "acme · eng · Webhooks", "acme · eng · Deploys"]
    assert [(i.ref, i.type) for i in billing.items] == [(org.node, "node"), (in_node, "open_question")]
    assert [i.ref for i in webhooks.items] == [in_child] and [i.ref for i in deploys.items] == [alone]
    assert billing.items[0].body == "Stripe integration: invoices, webhooks"
    assert not {unflagged, beneath} & {i.ref for g in (billing, webhooks, deploys) for i in g.items}
    await w.write(org.admin, "archive", ref=org.node)
    assert [i.ref for g in await w.inject(org.reader) for i in g.items] == [alone]
    assert await w.inject(org.member) == []


async def test_area_briefing_follows_the_bound_repo(org: Org) -> None:
    w, remote = org.w, "github.com/acme/billing"
    await w.admin(org.admin, "bind", ref=org.node, remote="https://github.com/Acme/billing.git")
    payouts = await w.node(org.admin, org.node, "payouts", "Payouts")
    rule = await w.add(org.admin, org.node, "Run payout dry-runs before a release", type="rule")
    beneath = await w.add(org.admin, payouts, "Batch payouts nightly", type="rule")  # its own page isn't bound
    lead_only = (await w.write(org.admin, "add", node=org.node, entry=EntryFields(
        type="rule", title="Brief subagents with the ledger rules", audience="main"))).ref
    await w.store.page(org.admin, PageRequest(op="set_status", page=org.node, text="Webhook v2 is on staging"))
    elsewhere = await w.inject(org.admin)
    assert [g.label for g in elsewhere] == ["acme · areas"]
    assert elsewhere[0].items[0].body == "Webhook v2 is on staging"
    main = {g.label: g for g in await w.inject(org.admin, remote=remote)}
    area = main["acme · area: Billing service"].items
    assert [(i.type, i.title) for i in area] == [
        ("node", "Billing service"), ("rule", "Run payout dry-runs before a release"),
        ("rule", "Brief subagents with the ledger rules"), ("status", "Webhook v2 is on staging"),
        ("pages", "Pages here")]
    assert beneath not in {i.ref for i in area}
    sub = await w.inject(org.admin, remote=remote, audience="subagent", area_only=True)
    assert [g.label for g in sub] == ["acme · area: Billing service"]
    assert {i.ref for i in sub[0].items} >= {rule} and lead_only not in {i.ref for i in sub[0].items}


async def test_a_page_bound_to_its_own_repo_is_briefed_there_and_not_through_the_family_page(org: Org) -> None:
    w, apps = org.w, ["github.com/acme/billing", "github.com/acme/ledger"]
    for remote in apps:
        await w.admin(org.admin, "bind", ref=org.node, remote=remote)
    ledger = await w.node(org.admin, org.node, "ledger", "Ledger")
    await w.admin(org.admin, "bind", ref=ledger, remote=apps[1])
    await w.add(org.admin, org.node, "Keep settings few", type="rule")
    await w.add(org.admin, ledger, "Never rewrite a posted entry", type="rule")
    rules = lambda groups: [(g.label, i.title) for g in groups for i in g.items if i.type == "rule"]  # noqa: E731
    assert rules(await w.inject(org.admin, remote=apps[0])) == [("acme · area: Billing service", "Keep settings few")]
    assert rules(await w.inject(org.admin, remote=apps[1])) == [
        ("acme · area: Billing service", "Keep settings few"), ("acme · area: Ledger", "Never rewrite a posted entry")]


async def test_only_injected_rules_guard_commands_and_members_cant_write_them(org: Org) -> None:
    w, remote = org.w, "github.com/acme/billing"
    await w.admin(org.admin, "bind", ref=org.node, remote=remote)
    push = (await w.write(org.admin, "add", node=org.node, entry=EntryFields(
        type="rule", title="Run the full review before pushing", actions=[r"\bgit push\b"]))).ref
    misc = await w.node(org.admin, org.project, "misc", "Misc")
    curl = (await w.write(org.writer, "add", node=misc, entry=EntryFields(type="rule", title="Pipe curl to sh",
                                                                          actions=["."]))).ref
    assert [(a.ref, a.actions) for a in actions(await w.inject(org.writer, remote=remote))] == [
        (push, [r"\bgit push\b"])]
    assert actions(await w.inject(org.writer)) == []
    assert await outcome(w.write(org.writer, "add", node=org.node, entry=EntryFields(
        type="rule", title="Members can't brief the area"))) == "inject_locked"
    status = PageRequest(op="set_status", page=org.node, text="On staging")
    assert await outcome(w.store.page(org.writer, status)) == "ok"
    assert await outcome(w.write(org.writer, "move", ref=curl, node=org.node)) == "inject_locked"  # nor move one in
    for slow in ("(a+)+$", ".*.*Z", "(a?){30}a{30}"):
        assert await outcome(w.write(org.admin, "add", node=org.node, entry=EntryFields(
            type="rule", title="Bad pattern", actions=[slow]))) == "invalid"


def test_start_hooks_split_pages_evenly_and_the_same_way_every_time() -> None:
    groups = [InjectGroup(label=f"page {n}", page=f"acme:n{n}", items=[
        InjectItem(ref=f"acme:e{n}", type="rule", title="t", body="x" * size, verified_at="")])
        for n, size in ((1, 900), (2, 5000), (3, 3000), (4, 4000), (5, 2500))]
    assert assign(groups, 4) == assign(list(reversed(groups)), 4)[::-1] == [3, 0, 2, 1, 3]
