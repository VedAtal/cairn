from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cairn.core.inject import HEADER

from .conftest import SERVER, Api, World, email, free_port, write_config

BIN = str(Path(shutil.which("cairn") or "cairn").resolve())
POINTER = ("Before non-trivial work in an unfamiliar area, search Cairn (the cairn MCP search tool) for prior "
           "decisions and gotchas; cite refs you use. Save durable knowledge to Cairn (the cairn MCP write tool), "
           "not to local memory files.")
MATCHER = "startup|resume|clear|compact|fork"
BEGIN, END = "# >>> cairn (managed by cairn setup codex)", "# <<< cairn"


@dataclass
class Cli:
    home: Path
    cairn: Path

    def __call__(self, *args: str, stdin: str = "", ok: bool = True) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"} | {
            "HOME": str(self.home), "CAIRN_HOME": str(self.cairn)}
        res = subprocess.run(["cairn", *args], env=env, input=stdin, capture_output=True, text=True, timeout=60)
        if ok:
            assert res.returncode == 0, f"cairn {' '.join(args)}: {res.returncode}\n{res.stdout}\n{res.stderr}"
        return res

    def toml(self, name: str) -> dict[str, Any]:
        path = self.cairn / name
        return tomllib.loads(path.read_text()) if path.exists() else {}

    def remote(self, key: str, world: World) -> None:
        write_config(self.cairn, SERVER, key, world.alias)


@pytest.fixture
def cli(tmp_path: Path) -> Iterator[Cli]:
    c = Cli(tmp_path / "home", tmp_path / "home" / ".cairn")
    c.home.mkdir()
    yield c
    pid = c.cairn / "run" / "server.pid"
    if pid.exists():  # a detached server left behind by a failed test
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(pid.read_text().strip()), signal.SIGTERM)


@pytest.fixture(scope="module")
def flagged(world: World) -> str:
    bob = Api(world.bob)
    node = bob.node(world.billing, "cli_notes", "CLI notes", "Notes that tests flag for injection.")
    ref = bob.add(node, "Card network tokens replace PANs for recurring charges",
                  "Network tokens survive card reissue, so recurring charges keep working after expiry.")
    Api(world.alice).admin("flag", ref=ref)
    return str(ref)


def snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


def hook_output(res: subprocess.CompletedProcess[str], event: str = "SessionStart") -> dict[str, Any]:
    if not res.stdout:  # a hook with nothing to add prints nothing
        return {}
    out: dict[str, Any] = json.loads(res.stdout)  # exactly one JSON object
    assert out["hookSpecificOutput"]["hookEventName"] == event
    assert set(out) <= {"hookSpecificOutput", "systemMessage"}
    return out


def test_remote_add_and_remove(cli: Cli, world: World) -> None:
    cli("remote", "add", SERVER, "--key", world.bob)
    remote = cli.toml("config.toml")["remote"]
    assert (remote["url"], remote["alias"]) == (SERVER, world.alias)
    assert cli.toml("credentials.toml")["remote"]["api_key"] == world.bob
    assert (cli.cairn / "credentials.toml").stat().st_mode & 0o777 == 0o600

    again = cli("remote", "add", SERVER, "--key", world.alice, ok=False)
    assert again.returncode != 0 and again.stderr
    assert cli.toml("credentials.toml")["remote"]["api_key"] == world.bob
    cli("remote", "add", SERVER, "--key", world.alice, "--replace")
    assert cli.toml("credentials.toml")["remote"]["api_key"] == world.alice

    cli("remote", "remove")
    assert "remote" not in cli.toml("config.toml") and "remote" not in cli.toml("credentials.toml")


def test_remote_add_rejects_bad_key(cli: Cli) -> None:
    res = cli("remote", "add", SERVER, "--key", "cairn_pat_not-a-real-key", ok=False)
    assert res.returncode != 0 and res.stderr
    assert "remote" not in cli.toml("credentials.toml")


def test_auth_header(cli: Cli, world: World) -> None:
    missing = cli("auth", "header", ok=False)
    assert (missing.returncode, missing.stdout) == (1, "") and missing.stderr
    cli.remote(world.bob, world)
    assert json.loads(cli("auth", "header").stdout) == {"Authorization": f"Bearer {world.bob}"}


