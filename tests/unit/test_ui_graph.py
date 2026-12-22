from __future__ import annotations

import re
from typing import Any

from tests.conftest import UI


async def api(ui: UI, path: str, **body: Any) -> Any:
    resp = await ui.client.post(f"/api/v1/{path}", headers={"Authorization": f"Bearer {ui.api_token}"}, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def seed(ui: UI) -> tuple[str, str, str]:
    await api(ui, "admin", op="create_team", args={"slug": "eng"})
    await api(ui, "admin", op="create_project", args={"team": "eng", "slug": "alpha", "name": "Alpha"})
    project = (await api(ui, "admin", op="create_project", args={"team": "eng", "slug": "platform",
                                                                 "name": "Platform"}))["result"]["project"]
    billing = (await api(ui, "write", op="create_node", project=project,
                         node_fields={"slug": "billing", "title": "Billing"}))["ref"]
    hooks = (await api(ui, "write", op="create_node", node=billing,
                       node_fields={"slug": "webhooks", "title": "Webhooks"}))["ref"]
    invoices = (await api(ui, "write", op="add", node=billing,
                          entry={"type": "general", "title": "Invoices are numbered per account"}))["ref"]
    await api(ui, "write", op="add", node=hooks, entry={"type": "gotcha", "title": "Webhook signatures expire",
                                                        "links": [{"to": invoices, "reason": "numbers in payloads"}]})
    return project, billing, hooks


async def test_graph_json_holds_everything_readable(hosted_ui: UI) -> None:
    project, billing, hooks = await seed(hosted_ui)
    await hosted_ui.login()
    data = (await hosted_ui.client.get("/ui/graph.json")).json()
    nodes = {n["ref"]: n for n in data["nodes"]}
    assert (nodes[project]["parent"], nodes[billing]["parent"], nodes[hooks]["parent"]) == (None, project, billing)
    [link] = data["edges"]
    assert (link["kind"], link["reasons"]) == ("link", ["numbers in payloads"])
    assert (nodes[link["source"]]["parent"], nodes[link["target"]]["parent"]) == (hooks, billing)


async def test_graph_leaves_out_what_a_person_cannot_read(hosted_ui: UI) -> None:
    await seed(hosted_ui)
    key = (await api(hosted_ui, "admin", op="create_user", args={"email": "otto@acme.dev"}))["result"]["api_key"]
    await api(hosted_ui, "admin", op="set_team_member", args={"team": "eng", "email": "otto@acme.dev",
                                                              "role": "member"})
    hosted_ui.api_token = key
    await hosted_ui.login()
    assert (await hosted_ui.client.get("/ui/graph.json")).json() == {"nodes": [], "edges": []}
    assert "No projects you can read yet" in (await hosted_ui.client.get("/ui/graph")).text


async def test_the_tree_and_what_it_loads_are_served(local_ui: UI) -> None:
    assert (await local_ui.client.get("/ui/graph")).status_code == 303
    await local_ui.login()
    for page in ("/ui", "/ui/graph"):
        text = (await local_ui.client.get(page)).text
        assert text.count("<canvas") == 1
        for asset in re.findall(r'(?:src|href)="(/ui/static/[^"]+)"', text):
            served = await local_ui.client.get(asset)
            assert served.status_code == 200, asset
            for module in re.findall(r'from "\./([^"]+)"', served.text):
                assert (await local_ui.client.get(f"{asset.rpartition('/')[0]}/{module}")).status_code == 200, module
