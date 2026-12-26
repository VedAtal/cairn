from __future__ import annotations

import re
from typing import Any

from tests.conftest import UI


async def api(ui: UI, path: str, **body: Any) -> Any:
    resp = await ui.client.post(f"/api/v1/{path}", headers={"Authorization": f"Bearer {ui.api_token}"}, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def admin(ui: UI, op: str, **args: Any) -> dict[str, Any]:
    result: dict[str, Any] = (await api(ui, "admin", op=op, args=args))["result"]
    return result


async def seed(ui: UI) -> tuple[str, str]:
    await admin(ui, "create_team", slug="eng", admin="root@acme.dev")
    project = (await admin(ui, "create_project", team="eng", slug="platform", name="Platform"))["project"]
    node = (await api(ui, "write", op="create_node", project=project,
                      node_fields={"slug": "billing", "title": "Billing"}))["ref"]
    return project, node


async def post(ui: UI, url: str, **data: str) -> str:
    resp = await ui.client.post(url, headers=ui.csrf(), data=data)
    assert resp.status_code == 200, resp.text
    return resp.text


async def test_changes_lists_recent_ops_and_paginates(hosted_ui: UI) -> None:
    _, node = await seed(hosted_ui)
    for i in range(55):
        await api(hosted_ui, "write", op="create_node", node=node, node_fields={"slug": f"n{i}", "title": "x"})
    await hosted_ui.login()
    first = await hosted_ui.client.get("/ui/changes")
    assert first.status_code == 200
    assert first.text.count("<tr>") == 51 and "create_node" in first.text and "billing/n54" in first.text
    assert "billing/n4<" not in first.text
    before = re.search(r"before=(\d+)", first.text)
    assert before
    older = (await hosted_ui.client.get(f"/ui/changes?before={before[1]}")).text
    assert "billing/n4<" in older and "billing/n54" not in older and "Newest" in older
    assert "before=" not in older.split("Newest")[1]


async def test_archived_lists_and_unarchives(hosted_ui: UI) -> None:
    _, node = await seed(hosted_ui)
    entry = (await api(hosted_ui, "write", op="add", node=node,
                       entry={"type": "general", "title": "Stripe webhooks retry for three days", "body": "b"}))["ref"]
    await api(hosted_ui, "write", op="archive", ref=entry, reason="superseded by the queue")
    await hosted_ui.login()
    page = (await hosted_ui.client.get("/ui/archived")).text
    assert "Stripe webhooks retry" in page and "superseded by the queue" in page and "Unarchive" in page
    done = await post(hosted_ui, "/ui/archived", ref=entry)
    assert f"Restored <a href=\"/ui/r/{entry}\">{entry}</a>" in done and "superseded" not in done
    assert (await api(hosted_ui, "get", refs=[entry]))["items"][0]["status"] == "ok"
    again = await post(hosted_ui, "/ui/archived", ref="acme:e999")
    assert 'class="notice error"' in again


async def reads(ui: UI, key: str, project: str) -> bool:
    resp = await ui.client.post("/api/v1/map", headers={"Authorization": f"Bearer {key}"}, json={})
    return project in resp.text


async def test_adding_someone_creates_their_account_and_gives_them_access(hosted_ui: UI) -> None:
    project, _ = await seed(hosted_ui)
    await hosted_ui.login()
    add = {"op": "add_person", "team": "eng", "email": "Wes@acme.dev", "name": "Wes Ito", "role": "member"}
    added = await post(hosted_ui, "/ui/admin", **add, **{f"access:{project}": "read"})
    assert "Added Wes Ito to eng" in added and "http://testserver/ui/set-password?token=" in added
    key = re.search(r'class="secret">(cairn_pat_[\w-]+)<', added)
    assert key and await reads(hosted_ui, key[1], project)
    again = await post(hosted_ui, "/ui/admin", **add)
    assert "wes@acme.dev is already in this team" in again

    took = await post(hosted_ui, "/ui/admin", op="set_project_member", project=project, email="wes@acme.dev", role="")
    assert "Took away Wes Ito&#39;s access to Platform" in took and "Can&#39;t see anything yet" in took
    assert not await reads(hosted_ui, key[1], project)
    off = await post(hosted_ui, "/ui/admin?view=people", op="set_user_active", email="wes@acme.dev", active="false")
    assert "Deactivated Wes Ito" in off and "Reactivate" in off


async def test_a_team_admin_adds_only_people_who_have_an_account(hosted_ui: UI) -> None:
    project, _ = await seed(hosted_ui)
    await admin(hosted_ui, "create_user", email="ada@acme.dev")
    key = (await admin(hosted_ui, "create_user", email="wes@acme.dev"))["api_key"]
    await admin(hosted_ui, "set_team_member", team="eng", email="wes@acme.dev", role="admin")
    hosted_ui.api_token = key
    await hosted_ui.login()
    page = (await hosted_ui.client.get("/ui/admin")).text
    assert "Add someone" in page and "Audit log" not in page and "view=people" not in page
    stranger = await post(hosted_ui, "/ui/admin", op="add_person", team="eng", email="eve@acme.dev")
    assert "eve@acme.dev has no account here yet" in stranger
    assert "Added ada@acme.dev to eng" in await post(hosted_ui, "/ui/admin", op="add_person", team="eng",
                                                      email="ada@acme.dev", **{f"access:{project}": "write"})


async def test_a_member_sees_their_own_access_and_gets_server_errors(hosted_ui: UI) -> None:
    project, _ = await seed(hosted_ui)
    key = (await admin(hosted_ui, "create_user", email="wes@acme.dev"))["api_key"]
    await admin(hosted_ui, "set_team_member", team="eng", email="wes@acme.dev", role="member")
    await admin(hosted_ui, "set_project_member", project=project, email="wes@acme.dev", role="write")
    hosted_ui.api_token = key
    await hosted_ui.login()
    page = (await hosted_ui.client.get("/ui/admin?view=teams")).text
    assert "You can write" in page and "Ask root@acme.dev for more access" in page and "Add someone" not in page
    for hidden in ("people", "audit"):  # not theirs to see, so they get their account instead
        assert "Signed in as" in (await hosted_ui.client.get(f"/ui/admin?view={hidden}")).text
    denied = await post(hosted_ui, "/ui/admin", op="create_user", email="eve@acme.dev")
    assert "instance admin required" in denied
    team = await post(hosted_ui, "/ui/admin", op="set_team_member", team="eng", email="root@acme.dev", role="")
    assert "team admin required" in team


async def test_api_keys_can_be_created_and_revoked(hosted_ui: UI) -> None:
    await hosted_ui.login()
    account = "/ui/admin?view=account"
    created = await post(hosted_ui, account, op="create_key", name="laptop", limit="read_only")
    key = re.search(r'class="secret">(cairn_pat_[\w-]+)<', created)
    assert key and "Created the key laptop" in created and "read only" in created
    hosted_ui.api_token = key[1]
    assert (await admin(hosted_ui, "whoami"))["email"] == "root@acme.dev"
    denied = await hosted_ui.client.post("/api/v1/admin", headers={"Authorization": f"Bearer {key[1]}"},
                                         json={"op": "create_team", "args": {"slug": "x"}})
    assert denied.status_code == 403
    assert key[1] not in (await hosted_ui.client.get(account)).text
    bare = await hosted_ui.client.post("/ui/admin", data={"op": "create_key", "name": "forged"})
    assert bare.status_code == 303 and "forged" not in (await hosted_ui.client.get(account)).text
    revoked = await post(hosted_ui, account, op="revoke_key", prefix=key[1][:16], name="laptop")
    assert "Revoked the key laptop" in revoked and "Revoked keys (1)" in revoked
    resp = await hosted_ui.client.post("/api/v1/admin", headers={"Authorization": f"Bearer {key[1]}"},
                                       json={"op": "whoami"})
    assert resp.status_code == 401


async def test_archiving_hides_projects_until_restored_and_is_logged(hosted_ui: UI) -> None:
    await hosted_ui.login()
    root = hosted_ui.api_token
    assert "Created the team Field Work" in await post(hosted_ui, "/ui/admin", op="create_team", name="Field Work",
                                                       admin="root@acme.dev")
    project = (await admin(hosted_ui, "create_project", team="field_work", slug="maps", name="Maps"))["project"]
    for thing, name, target in (("project", "Maps", project), ("team", "Field Work", "field_work")):
        gone = await post(hosted_ui, "/ui/admin", op=f"archive_{thing}", **{thing: target})
        assert f"Archived the {thing} {name}" in gone and not await reads(hosted_ui, root, project)
        back = await post(hosted_ui, "/ui/admin", op=f"unarchive_{thing}", **{thing: target})
        assert f"Restored the {thing} {name}" in back and await reads(hosted_ui, root, project)
    log = (await hosted_ui.client.get("/ui/admin?view=audit")).text
    order = [log.index(line) for line in ("Restored the team Field Work", "Archived the team Field Work",
                                          "Created the project Maps in Field Work", "Created the team Field Work")]
    assert order == sorted(order)