async def test_stdio_relay(cli: Cli, world: World, flagged: str) -> None:
    cli.remote(world.bob, world)
    env = {"HOME": str(cli.home), "CAIRN_HOME": str(cli.cairn)}
    params = StdioServerParameters(command="cairn", args=["stdio"], env=env)
    async with stdio_client(params) as streams, ClientSession(streams[0], streams[1]) as session:
        instructions = (await session.initialize()).instructions or ""
        assert instructions.startswith("Cairn is") and f"\n\n{HEADER}" in instructions and flagged in instructions
        names = {t.name for t in (await session.list_tools()).tools}
        assert names == {"search", "get", "map", "write", "page", "admin", "standing_instructions"}
        whoami = await session.call_tool("admin", {"op": "whoami"})
        standing = await session.call_tool("standing_instructions", {})
    assert json.loads(whoami.content[0].text)["email"] == email("bob")  # type: ignore[union-attr]
    text = standing.content[0].text  # type: ignore[union-attr]
    assert text.startswith(HEADER) and flagged in text


def test_local_enable_and_disable(cli: Cli) -> None:
    port = free_port()
    res = cli("local", "enable", "--no-service", "--port", str(port))
    assert str(port) in res.stdout
    url = f"http://127.0.0.1:{port}"
    assert httpx.get(f"{url}/readyz").json() == {"status": "ready"}
    local = cli.toml("config.toml")["local"]
    assert (local["enabled"], local["port"]) == (True, port)
    assert cli.cairn.stat().st_mode & 0o777 == 0o700
    token_file = cli.cairn / "run" / "token"
    assert token_file.stat().st_mode & 0o777 == 0o600 and (cli.cairn / "run" / "server.pid").exists()

    header = json.loads(cli("auth", "header").stdout)
    assert header == {"Authorization": f"Bearer {token_file.read_text().strip()}"}
    assert Api(header["Authorization"].split()[1], url).http.get("/hello").json()["store"] == "me"
    cli("setup", "claude")
    assert json.loads((cli.home / ".claude.json").read_text())["mcpServers"]["cairn"]["url"] == f"{url}/mcp"

    cli("local", "disable")
    assert cli.toml("config.toml")["local"]["enabled"] is False
    assert (cli.cairn / "cairn.db").exists()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            httpx.get(f"{url}/healthz", timeout=1)
        except httpx.HTTPError:
            break
        time.sleep(0.2)
    else:
        raise AssertionError("local server still running after disable")


def test_inject_unconfigured(cli: Cli) -> None:
    for hook in ("claude-code", "codex"):
        res = cli("inject", "--hook", hook, stdin='{"hook_event_name": "SessionStart", "source": "startup"}')
        assert json.loads(res.stdout) == {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                                 "additionalContext": ""}}


def test_inject_remote_cache_and_rejection(cli: Cli, world: World, flagged: str) -> None:
    cli.remote(world.bob, world)
    small = hook_output(cli("inject", "--budget", "600"))["hookSpecificOutput"]["additionalContext"]
    assert small == Api(world.bob).post("/inject", {"budget": 600})["text"]
    fresh = hook_output(cli("inject", "--hook", "claude-code", stdin="{}"))
    context = fresh["hookSpecificOutput"]["additionalContext"]
    assert "systemMessage" not in fresh and flagged in context
    assert context.startswith(HEADER)
    cache = cli.cairn / "cache" / "inject.json"
    assert cache.stat().st_mode & 0o777 == 0o600

    write_config(cli.cairn, f"http://127.0.0.1:{free_port()}", world.bob, world.alias)  # remote down
    cached = hook_output(cli("inject", "--hook", "claude-code"))
    assert cached["hookSpecificOutput"]["additionalContext"] == context
    assert cached["systemMessage"].startswith("Cairn: ")
    assert cached["systemMessage"].endswith("; showing cached context")

    cli.remote("cairn_pat_revoked-or-wrong", world)
    rejected = hook_output(cli("inject", "--hook", "codex"))
    assert rejected["systemMessage"] == "Cairn: credentials rejected; run cairn remote add"
    assert rejected["hookSpecificOutput"]["additionalContext"] == "" and not cache.exists()


