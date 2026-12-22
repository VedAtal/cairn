from __future__ import annotations

import hashlib
import hmac
import json
import threading
from collections.abc import Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from cairn.cli import config, hooks
from cairn.core import accounts, maintenance
from cairn.core.access import Principal
from cairn.core.store import RemoteStore, SqlStore
from cairn.core.write import now
from cairn.db.schema import audit_log, change_log, credentials, entry_revisions, links, meta, term_df, vocab, write_ops
from cairn.models import EntryFields, LinkIn, WriteRequest
from tests.conftest import UI, Org, outcome


async def test_quota_and_idempotent_retries(org: Org) -> None:
    w = org.w
    store = SqlStore(w.store.engine, w.store.alias, quota=3)
    request = WriteRequest(op="add", node=org.node, op_id="op-1",
                           entry=EntryFields(type="gotcha", title="Refunds take ten days to settle"))
    first = await store.write(org.writer, request)
    assert (await store.write(org.writer, request)).ref == first.ref  # replayed, not written twice
    async with w.store.engine.connect() as conn:
        assert (await conn.execute(select(func.count()).select_from(change_log).where(
            change_log.c.by == org.writer.user_id))).scalar_one() == 1
    await store.write(org.writer, WriteRequest(op="verify", ref=first.ref))
    for title in ("Invoices are numbered per account", "Payouts batch at midnight UTC"):
        await store.write(org.writer, WriteRequest(op="add", node=org.node, entry=EntryFields(
            type="general", title=title)))
    assert await outcome(store.write(org.writer, WriteRequest(op="add", node=org.node, entry=EntryFields(
        type="general", title="Disputes freeze the payout")))) == "quota"
    assert await outcome(w.store.write(org.writer, WriteRequest(op="add", node=org.node, entry=EntryFields(
        type="general", title="Disputes freeze the payout")))) == "ok"  # local stores have no quota


async def test_remote_writes_retry_with_the_same_op_id() -> None:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["op_id"])
        if len(seen) == 1:
            raise httpx.ConnectError("reset")
        return httpx.Response(200, json={"ok": True, "ref": "acme:e1"})

    store = RemoteStore("http://remote", "k", "acme")
    store.client = httpx.AsyncClient(base_url="http://remote/api/v1", transport=httpx.MockTransport(handle))
    assert (await store.write(Principal(1), WriteRequest(op="verify", ref="acme:e1"))).ref == "acme:e1"
    assert len(seen) == 2 and seen[0] == seen[1] and len(seen[0]) == 32
    await store.aclose()


async def test_admin_changes_are_audited(org: Org) -> None:
    w = org.w
    await w.admin(w.root, "create_team", slug="ops")
    await w.admin(w.root, "users")
    row = (await w.admin(w.root, "audit"))["audit"][0]
    assert (row["by"], row["op"], row["detail"]) == ("root@acme.dev", "create_team", {"slug": "ops"})
    assert (await w.admin(w.root, "audit", before=row["id"]))["audit"][0]["id"] < row["id"]
    assert await outcome(w.admin(org.admin, "audit")) == "admin_required"
    async with w.store.engine.connect() as conn:
        ops = [r.op for r in await conn.execute(select(audit_log.c.op).order_by(audit_log.c.id))]
    assert ops[:3] == ["create_team", "create_user", "set_team_member"] and "users" not in ops


async def test_purge_removes_every_trace(org: Org) -> None:
    w = org.w
    keep = await w.add(org.writer, org.node, "Payouts batch at midnight UTC")
    gone = (await w.write(org.writer, "add", node=org.node, entry=EntryFields(
        type="gotcha", title="Quokkafoo signing uses a shared key", links=[LinkIn(to=keep, reason="same batch")],
    ))).ref
    assert gone
    await w.write(org.writer, "update", ref=keep, base_revision=1, entry=EntryFields(
        links=[LinkIn(to=gone, reason="shares the key")]))
    assert await outcome(w.admin(org.writer, "purge_entry", ref=gone)) == "admin_required"
    await w.admin(org.admin, "purge_entry", ref=gone)
    entry_id = int(gone.split(":e")[1])
    assert (await w.get(org.reader, gone))[0].status == "not_found"
    assert await w.search(org.reader, "quokkafoo") == []
    async with w.store.engine.connect() as conn:
        assert (await conn.execute(select(entry_revisions).where(entry_revisions.c.entry_id == entry_id))).first() \
            is None
        assert (await conn.execute(select(links))).all() == []
        assert (await conn.execute(select(term_df).where(term_df.c.term == "quokkafoo"))).first() is None
        assert (await conn.execute(select(vocab).where(vocab.c.term == "quokkafoo"))).first() is None
        summaries = [r.summary for r in await conn.execute(select(change_log).where(
            change_log.c.ref == f"e{entry_id}"))]
    assert summaries == ["(purged)"] * len(summaries) and len(summaries) == 2


