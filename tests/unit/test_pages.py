from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from cairn.core.blobs import FolderBlobs
from cairn.core.sessions import expire_status
from cairn.core.store import Federation, RemoteStore
from cairn.core.write import WriteError
from cairn.models import GetRequest, PageRequest, SearchRequest
from tests.conftest import Org, outcome


async def page(org: Org, **fields: object) -> str:
    ref = (await org.w.store.page(org.writer, PageRequest(**fields))).ref  # type: ignore[arg-type]
    assert ref
    return ref


async def test_content_becomes_sections_in_order_read_by_lines(org: Org) -> None:
    runbook = await page(org, op="create", page=org.node, title="Refund runbook", summary="How refunds go out.",
                         content="Refunds take two steps.\n\n## Approve\nline one\nline two\nline three\n\n"
                                 "## Pay\nSend.")
    [outline] = await org.w.get(org.writer, runbook)
    overview, approve, pay = (e.ref for e in outline.entries)
    middle = await page(org, op="add_section", page=runbook, heading="Check the ledger", body="Match the totals.",
                        after=approve)
    [outline] = await org.w.get(org.writer, runbook)
    assert [e.ref for e in outline.entries] == [overview, approve, middle, pay]
    assert [e.title for e in outline.entries] == ["Overview", "Approve", "Check the ledger", "Pay"]
    [part] = (await org.w.store.get(org.writer, GetRequest(refs=[approve], offset=2, limit=1))).items
    assert (part.body, part.lines, part.offset) == ("line two", 3, 2)


async def test_edit_replaces_text_that_matches_exactly_once(org: Org) -> None:
    runbook = await page(org, op="create", page=org.node, title="Payouts", content="## Steps\nretry, then retry again")
    [outline] = await org.w.get(org.writer, runbook)
    steps = outline.entries[0].ref
    for old in ("missing", "retry"):
        assert await outcome(org.w.store.page(org.writer, PageRequest(
            op="edit", ref=steps, old=old, new="x", base_revision=1))) == "no_match"
    done = await org.w.store.page(org.writer, PageRequest(op="edit", ref=steps, old="then retry", new="then page",
                                                          base_revision=1))
    [item] = await org.w.get(org.writer, steps)
    assert done.rev == 2 and item.body == "retry, then page again"


async def test_status_items_change_state_and_expire(org: Org) -> None:
    item = await page(org, op="set_status", page=org.node, text="Webhook v2 is on staging")
    await page(org, op="set_status", ref=item, text="Webhook v2 is on prod", state="done")
    [got] = await org.w.get(org.writer, item)
    assert (got.title, got.meta["state"]) == ("Webhook v2 is on prod", "done")
    async with org.w.store.engine.begin() as conn:
        assert await expire_status(conn, timedelta(days=30)) == 0
        await conn.execute(text("UPDATE entries SET verified_at = '2000-01-01' WHERE type = 'status'"))
    await page(org, op="set_status", ref=item, text="Webhook v2 is on prod", state="done")  # the same: still true
    async with org.w.store.engine.begin() as conn:
        assert await expire_status(conn, timedelta(days=30)) == 0
        assert await expire_status(conn, timedelta(0)) == 1
    [gone] = await org.w.get(org.writer, item)
    assert gone.status == "archived"


async def test_attached_files_are_found_by_their_text(org: Org, tmp_path: Path) -> None:
    org.w.store.blobs = FolderBlobs(tmp_path / "blobs")
    (tmp_path / "report.html").write_text("<html><style>p{}</style><p>Refunds: 41 failed</p><p>ok</p></html>")
    (tmp_path / "rows.csv").write_text("account,status\nacct_17,chargeback\nacct_18,Über refund\n")
    report = await page(org, op="attach", page=org.node, path=str(tmp_path / "report.html"))
    await page(org, op="attach", page=org.node, path=str(tmp_path / "rows.csv"), name="Disputes")
    found = await org.w.store.search(org.writer, SearchRequest(pattern="chargeback"))
    assert [(g.title, g.lines) for g in found.grep] == [("Disputes", [(2, "acct_17,chargeback")])]
    assert (await Federation([org.w.store]).search(org.writer, SearchRequest(pattern="chargeback"))).grep
    assert (await org.w.store.search(org.writer, SearchRequest(pattern="über REFUND"))).grep  # any case, any script
    regex = await org.w.store.search(org.writer, SearchRequest(pattern=r"\d+ failed", regex=True))
    assert [g.ref for g in regex.grep] == [report]
    [item] = await org.w.get(org.writer, report)
    assert "Refunds: 41 failed" in item.body and "p{}" not in item.body and Path(item.meta["file"]).exists()
    (tmp_path / "report.html").write_text("<p>Refunds: 3 failed</p>")
    again = await org.w.store.page(org.writer, PageRequest(op="attach", page=org.node,
                                                           path=str(tmp_path / "report.html")))
    assert (again.ref, again.rev) == (report, 2)


async def test_attach_never_reads_hidden_or_key_files(org: Org, tmp_path: Path) -> None:
    org.w.store.blobs = FolderBlobs(tmp_path / "blobs")
    for name in (".env", "id_ed25519", "deploy.pem"):
        (tmp_path / name).write_text("x")
        assert await outcome(org.w.store.page(org.writer, PageRequest(
            op="attach", page=org.node, path=str(tmp_path / name)))) == "refused_path"
    org.w.store.blobs = None
    assert await outcome(org.w.store.page(org.writer, PageRequest(
        op="attach", page=org.node, path=str(tmp_path / "deploy.pem")))) == "unsupported"


async def test_purging_an_attachment_deletes_its_file(org: Org, tmp_path: Path) -> None:
    org.w.store.blobs = FolderBlobs(tmp_path / "blobs")
    (tmp_path / "leak.txt").write_text("oops")
    ref = await page(org, op="attach", page=org.node, path=str(tmp_path / "leak.txt"))
    [item] = await org.w.get(org.writer, ref)
    await org.w.admin(org.admin, "purge_entry", ref=ref)
    assert not Path(item.meta["file"]).exists()


async def test_an_agent_cant_upload_a_local_file_to_a_team_store() -> None:
    team = RemoteStore("http://127.0.0.1:9", "key", "acme")
    with pytest.raises(WriteError, match="cairn attach"):
        await team.page(None, PageRequest(op="attach", page="acme:n1", path="/tmp/notes.md"))  # type: ignore[arg-type]
    await team.aclose()


async def test_a_readers_upload_leaves_no_file_behind(org: Org, tmp_path: Path) -> None:
    org.w.store.blobs = FolderBlobs(tmp_path / "blobs")
    assert await outcome(org.w.store.upload(org.reader, org.node, "notes.md", b"# Notes", None)) == "read_only"
    assert not (tmp_path / "blobs").exists() or not any((tmp_path / "blobs").rglob("*"))