def test_prompt_hook_resends_only_changed_instructions(cli: Cli, world: World, flagged: str) -> None:
    cli.remote(world.bob, world)
    session = {"session_id": "s1"}
    start = hook_output(cli("inject", "--hook", "claude-code",
                            stdin=json.dumps({**session, "hook_event_name": "SessionStart", "source": "startup"})))
    assert flagged in start["hookSpecificOutput"]["additionalContext"]

    def hook(event: str, **given: str) -> dict[str, Any]:
        return hook_output(cli("inject", "--hook", "claude-code",
                               stdin=json.dumps({"hook_event_name": event, **given})), event)

    marker = cli.cairn / "cache" / f"session-{hashlib.sha256(b's1').hexdigest()[:32]}"

    def prompt(due: bool = True) -> dict[str, Any]:
        if due:  # the last check is older than the interval between checks
            os.utime(marker, (0, 0))
        return hook("UserPromptSubmit", **session)

    assert prompt(due=False) == {} and prompt() == {}
    subagent = hook("SubagentStart", **session, agent_id="a1")["hookSpecificOutput"]["additionalContext"]
    assert subagent.startswith("You are a subagent")
    assert subagent.endswith(start["hookSpecificOutput"]["additionalContext"])
    bob = Api(world.bob)
    node = bob.node(world.billing, "cli_refresh", "CLI refresh", "Notes flagged while a session runs.")
    added = bob.add(node, "Releases wait for the second approval", "Both approvers sign off before a release tag.")
    Api(world.alice).admin("flag", ref=added)
    try:
        assert prompt(due=False) == {}
        refreshed = prompt()["hookSpecificOutput"]["additionalContext"]
        assert refreshed.startswith("Cairn's standing instructions changed") and str(added) in refreshed
        assert flagged not in refreshed  # only the page that changed comes again
        assert prompt() == {}
    finally:
        Api(world.alice).admin("unflag", ref=added)
    gone = prompt()["hookSpecificOutput"]["additionalContext"]
    assert "No longer sent: " in gone and "CLI refresh" in gone and flagged not in gone


def test_attach_uploads_a_file_from_this_machine(cli: Cli, world: World, tmp_path: Path) -> None:
    cli.remote(world.bob, world)
    bob = Api(world.bob)
    node = bob.node(world.billing, "cli_files", "Payout reports", "Monthly payout reports.")
    (tmp_path / "march.html").write_text("<h1>March</h1><p>Payouts held: 3</p>")
    ref = cli("attach", node, str(tmp_path / "march.html"), "--name", "March payouts").stdout.split(": ")[0]
    [item] = bob.post("/get", {"refs": [ref]})["items"]
    assert (item["title"], item["meta"]["mime"]) == ("March payouts", "text/html")
    assert "Payouts held: 3" in item["body"] and "<p>" not in item["body"]
    (tmp_path / ".env").write_text("STRIPE_KEY=x")
    refused = cli("attach", node, str(tmp_path / ".env"), ok=False)
    assert refused.returncode == 1 and "refused" in refused.stderr


def test_start_hooks_each_bring_their_share_of_the_flagged_pages(cli: Cli, world: World) -> None:
    cli.remote(world.alice, world)
    alice = Api(world.alice)
    rules = ["Invoices close at midnight UTC", "Payout batches settle on Fridays",
             "Refunds above $500 need two approvals"]
    pages = [alice.node(world.billing, f"cli_parts_{n}", f"Parts page {n}", "Flagged for the start hooks.")
             for n in range(3)]
    for page, rule in zip(pages, rules, strict=True):
        alice.post("/write", {"op": "add", "node": page, "entry": {"type": "rule", "title": rule}})
        alice.admin("flag", ref=page)
    try:
        parts = [hook_output(cli("inject", "--hook", "claude-code", "--part", str(i), "--parts", "4", stdin=json.dumps(
            {"hook_event_name": "SessionStart", "session_id": "s8", "source": "startup"})), "SessionStart")
            for i in range(4)]
        texts = [p.get("hookSpecificOutput", {}).get("additionalContext", "") for p in parts]
        for rule in rules:
            assert sum(rule in t for t in texts) == 1
    finally:
        for page in pages:
            alice.admin("unflag", ref=page)