async def test_purge_scrubs_the_log_of_a_project_the_entry_left(org: Org) -> None:
    w = org.w
    target = await w.node(org.admin, await w.project("eng", "ops"), "runbooks", "Runbooks", "On-call runbooks")
    ref = await w.add(org.writer, org.node, "Quokkafoo signing uses a shared key")
    await w.admin(org.admin, "move", ref=ref, node=target)
    await w.admin(org.admin, "purge_entry", ref=ref)
    async with w.store.engine.connect() as conn:
        rows = (await conn.execute(select(change_log.c.project_id, change_log.c.summary).where(
            change_log.c.ref == ref.split(":")[1]))).all()
    assert len({r.project_id for r in rows}) == 2 and all(r.summary == "(purged)" for r in rows)


async def test_purge_drops_words_only_an_earlier_revision_used(org: Org) -> None:
    w = org.w
    ref = await w.add(org.writer, org.node, "Zebrafoo tokens rotate weekly")
    await w.write(org.writer, "update", ref=ref, base_revision=1, entry=EntryFields(title="Tokens rotate weekly"))
    await w.admin(org.admin, "purge_entry", ref=ref)
    async with w.store.engine.connect() as conn:
        assert (await conn.execute(select(term_df).where(term_df.c.term == "zebrafoo"))).first() is None
        assert (await conn.execute(select(vocab).where(vocab.c.term == "zebrafoo"))).first() is None


async def test_maintenance_runs_once_an_hour_and_prunes(org: Org) -> None:
    engine = org.w.store.engine
    async with engine.begin() as conn:
        await accounts.ui_ticket(conn, org.writer)
        await conn.execute(write_ops.insert().values(user_id=org.writer.user_id, op_id="old",
                                                     at=now() - timedelta(days=2), result={}))
        await conn.execute(update(credentials).where(credentials.c.kind == "ui_ticket")
                           .values(expires_at=now() - timedelta(seconds=1)))
        assert await maintenance.claim(conn)
        await maintenance.prune(conn)
        assert not await maintenance.claim(conn)
        assert (await conn.execute(select(credentials).where(credentials.c.kind == "ui_ticket"))).first() is None
        assert (await conn.execute(select(write_ops))).first() is None
        assert (await conn.execute(select(credentials).where(credentials.c.kind == "api_key"))).first()
        await conn.execute(update(meta).where(meta.c.key == "prune_due").values(value="2000-01-01T00:00:00+00:00"))
        assert await maintenance.claim(conn)


async def test_logins_are_throttled_per_account(hosted_ui: UI) -> None:
    ui = hosted_ui
    for _ in range(accounts.LOGIN_LIMIT):
        bad = await ui.client.post("/ui/login", data={"email": "Root@acme.dev", "password": "wrong password"})
        assert bad.status_code == 401
    blocked = await ui.client.post("/ui/login", data={"email": "root@acme.dev", "password": "wrong password"})
    assert blocked.status_code == 429 and "too many failed logins" in blocked.text
    assert (await ui.client.post("/ui/login", data={"email": "other@acme.dev", "password": "x"})).status_code == 401
    accounts._failures.clear()


async def test_hello_proves_the_local_token(local_ui: UI) -> None:
    body = (await local_ui.client.get("/api/v1/hello?nonce=abc")).json()
    assert body["proof"] == hmac.new(local_ui.api_token.encode(), b"abc", "sha256").hexdigest()
    assert "proof" not in (await local_ui.client.get("/api/v1/hello")).json()


