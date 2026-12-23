from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from cairn.core.blobs import FolderBlobs
from cairn.ui.pages import concepts
from cairn.ui.prose import markdown
from tests.conftest import UI


async def api(ui: UI, route: str, token: str = "", **body: Any) -> Any:
    resp = await ui.client.post(f"/api/v1/{route}", headers={"Authorization": f"Bearer {token or ui.api_token}"},
                                json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def node(ui: UI, parent: str, slug: str, title: str, token: str = "") -> str:
    where = {"project" if ":p" in parent else "node": parent}
    fields = {"slug": slug, "title": title, "summary": f"{title} notes"}
    ref: str = (await api(ui, "write", token, op="create_node", node_fields=fields, **where))["ref"]
    return ref


async def add(ui: UI, parent: str, title: str, body: str = "", token: str = "", **entry: Any) -> str:
    fields = {"type": "gotcha", "title": title, "body": body, **entry}
    ref: str = (await api(ui, "write", token, op="add", node=parent, entry=fields))["ref"]
    return ref


async def personal(ui: UI) -> str:
    await ui.login()
    ref: str = (await api(ui, "map"))["stores"][0]["projects"][0]["ref"]
    return ref


async def post(ui: UI, url: str, at: str = "", **data: str) -> Any:
    here = {"HX-Current-URL": f"http://127.0.0.1:6804{at}"} if at else {}
    return await ui.client.post(url, headers=ui.csrf() | here, data=data)


async def test_rail_and_project_page_list_nodes(local_ui: UI) -> None:
    ui = local_ui
    project = await personal(ui)
    empty = (await ui.client.get(f"/ui/r/{project}")).text
    assert "Personal" in empty and "No pages yet" in empty and 'id="new-page"' in empty
    billing = await node(ui, project, "billing", "Billing service")
    stripe = await node(ui, billing, "stripe", "Stripe webhooks")
    await add(ui, stripe, "Stripe webhooks retry for up to 3 days")
    rail = (await ui.client.get(f"/ui/rail?here={stripe}")).text
    assert f'href="/ui/r/{billing}"' in rail and f'class="ti on" href="/ui/r/{stripe}"' in rail and "Personal" in rail
    made = await post(ui, f"/ui/r/{project}/page", title="Auth", summary="Login and SSO", content="## Flow\nRedirect.")
    assert made.status_code == 204 and made.headers["hx-redirect"].startswith("/ui/r/me:n")
    auth = (await ui.client.get(made.headers["hx-redirect"])).text
    assert "Created." in auth and "Login and SSO" in auth and "<h2>Flow" in auth
    assert "create needs title" in (await post(ui, f"/ui/r/{project}/page", title="", summary="")).text
    proj = (await ui.client.get(f"/ui/r/{project}")).text
    assert "Billing service" in proj and "Stripe webhooks" in proj and "Auth" in proj and "See in tree" in proj


async def page(ui: UI, **body: Any) -> str:
    ref: str = (await api(ui, "page", **body))["ref"]
    return ref


async def test_briefing_shows_what_a_session_in_a_bound_area_gets(local_ui: UI) -> None:
    ui = local_ui
    project = await personal(ui)
    general = await node(ui, project, "general", "General")
    await api(ui, "admin", op="flag", args={"ref": general})
    await add(ui, general, "Be concise", type="rule")
    billing = await node(ui, project, "billing", "Billing service")
    summary = ("Stripe webhooks " * 10).strip()
    await api(ui, "write", op="update_node", ref=billing, base_revision=1, node_fields={"summary": summary})
    await api(ui, "admin", op="bind", args={"ref": billing, "remote": "git@github.com:Acme/Billing.git"})
    held: list[str] = []
    for n in range(20):
        held.append((await api(ui, "write", op="add", node=billing, distinct_from=held, entry={
            "type": "rule", "title": f"Billing rule {n} holds", "body": f"Reason {n}. " + "Because. " * 40}))["ref"])
    await add(ui, billing, "Ask before a live payout", type="rule", audience="main")
    await page(ui, op="set_status", page=billing, text="Webhook v2 is on staging")
    await node(ui, billing, "payouts", "Payouts")
    await add(ui, billing, "Refunds settle on Fridays")
    home = (await ui.client.get("/ui")).text
    assert ">You<" not in home and f'<p class="lede">{summary}</p>' in home
    assert f'title="{"Stripe webhooks " * 7}Stripe…"' in (await ui.client.get("/ui/rail")).text  # cut between words
    assert f'class="on" href="?area={billing}&amp;aud=main">Billing service' in home
    assert "Bound to github.com/acme/billing" in home and "Webhook v2 is on staging" in home
    assert "Payouts notes" in home and 'Billing service</a><span class="tag bound">This repo' in home
    assert "Hook 1: me · area: Billing service" in home and "Hook 2: me · General" in home  # biggest first
    assert "sent as titles only" in home and "What was cut" in home
    assert "changes here wait for review" in home and "Added: <a" in home
    sub = (await ui.client.get(f"/ui?area={billing}&aud=subagent")).text
    assert "A subagent here starts with" in sub and "6 KB budget" in sub
    assert ">21 rules<" in home and ">20 rules<" in sub  # the main-only rule isn't sent to subagents
    none = (await ui.client.get("/ui?area=none")).text
    assert "Any other directory" in none and "Sessions outside a bound repo get no status" in none
    assert 'General</a><span class="tag every">Every session' in none


@pytest.mark.parametrize(("body", "html"), [
    ("- **Raw files:** allowed", "<ul><li><strong>Raw files:</strong> allowed</li></ul>"),
    ("Run **`make lint` first**, then **push**.",
     "<p>Run <strong><code>make lint</code> first</strong>, then <strong>push</strong>.</p>"),
    ("Pass `**kwargs` and `**`", "<p>Pass <code>**kwargs</code> and <code>**</code></p>"),
    ("2 ** 3 ** 4 and 2**3**4", "<p>2 ** 3 ** 4 and 2**3**4</p>"),
])
def test_bold_text_is_rendered(body: str, html: str) -> None:
    assert markdown(body) == html


async def test_page_shows_sections_in_order_and_status_by_state(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    runbook = await page(ui, op="create", page=billing, title="Refund runbook", summary="How refunds go out.",
                         content="Refunds take two steps.\n\n## Approve\n- check `ledger`\n- see me:e1\n\n"
                                 "## Pay\n### Then\n<script>alert(1)</script>\n```\na < b\n```")
    status = await page(ui, op="set_status", page=runbook, text="Payouts paused for the audit")
    await add(ui, runbook, "Payouts need two approvals", type="rule")
    html = (await ui.client.get(f"/ui/r/{runbook}")).text
    assert html.index(">Overview<") < html.index(">Approve<") < html.index(">Pay<")
    assert "<li>check <code>ledger</code></li>" in html and '<a class="cite" href="/ui/r/me:e1">me:e1</a>' in html
    assert "<h3>Then</h3>" in html and "&lt;script&gt;" in html and "<script>alert" not in html
    assert "<pre><code>a &lt; b</code></pre>" in html
    assert 'aria-label="Now"' in html and "Payouts paused for the audit" in html
    assert "Payouts need two approvals" in html
    assert (await post(ui, f"/ui/r/{status}/status", state="done")).status_code == 204
    after = (await ui.client.get(f"/ui/r/{runbook}")).text
    assert ">Recently done<" in after and 'aria-label="Now"' not in after
    assert "state must be one of" in (await post(ui, f"/ui/r/{status}/status", state="later")).text
    assert (await post(ui, f"/ui/r/{runbook}/section", heading="Close", body="Mark it paid.")).status_code == 204
    assert "Mark it paid." in (await ui.client.get(f"/ui/r/{runbook}")).text


async def test_review_marks_and_reverts_a_sessions_changes(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    kept = await add(ui, billing, "Payout files are CSV with a BOM")
    drafted = await add(ui, billing, "Disputes close after 120 days")
    await api(ui, "stamp", refs=[kept], session="s1")
    await api(ui, "stamp", refs=[drafted], session="s1", agent="a7")
    feed = (await ui.client.get("/ui/review")).text
    assert "Session s1" in feed and "Main session + 1 subagent" in feed and "Subagent a7" in feed
    assert "2 unreviewed" in feed and "+</span><span>Payout files" not in feed
    done = (await post(ui, "/ui/review/review", session="s1")).text
    assert "Marked 2 entries reviewed." in done and "Unreviewed 0" in done
    added = await add(ui, billing, "Refund webhooks arrive twice")
    touched = await add(ui, billing, "Tax ids are validated nightly")
    await api(ui, "stamp", refs=[added, touched], session="s2")
    await api(ui, "write", op="update", ref=touched, base_revision=1, entry={"body": "Later fix."})
    reverted = (await post(ui, "/ui/review/revert", session="s2")).text
    assert "Reverted 1 change:" in reverted and f'href="/ui/r/{added}"' in reverted and "Left alone" in reverted
    assert f'href="/ui/r/{touched}">{touched}</a>' in reverted
    assert "Session revert:s2" in (await ui.client.get("/ui/review?show=all")).text
    waiting = (await ui.client.get("/ui/review")).text  # the later fix, made without a session
    fields = dict(re.findall(r'type="hidden" name="(s|refs)" value="([^"]*)"', waiting))
    assert touched in fields["refs"].split() and "Revert changeset" not in waiting
    assert "Unreviewed 0" in (await post(ui, "/ui/review/review", **fields)).text


async def test_rules_group_by_page_and_filter_by_audience_and_command(local_ui: UI) -> None:
    ui = local_ui
    project = await personal(ui)
    general = await node(ui, project, "general", "General")
    await api(ui, "admin", op="flag", args={"ref": general})
    await add(ui, general, "Be concise", type="rule")
    billing = await node(ui, project, "billing", "Billing service")
    await api(ui, "admin", op="bind", args={"ref": billing, "remote": "github.com/acme/billing"})
    await add(ui, billing, "Never push to main", type="rule", audience="main", actions=["git push.*main"])
    rules = (await ui.client.get("/ui/rules")).text
    assert '<span class="tag every" title="Every session starts with the page General' in rules
    assert "Sessions in github.com/acme/billing" in rules
    assert "2 of 2 rules shown" in rules and "Main session only" in rules and "Before: <code>git push.*main" in rules
    assert "Main session in Billing service" in rules and "Subagent outside a bound repo" in rules
    assert "1 of 2" in (await ui.client.get("/ui/rules?who=subagent")).text
    fired = (await ui.client.get("/ui/rules?cmd=git+push+origin+main")).text
    assert "Rules on Billing service" in fired and "Rules on General" not in fired
    assert "Rules on General" not in (await ui.client.get(f"/ui/rules?scope={billing}")).text
    preview = (await ui.client.get(f"/ui/rules?area={billing}&aud=main")).text
    assert 'aria-checked="true">\n        <span>Main session in Billing service' in preview


async def test_entry_page_shows_body_links_and_history(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    first = await add(ui, billing, "Stripe webhooks retry for up to 3 days", "Handlers must be <idempotent>.\nAlways.",
                      keywords=["payments"])
    second = await add(ui, billing, "Idempotency keys are stored per event id", f"Because of {first}.",
                       type="decision", links=[{"to": first, "reason": "retries replay the same event"}])
    page = (await ui.client.get(f"/ui/r/{second}")).text
    assert "Idempotency keys are stored per event id" in page and "decision" in page
    assert f'Because of <a href="/ui/r/{first}">{first}</a>.' in page
    assert "Links to" in page and "retries replay the same event" in page
    assert f'href="/ui/r/{billing}">Billing service</a>' in page and "rev 1" in page and "Yes, still true" in page
    back = (await ui.client.get(f"/ui/r/{first}")).text
    assert "&lt;idempotent&gt;.<br>Always." in back and "payments" in back
    assert "Linked from" in back and "Idempotency keys are stored per event id" in back
    hist = (await ui.client.get(f"/ui/r/{first}/history")).text
    assert "rev 1" in hist and "Stripe webhooks retry" in hist
    async with ui.app.state.engine.begin() as conn:
        await conn.execute(text("UPDATE entries SET verified_at = '2026-01-02 00:00:00'"))
    old = (await ui.client.get(f"/ui/r/{first}")).text
    assert "Last checked 2026-01-02" in old and "Agents re-check facts this old" in old
    done = await post(ui, f"/ui/r/{first}/verify", at=f"/ui/r/{first}")
    assert done.headers["hx-redirect"] == f"/ui/r/{first}?done=verified"
    now = (await ui.client.get(done.headers["hx-redirect"])).text
    assert "Marked still true today." in now and "Last checked today." in now and "re-check" not in now


async def test_edit_updates_and_stale_revision_conflicts(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    other = await add(ui, billing, "Invoices are generated nightly by a cron job")
    entry = await add(ui, billing, "Stripe webhooks retry for up to 3 days")
    form = {"base_revision": "1", "type": "reference", "title": "Stripe retries webhooks for 72 hours",
            "body": "Use idempotent handlers.", "keywords": "stripe, payments", "to0": other,
            "reason0": "the cron replays failures", "to1": "", "reason1": ""}
    done = await post(ui, f"/ui/r/{entry}/edit", **form)
    assert done.status_code == 204 and done.headers["hx-redirect"].endswith("done=saved")
    page = (await ui.client.get(f"/ui/r/{entry}")).text
    assert "Stripe retries webhooks for 72 hours" in page and "rev 2" in page and "reference" in page
    assert "the cron replays failures" in page
    stale = await post(ui, f"/ui/r/{entry}/edit", **form)
    assert stale.status_code == 200 and "conflict" in stale.text and "Reload" in stale.text
    dup = await post(ui, f"/ui/r/{billing}/add", type="gotcha", title="Invoices are generated nightly by cron")
    assert "possible duplicates" in dup.text and other in dup.text and 'name="distinct_from"' in dup.text
    again = await post(ui, f"/ui/r/{billing}/add", type="gotcha", title="Invoices are generated nightly by cron",
                       distinct_from=other)
    assert again.status_code == 204 and again.headers["hx-redirect"].startswith("/ui/r/me:e")


async def test_archive_shows_tombstone_then_unarchive(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    entry = await add(ui, billing, "Stripe webhooks retry for up to 3 days", "Handlers must be idempotent.")
    done = await post(ui, f"/ui/r/{entry}/archive", reason="moved to docs", at=f"/ui/r/{entry}")
    gone = (await ui.client.get(done.headers["hx-redirect"])).text
    assert "Archived: it&#39;s out of search" in gone
    assert "archived" in gone and "Unarchive" in gone and "Handlers must be idempotent" not in gone
    assert "Stripe webhooks retry" not in (await ui.client.get(f"/ui/r/{billing}")).text
    assert (await post(ui, f"/ui/r/{entry}/unarchive")).status_code == 204
    assert "Handlers must be idempotent" in (await ui.client.get(f"/ui/r/{entry}")).text
    assert (await post(ui, f"/ui/r/{billing}/archive")).status_code == 204
    inside = (await ui.client.get(f"/ui/r/{entry}")).text
    assert "inside an archived node" in inside and "/unarchive" not in inside
    assert "Unarchive" in (await ui.client.get(f"/ui/r/{billing}")).text
    missing = (await ui.client.get("/ui/r/me:e999")).text
    assert "Not found" in missing and "Unarchive" not in missing


async def test_page_actions_change_the_page(local_ui: UI) -> None:
    ui = local_ui
    project = await personal(ui)
    billing = await node(ui, project, "billing", "Billing service")
    page = (await ui.client.get(f"/ui/r/{billing}")).text
    assert "Billing service notes" in page and f"/ui/graph#{billing}" in page and 'href="#edit-page"' in page
    assert all(a in page for a in ('id="add-entry"', 'id="new-page"', 'id="edit-page"', "Archive",
                                   "Send to every session"))
    added = await post(ui, f"/ui/r/{billing}/add", type="rule", title="Run stripe listen locally", body="",
                       audience="main", actions="stripe listen\nstripe trigger")
    entry = added.headers["hx-redirect"].split("?")[0].removeprefix("/ui/r/")
    rule = (await ui.client.get(added.headers["hx-redirect"])).text
    assert "Added." in rule and "Main session only" in rule and "Before: <code>stripe trigger</code>" in rule
    edited = await post(ui, f"/ui/r/{entry}/edit", base_revision="1", type="rule", title="Run stripe listen locally",
                        audience="subagent", actions="")
    assert edited.status_code == 204
    rule = (await ui.client.get(f"/ui/r/{entry}")).text
    assert "Subagents only" in rule and "Before:" not in rule
    status = await post(ui, f"/ui/r/{billing}/add", type="status", title="Webhook v2 is on staging", state="next")
    assert ">Next<" in (await ui.client.get(status.headers["hx-redirect"])).text
    section = await post(ui, f"/ui/r/{billing}/add", type="section", title="Retries", body="- three tries")
    assert "<li>three tries</li>" in (await ui.client.get(section.headers["hx-redirect"])).text
    child = await post(ui, f"/ui/r/{billing}/page", title="Stripe", summary="Webhooks")
    stripe = child.headers["hx-redirect"].split("?")[0].removeprefix("/ui/r/")
    edited = await post(ui, f"/ui/r/{billing}/update-node", base_revision="1", title="Billing", summary="Invoices",
                        keywords="", to0=stripe, reason0="billing calls stripe")
    assert edited.status_code == 204
    moves = (await ui.client.get(f"/ui/r/{entry}/move?project={project}&node={billing}")).text
    assert f'value="{stripe}"' in moves and f'value="{billing}"' not in moves
    assert (await post(ui, f"/ui/r/{entry}/move", node=stripe)).headers["hx-redirect"].endswith("done=moved")
    assert "Run stripe listen locally" in (await ui.client.get(f"/ui/r/{stripe}")).text
    flagged = await post(ui, f"/ui/r/{billing}/flag", at=f"/ui/r/{billing}")
    page = (await ui.client.get(flagged.headers["hx-redirect"])).text
    assert "Every session now gets this." in page and '<span class="tag every"' in page
    assert "Stop sending to every session" in page and "billing calls stripe" in page and "Invoices" in page
    assert '<span class="tag every"' not in (await ui.client.get(f"/ui/r/{stripe}")).text  # a flag covers its own page
    assert (await post(ui, f"/ui/r/{billing}/unflag")).status_code == 204
    assert "Stop sending" not in (await ui.client.get(f"/ui/r/{billing}")).text
    bound = await post(ui, f"/ui/r/{billing}/bind", remote="git@github.com:Acme/Billing.git", at=f"/ui/r/{billing}")
    page = (await ui.client.get(bound.headers["hx-redirect"])).text
    assert "Bound: sessions in that repo" in page and "Bound to github.com/acme/billing" in page
    assert 'class="bd tag bound"' in (await ui.client.get("/ui/rail")).text
    assert (await post(ui, f"/ui/r/{billing}/unbind", remote="github.com/acme/billing")).status_code == 204
    assert "Bound to" not in (await ui.client.get(f"/ui/r/{billing}")).text
    unknown = await post(ui, f"/ui/r/{billing}/explode")
    assert "unknown action" in unknown.text


async def test_drafts_promote_and_projects_are_created(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    draft = await add(ui, billing, "Payout files are CSV with a BOM")
    await api(ui, "stamp", refs=[draft], session="s1", agent="a7")
    assert "A subagent added this as a draft" in (await ui.client.get(f"/ui/r/{draft}")).text
    done = await post(ui, f"/ui/r/{draft}/promote", at=f"/ui/r/{draft}")
    page = (await ui.client.get(done.headers["hx-redirect"])).text
    assert "Promoted" in page and "as a draft" not in page
    form = (await ui.client.get("/ui/projects/new")).text
    assert 'value="me/me"' in form
    made = await ui.client.post("/ui/projects/new", data={"csrf": ui.csrf()["X-CSRF"], "name": "Side work",
                                                           "team": "me/me"})
    assert made.status_code == 303 and made.headers["location"].endswith("?done=created")
    assert "Side work" in (await ui.client.get("/ui/rail")).text


async def test_search_finds_by_concepts_and_greps(local_ui: UI) -> None:
    ui = local_ui
    project = await personal(ui)
    billing = await node(ui, project, "billing", "Billing service")
    auth = await node(ui, project, "auth", "Auth")
    stripe = await add(ui, billing, "Stripe webhooks retry for up to 3 days", "Use a <b>dedupe</b> key.")
    await add(ui, billing, "Invoice emails retry with backoff", type="rule")
    await add(ui, auth, "Login retry is rate limited per address")
    page = (await ui.client.get("/ui/search?q=retry")).text
    assert page.count('class="res') == 3 and "Billing service" in page and "Auth" in page
    assert "<mark>retry</mark>" in page and "matched: retry (title/keywords)" in page and 'value="retry"' in page
    assert ">rule<span class=\"fc\">1<" in page
    assert "Use a &lt;b&gt;dedupe&lt;/b&gt; key." in (await ui.client.get(f"/ui/search?q=retry&sel={stripe}")).text
    typed = (await ui.client.get("/ui/search?q=retry&types=rule")).text
    assert "Invoice emails" in typed and "Login retry" not in typed
    assert "No matches" in (await ui.client.get("/ui/search?q=kubernetes")).text
    assert "Commas separate" in (await ui.client.get("/ui/search")).text
    grep = (await ui.client.get("/ui/search?q=dedupe&mode=grep")).text
    assert "Stripe webhooks retry" in grep and "1: Use a &lt;b&gt;<mark>dedupe</mark>&lt;/b&gt; key." in grep
    regex = (await ui.client.get("/ui/search?q=retr(y|ies).*days&mode=grep&regex=1")).text
    assert "Stripe webhooks" in regex and "Invoice emails" not in regex
    assert "valid regular expression" in (await ui.client.get("/ui/search?q=(&mode=grep&regex=1")).text
    assert "backtrack without end" in (await ui.client.get("/ui/search?q=(a%2B)%2B$&mode=grep&regex=1")).text
    assert concepts("stripe webhook") == ["stripe", "webhook"]
    assert concepts("stripe | webhook, retry|backoff ,") == ["stripe|webhook", "retry|backoff"]


async def _team(ui: UI) -> tuple[str, str, str]:
    await api(ui, "admin", op="create_team", args={"slug": "eng", "name": "Engineering"})
    project = (await api(ui, "admin", op="create_project", args={"team": "eng", "slug": "platform",
                                                                  "name": "Platform"}))["result"]["project"]
    billing = await node(ui, project, "billing", "Billing service")
    return project, billing, await add(ui, billing, "Stripe webhooks retry for up to 3 days", "Be idempotent.")


async def _login_as(ui: UI, email: str, project: str | None = None, role: str = "read") -> None:
    key = (await api(ui, "admin", op="create_user", args={"email": email}))["result"]["api_key"]
    await api(ui, "admin", op="set_team_member", args={"team": "eng", "email": email, "role": "member"})
    if project:
        await api(ui, "admin", op="set_project_member", args={"project": project, "email": email, "role": role})
    ui.api_token = key
    await ui.login()


async def test_member_without_projects_sees_nothing(hosted_ui: UI) -> None:
    ui = hosted_ui
    project, billing, entry = await _team(ui)
    await _login_as(ui, "otto@acme.dev")
    rail = (await ui.client.get("/ui/rail")).text
    assert "No projects visible" in rail and "Platform" not in rail
    for ref in (project, billing, entry):
        assert "Not found" in (await ui.client.get(f"/ui/r/{ref}")).text
    assert "No matches" in (await ui.client.get("/ui/search?q=stripe")).text


async def test_reader_writes_show_read_only(hosted_ui: UI) -> None:
    ui = hosted_ui
    project, billing, entry = await _team(ui)
    await _login_as(ui, "rita@acme.dev", project)
    page = (await ui.client.get(f"/ui/r/{entry}")).text
    assert "Be idempotent." in page and "hx-post" not in page
    assert 'id="new-page"' not in (await ui.client.get(f"/ui/r/{project}")).text
    edit = await post(ui, f"/ui/r/{entry}/edit", base_revision="1", type="gotcha", title="Changed", body="")
    assert edit.status_code == 200 and "read-only access" in edit.text
    assert "read-only access" in (await post(ui, f"/ui/r/{billing}/add", type="gotcha", title="New fact")).text


async def test_artifacts_show_their_text_and_download_only_for_readers(hosted_ui: UI, tmp_path: Path) -> None:
    ui = hosted_ui
    ui.app.state.federation.stores[0].blobs = FolderBlobs(tmp_path / "blobs")
    project, billing, _ = await _team(ui)
    (tmp_path / "report.html").write_text("<p>Refunds: 41 failed</p><script>alert(1)</script>")
    report = await page(ui, op="attach", page=billing, path=str(tmp_path / "report.html"))
    await ui.login()
    view = (await ui.client.get(f"/ui/r/{report}")).text
    assert "Refunds: 41 failed" in view and "alert" not in view and f'href="/ui/r/{report}/file"' in view
    got = await ui.client.get(f"/ui/r/{report}/file")
    assert got.status_code == 200 and got.content.startswith(b"<p>Refunds")
    assert got.headers["content-disposition"].startswith("attachment")
    assert got.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert (await ui.client.get(f"/ui/r/{billing}/file")).status_code == 404
    await _login_as(ui, "otto@acme.dev")
    assert (await ui.client.get(f"/ui/r/{report}/file")).status_code == 404


async def test_posts_without_csrf_are_refused(hosted_ui: UI) -> None:
    ui = hosted_ui
    _, _, entry = await _team(ui)
    await ui.login()
    stale = await ui.client.post(f"/ui/r/{entry}/archive", data={"reason": "x"}, headers={"HX-Request": "true"})
    assert stale.status_code == 204 and stale.headers["hx-refresh"] == "true"  # a stale page reloads
    assert "Be idempotent." in (await ui.client.get(f"/ui/r/{entry}")).text  # nothing was archived
    token = ui.csrf()["X-CSRF"]
    assert (await ui.client.post(f"/ui/r/{entry}/verify", data={"csrf": token})).status_code == 204


async def test_edit_keeps_links_the_page_cannot_show(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    target = await add(ui, billing, "Invoices are generated nightly by a cron job")
    entry = await add(ui, billing, "Stripe webhooks retry for up to 3 days",
                      links=[{"to": target, "reason": "the cron replays failures"}])
    await api(ui, "write", op="archive", ref=target)
    assert 'name="was0"' not in (await ui.client.get(f"/ui/r/{entry}")).text
    form = {"base_revision": "1", "type": "gotcha", "title": "Stripe retries webhooks for 72 hours", "body": "",
            "keywords": "", "to0": "", "reason0": "", "to1": "", "reason1": ""}
    assert (await post(ui, f"/ui/r/{entry}/edit", **form)).status_code == 204
    await api(ui, "write", op="unarchive", ref=target)
    page = (await ui.client.get(f"/ui/r/{entry}")).text
    assert "Stripe retries webhooks for 72 hours" in page and "the cron replays failures" in page
    assert f'name="was0" value="{target}"' in page
    shown = {"was0": target}
    assert (await post(ui, f"/ui/r/{entry}/edit", **form | shown | {"base_revision": "2"})).status_code == 204
    assert "the cron replays failures" not in (await ui.client.get(f"/ui/r/{entry}")).text


async def test_untrusted_text_is_escaped(local_ui: UI) -> None:
    ui = local_ui
    await ui.login()
    evil = '<img src=x onerror=alert(1)>"'
    project = (await api(ui, "admin", op="create_project",
                         args={"team": "me", "slug": "x", "name": evil}))["result"]["project"]
    billing = await node(ui, project, "billing", evil)
    entry = await add(ui, billing, f"Webhooks retry {evil}", f"Body {evil}")
    await add(ui, billing, "Invoices are numbered per account", links=[{"to": entry, "reason": f"why {evil}"}])
    urls = ["/ui", "/ui/rail", "/ui/review?show=all", f"/ui/r/{project}", f"/ui/r/{billing}", f"/ui/r/{entry}",
            f"/ui/r/{entry}/history", "/ui/search?q=retry", "/ui/search?q=retry&mode=grep",
            "/ui/changes", f"/ui/r/{evil}"]
    for url in [*urls, "/ui/archived"]:
        if url == "/ui/archived":
            await api(ui, "write", op="archive", ref=billing, reason=evil)
        text = (await ui.client.get(url)).text
        assert "<img" not in text and "&lt;img" in text, url


async def test_admins_purge_live_and_archived_entries(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    live = await add(ui, billing, "Invoices are generated nightly by a cron job")
    archived = await add(ui, billing, "The old signing key was rotated in March")
    await api(ui, "write", op="archive", ref=archived)
    assert "Purge</button>" in (await ui.client.get(f"/ui/r/{live}")).text
    assert "Purge</button>" in (await ui.client.get(f"/ui/r/{archived}")).text
    done = await post(ui, f"/ui/r/{live}/purge", node=billing)
    assert done.status_code == 204 and done.headers["HX-Redirect"] == f"/ui/r/{billing}?done=purged"
    assert (await post(ui, f"/ui/r/{archived}/purge", node="")).headers["HX-Redirect"] == "/ui?done=purged"
    got = (await api(ui, "get", refs=[live, archived]))["items"]
    assert [i["status"] for i in got] == ["not_found", "not_found"]


async def test_status_counts_what_the_caller_can_read(local_ui: UI) -> None:
    ui = local_ui
    billing = await node(ui, await personal(ui), "billing", "Billing service")
    await add(ui, billing, "Invoices are generated nightly by a cron job")
    body = (await ui.client.get("/api/v1/status", headers={"Authorization": f"Bearer {ui.api_token}"})).json()
    assert body["counts"] == {"entries": 1, "projects": 1} and body["git"] == {"enabled": False}