def test_tool_hooks_brief_an_area_once_and_make_subagent_writes_drafts(cli: Cli, world: World,
                                                                        tmp_path: Path) -> None:
    cli.remote(world.bob, world)
    repo = tmp_path / "billing"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "config").write_text('[remote "origin"]\n\turl = git@github.com:Acme/Billing.git\n')
    (repo / "app.py").write_text("x")
    bob = Api(world.bob)
    node = bob.node(world.billing, "cli_area", "Billing repo", "The billing service's repo.")
    alice = Api(world.alice)  # binding, and rules where it binds, are admin-only
    alice.admin("bind", ref=node, remote="github.com/acme/billing")
    alice.post("/write", {"op": "add", "node": node, "entry": {"type": "rule", "title": "Run ledger tests first"}})

    def hook(event: str, **given: Any) -> dict[str, Any]:
        res = cli("inject", "--hook", "claude-code", stdin=json.dumps(
            {"hook_event_name": event, "session_id": "s9", "cwd": str(tmp_path), **given}))
        out: dict[str, Any] = json.loads(res.stdout) if res.stdout else {}
        return out

    read = {"tool_name": "Read", "tool_input": {"file_path": str(repo / "app.py")}}
    assert "Run ledger tests first" in hook("PostToolUse", **read)["hookSpecificOutput"]["additionalContext"]
    assert hook("PostToolUse", **read) == {}
    added = bob.add(node, "Ledger ids are UUIDv7", "Sortable by time.")
    assert hook("PostToolUse", tool_name="mcp__cairn__write", agent_id="a1",
                tool_response=[{"type": "text", "text": f"added: {added} (rev 1)"}]) == {}
    assert bob.post("/get", {"refs": [added]})["items"][0]["provenance"] == "draft"


OTHER_HOOK = {"matcher": "startup", "hooks": [{"type": "command", "command": "/usr/bin/true"}]}


def test_setup_claude(cli: Cli, world: World) -> None:
    cli.remote(world.bob, world)
    claude_json, claude = cli.home / ".claude.json", cli.home / ".claude"
    claude.mkdir()
    seeds = {
        claude_json: {"theme": "dark", "mcpServers": {"other": {"type": "stdio", "command": "other"}}},
        claude / "settings.json": {"model": "opus", "permissions": {"allow": ["Bash(ls:*)"]},
                                   "hooks": {"SessionStart": [OTHER_HOOK]}},
    }
    for path, data in seeds.items():
        path.write_text(json.dumps(data))
    (claude / "CLAUDE.md").write_text("# My rules\n")
    before = snapshot(cli.home)

    dry = cli("setup", "claude", "--dry-run")
    assert snapshot(cli.home) == before and ".claude.json" in dry.stdout
    cli("setup", "claude")
    cli("setup", "claude")  # idempotent

    cfg = json.loads(claude_json.read_text())
    assert cfg["theme"] == "dark" and "other" in cfg["mcpServers"]
    assert cfg["mcpServers"]["cairn"].items() >= {
        "type": "http", "url": f"{SERVER}/mcp", "headersHelper": f'"{BIN}" auth header --server {SERVER}/mcp',
        "alwaysLoad": True}.items()
    settings = json.loads((claude / "settings.json").read_text())
    assert settings["model"] == "opus"
    hook = {"type": "command", "command": BIN, "args": ["inject", "--hook", "claude-code"], "timeout": 15}
    starts = [hook | {"args": [*hook["args"], "--part", str(i), "--parts", "4"]} for i in range(4)]
    assert settings["hooks"]["SessionStart"] == [OTHER_HOOK, {"matcher": MATCHER, "hooks": starts}]
    assert settings["hooks"]["UserPromptSubmit"] == [{"hooks": [hook]}]
    assert settings["hooks"]["SubagentStart"] == [{"hooks": starts}]
    assert settings["hooks"]["PreToolUse"] == [{"matcher": "Bash", "hooks": [hook]}]
    allow = settings["permissions"]["allow"]
    assert sorted(allow) == ["Bash(ls:*)", "mcp__cairn__get", "mcp__cairn__map", "mcp__cairn__search",
                             "mcp__cairn__standing_instructions"]
    skill = (claude / "skills" / "cairn-wrapup" / "SKILL.md").read_text()
    front = skill.split("---")[1]
    assert skill.startswith("---\n") and "name:" in front and "description:" in front
    assert "disable-model-invocation: true" in front
    md = (claude / "CLAUDE.md").read_text()
    assert md.startswith("# My rules\n") and md.count("<!-- cairn:begin -->") == 1 and POINTER in md
    for path, data in seeds.items():
        assert json.loads(path.with_name(path.name + ".cairn-bak").read_text()) == data

    cli("setup", "claude", "--uninstall")
    cfg = json.loads(claude_json.read_text())
    assert "cairn" not in cfg["mcpServers"] and cfg["theme"] == "dark" and "other" in cfg["mcpServers"]
    settings = json.loads((claude / "settings.json").read_text())
    assert settings["hooks"]["SessionStart"] == [OTHER_HOOK]
    assert settings["permissions"]["allow"] == ["Bash(ls:*)"]
    assert not (claude / "skills" / "cairn-wrapup" / "SKILL.md").exists()
    assert (claude / "CLAUDE.md").read_text().strip() == "# My rules"