@pytest.fixture
def squatter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[int, dict[str, str]]]:
    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    config.write_private(tmp_path / "run" / "token", "the-token")
    answer: dict[str, str] = {"key": "wrong"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            nonce = self.path.split("nonce=")[1]
            proof = answer.get("proof") or hmac.new(answer["key"].encode(), nonce.encode(), "sha256").hexdigest()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"proof": proof}).encode())

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], answer
    server.shutdown()


def test_clients_send_the_token_only_to_a_proven_server(squatter: tuple[int, dict[str, str]]) -> None:
    port, answer = squatter
    with pytest.raises(config.CliError, match="not sending the token"):
        config.proven_token(port)
    answer["proof"] = "é"
    with pytest.raises(config.CliError, match="not sending the token"):
        config.proven_token(port)
    del answer["proof"]
    answer["key"] = "the-token"
    assert config.proven_token(port) == "the-token"


def test_sessions_remember_the_context_they_were_given(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    s1, s2 = hooks._marker({"session_id": "s1"}), hooks._marker({"session_id": "s2"})
    assert s1 and s2 and hooks._marker({}) is None
    assert s1 == tmp_path / "cache" / f"session-{hashlib.sha256(b's1').hexdigest()[:32]}"
    code = {"key": "flagged me:n2", "label": "me · Code", "digest": "a"}
    first = [code, {"key": "flagged me:n9", "label": "me · Ops", "digest": "b"}]
    config.write_private(s1, "4f2a")  # a record from before pages had digests of their own: as if none
    changed, gone, now = hooks._pages_changed(s1, first)
    assert (changed, gone) == (["flagged me:n2", "flagged me:n9"], [])
    config.write_private(s1, json.dumps(now))
    assert hooks._pages_changed(s1, first)[:2] == ([], [])
    assert hooks._pages_changed(s1, [code | {"digest": "c"}])[:2] == (["flagged me:n2"], ["me · Ops"])
    assert hooks._pages_changed(s2, first)[0] == ["flagged me:n2", "flagged me:n9"]  # each session its own record


def test_prompt_hook_stays_silent_without_a_session_or_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    assert hooks.run(8000, {"hook_event_name": "UserPromptSubmit"}) == {}
    assert hooks.run(8000, {"hook_event_name": "UserPromptSubmit", "session_id": "s1"}) == {}


def test_a_subagents_drafts_reach_the_main_session_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    marker = hooks._marker({"session_id": "s1"})
    assert marker
    config.write_private(hooks._pending(marker), "- acme:e9 general on acme:n1: Ledger ids are UUIDv7\n")
    prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "go on"}
    marker.touch()  # a fresh refresh throttle, so the prompt hook stays offline
    assert hooks.run(8000, prompt | {"agent_id": "a2"}) == {}  # a subagent never takes them
    said = hooks.run(8000, prompt)["hookSpecificOutput"]["additionalContext"]
    assert said.startswith(hooks.DRAFTS) and "acme:e9" in said
    assert hooks.run(8000, prompt) == {}


def test_guarded_commands_show_their_rules_once_per_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAIRN_HOME", str(tmp_path))
    marker = hooks._marker({"session_id": "s1"})
    assert marker
    push = {"ref": "acme:e7", "title": "Review before pushing", "body": "", "actions": [r"\bgit push\b"]}
    hooks._cache_actions(marker, "main", [push, {"ref": "acme:e8", "title": "Brief subagents", "body": "",
                                                 "actions": ["git"]}], replace=True)
    hooks._cache_actions(marker, "subagent", [push], replace=True)

    def pre(tool: str, tool_input: dict[str, str], agent: str | None = None) -> dict[str, Any]:
        return hooks.run(8000, {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": tool,
                                "tool_input": tool_input} | ({"agent_id": agent} if agent else {}))

    def bash(command: str, agent: str | None = None) -> str:
        out = pre("Bash", {"command": command}, agent)
        return str(out["hookSpecificOutput"]["additionalContext"]) if out else ""

    first = bash("git push origin main")
    assert "acme:e7: Review before pushing" in first and "acme:e8" in first
    assert bash("git push origin main") == "" and bash("ls") == ""
    assert "acme:e7" in bash("git push", agent="a1") and "acme:e8" not in bash("git status", agent="a1")