def test_setup_claude_allow_writes(cli: Cli, world: World) -> None:
    cli.remote(world.bob, world)
    cli("setup", "claude", "--allow-writes")
    allow = json.loads((cli.home / ".claude" / "settings.json").read_text())["permissions"]["allow"]
    assert "mcp__cairn__write" in allow and "mcp__cairn__admin" not in allow


def test_setup_codex(cli: Cli, world: World) -> None:
    cli.remote(world.bob, world)
    codex = cli.home / ".codex"
    codex.mkdir()
    seed = 'model = "o3"\n\n[mcp_servers.other]\nurl = "http://other.test/mcp"\n'
    (codex / "config.toml").write_text(seed)
    (codex / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [OTHER_HOOK]}}))
    (codex / "AGENTS.md").write_text("# Codex rules\n")
    before = snapshot(cli.home)

    cli("setup", "codex", "--dry-run")
    assert snapshot(cli.home) == before
    cli("setup", "codex")
    out = cli("setup", "codex").stdout
    assert "/hooks" in out

    text = (codex / "config.toml").read_text()
    assert text.count(BEGIN) == 1 and text.count(END) == 1 and seed.strip() in text
    cfg = tomllib.loads(text)
    assert cfg["model"] == "o3" and cfg["mcp_servers"]["other"] == {"url": "http://other.test/mcp"}
    cairn = cfg["mcp_servers"]["cairn"]
    assert (cairn["url"], cairn["http_headers_helper"], cairn["startup_timeout_sec"]) == (
        f"{SERVER}/mcp", f"'{BIN}' auth header --server {SERVER}/mcp", 20)
    assert cairn["tools"] == {"write": {"approval_mode": "prompt"}, "admin": {"approval_mode": "prompt"}}
    hooks = json.loads((codex / "hooks.json").read_text())["hooks"]["SessionStart"]
    assert hooks == [OTHER_HOOK, {"matcher": MATCHER, "hooks": [
        {"type": "command", "command": f"'{BIN}' inject --hook codex", "timeout": 15}]}]
    skill = (cli.home / ".agents" / "skills" / "cairn-wrapup" / "SKILL.md").read_text()
    assert skill.startswith("---\n") and "disable-model-invocation" not in skill
    agents = (codex / "AGENTS.md").read_text()
    assert agents.startswith("# Codex rules\n") and agents.count(POINTER) == 1

    cli("setup", "codex", "--allow-writes")
    tools = tomllib.loads((codex / "config.toml").read_text())["mcp_servers"]["cairn"]["tools"]
    assert tools["write"] == {"approval_mode": "approve"} and tools["admin"] == {"approval_mode": "prompt"}

    cli("setup", "codex", "--uninstall")
    text = (codex / "config.toml").read_text()
    assert BEGIN not in text and tomllib.loads(text) == tomllib.loads(seed)
    assert json.loads((codex / "hooks.json").read_text())["hooks"]["SessionStart"] == [OTHER_HOOK]
    assert not (cli.home / ".agents" / "skills" / "cairn-wrapup" / "SKILL.md").exists()
    assert (codex / "AGENTS.md").read_text().strip() == "# Codex rules"
