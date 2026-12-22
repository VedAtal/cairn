"""Stdlib only, so `cairn inject`, `cairn auth header` and `cairn stdio` start fast."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

from .. import files
from ..gitremote import remote_of
from . import gitmode, harness, hooks, local
from .config import (
    CliError,
    cairn_bin,
    fetch,
    home,
    local_port,
    network_errors,
    proven_token,
    read_toml,
    remote,
    update_toml,
)

# For claude.ai chat, which ignores server instructions and shows deferred tools by their first sentence.
CONTEXT_TOOL = {
    "name": "standing_instructions",
    "description": ("Call this before your first reply in every conversation, unless your context already has "
                    "\"Standing instructions from Cairn\": it returns the user's standing instructions (who they "
                    "are and how to work with them)."),
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
}
SOURCE = "git+https://github.com/VedAtal/cairn"  # not on PyPI
# Tool installs ignore the lockfile and [tool.uv], so pin Python and the 7-day buffer.
UV_TOOL_FLAGS = ["--managed-python", "--python", "3.14", "--exclude-newer", "7 days"]


FAILURES: tuple[type[Exception], ...] = (CliError, *network_errors())  # reported as one line, exit 1

def serve(host: str, port: int | None, local_mode: bool) -> None:
    if local_mode:
        os.environ["CAIRN_MODE"] = "local"
        port = port or int(read_toml("config.toml").get("local", {}).get("port", local.DEFAULT_PORT))
    import uvicorn

    from ..app.build import build_app

    port = port or 8000
    uvicorn.run(build_app(port=port), host=host, port=port, log_config=None)


def auth_header(server: str | None) -> None:
    print(json.dumps({"Authorization": f"Bearer {_connection(server)[1]}"}))


def stdio(server: str | None) -> None:
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        message = json.loads(line)
        method = message.get("method")
        if method == "tools/call" and (message.get("params") or {}).get("name") == CONTEXT_TOOL["name"]:
            hook = hooks.run(hooks.START_BUDGET, {})
            text = hook["hookSpecificOutput"]["additionalContext"] or hook.get("systemMessage") or "None are flagged."
            _send({"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": text}]}})
            continue
        try:
            # Per message, so a server restarted under a long-lived harness is started and found again.
            base, token = _connection(server)
            status, reply = fetch(f"{base}/mcp", message, token, timeout=30)
        except FAILURES as exc:
            status, reply = 0, {"message": str(exc)}
        if isinstance(reply, dict) and "jsonrpc" in reply:
            if method == "initialize" and "result" in reply:
                # Stdio harnesses have no startup hook.
                if context := hooks.run(hooks.START_BUDGET, {})["hookSpecificOutput"]["additionalContext"]:
                    guide = reply["result"].get("instructions") or ""
                    reply["result"]["instructions"] = f"{guide}\n\n{context}".lstrip()
            elif method == "tools/list" and "result" in reply:
                reply["result"]["tools"] = [*reply["result"].get("tools", []), CONTEXT_TOOL]
            _send(reply)
        elif "id" in message:
            _send({"jsonrpc": "2.0", "id": message["id"],
                   "error": {"code": -32603, "message": f"Cairn: {_message(status, reply)}"}})


def _send(message: dict[str, Any]) -> None:
    print(json.dumps(message), flush=True)


def _connection(server: str | None) -> tuple[str, str]:
    if server and server.rstrip("/") != (current := harness.endpoint()):
        raise CliError(f"this harness is set up for {server}, but Cairn now serves {current}; run cairn setup")
    if port := local_port():
        with contextlib.suppress(CliError, OSError):
            local.ensure_running(port, 5.0)
        return f"http://127.0.0.1:{port}", proven_token(port)
    if found := remote():
        return found
    raise CliError("Cairn is not configured; run cairn local enable or cairn remote add")


def _call(path: str, body: dict[str, Any] | bytes | None = None, timeout: float = 10.0) -> Any:
    base, token = _connection(None)
    status, answer = fetch(f"{base}/api/v1{path}", body, token, timeout)
    if status != 200:
        raise CliError(f"Cairn answered {status}: {(answer or {}).get('message', '')}")
    return answer


def briefing() -> None:
    where = remote_of(os.getcwd())
    # As a session starts: each start hook brings its share, on a budget of its own.
    texts = [_call("/inject", {"budget": hooks.START_BUDGET, "remote": where, "part": i,
                               "parts": hooks.START_PARTS})["text"]
             for i in range(hooks.START_PARTS)]
    for i, text in enumerate(texts):
        if text:
            print(f"===== hook {i + 1} of {hooks.START_PARTS}: {len(text.encode()):,} of {hooks.START_BUDGET:,} "
                  f"bytes =====\n{text}")
    if not any(texts):
        print("No standing instructions.")
    print(f"(area: {where or 'none, as this directory is in no repo'})")


def attach(page: str, path: str, name: str | None) -> None:
    try:
        file, data = files.read(path)
    except files.Refused as exc:
        raise CliError(str(exc)) from exc
    mime = mimetypes.guess_type(file.name)[0]  # from the file itself: a new name may have no extension
    query = urllib.parse.urlencode({"page": page, "name": name or file.name, **({"mime": mime} if mime else {})})
    answer = _call(f"/files?{query}", data, timeout=120)
    print(f"{answer['ref']}: {answer['message']}")


def drafts(session: str | None) -> None:
    query = f"?session={urllib.parse.quote(session)}" if session else ""
    found = _call(f"/drafts{query}")
    for d in found:
        print(f"{d['ref']}  {d['type']:<13} {d['title']}  (on {d['page']})")
    print(f"{len(found)} draft(s): promote with write op=promote, drop with op=archive." if found else "No drafts.")


def session_changes(session: str) -> None:
    sets = _call(f"/changesets?limit=100{'&store=me' if local_port() else ''}")
    mine = [c for s in sets if s["session"] == session for c in reversed(s["changes"])]
    if not mine:
        print("Cairn has no changes from this session.")
    for c in mine:
        draft = f" (subagent {c['agent']}: a draft until promoted)" if c["agent"] and c["op"] == "add" else ""
        print(f"{c['ref']}  {c['op']:<10} {c['summary']}{draft}")


def bind(page: str, path: str, unbind: bool) -> None:
    where = remote_of(path)
    if not where:
        raise CliError(f"{path} is not in a git repo with an origin remote")
    result = _call("/admin", {"op": "unbind" if unbind else "bind", "args": {"ref": page, "remote": where}})["result"]
    print(f"{page} is bound to: {', '.join(result['binds']) or 'nothing'}")


def remote_add(url: str, key: str | None, replace: bool) -> None:
    url = url.rstrip("/")
    _refuse_second_remote(replace)
    status, hello = fetch(f"{url}/api/v1/hello")
    if status != 200 or not isinstance(hello, dict) or "store" not in hello:
        raise CliError(f"{url} does not look like a Cairn server (GET /api/v1/hello: {status})")
    key = key or getpass.getpass(f"API key for {url}: ").strip()
    status, body = fetch(f"{url}/api/v1/admin", {"op": "whoami"}, key)
    if status != 200:
        raise CliError(f"the API key was rejected: {_message(status, body)}")
    update_toml("config.toml", "remote", {"url": url, "alias": hello["store"]})
    update_toml("credentials.toml", "remote", {"api_key": key})
    print(f"added remote {hello['store']} ({url})")
    _restart_local()
    rewire()


def remote_remove() -> None:
    update_toml("config.toml", "remote", None)
    update_toml("credentials.toml", "remote", None)
    print("removed the remote")
    _restart_local()
    rewire()


def remote_bootstrap(url: str, token: str, email: str, name: str | None) -> None:
    url = url.rstrip("/")
    _refuse_second_remote(False)
    status, body = fetch(f"{url}/api/v1/bootstrap", {"token": token, "email": email, "name": name or email})
    if status != 200:
        raise CliError(f"bootstrap failed: {_message(status, body)}")
    print(f"instance admin created; API key (shown once, keep it safe): {body['api_key']}")
    print(f"set a password for the web UI: {url}{body['password_link']}")
    remote_add(url, body["api_key"], replace=False)


def ui(use_remote: bool) -> None:
    if (port := local_port()) and not use_remote:
        local.ensure_running(port, 5.0)
        base, token = f"http://127.0.0.1:{port}", proven_token(port)
    elif found := remote():
        base, token = found
    else:
        raise CliError("Cairn is not configured; run cairn local enable or cairn remote add")
    status, body = fetch(f"{base}/api/v1/ui/ticket", {}, token)
    if status != 200:
        raise CliError(f"could not open the UI: {_message(status, body)}")
    url = f"{base}/ui/login?ticket={body['ticket']}"
    print(url)
    webbrowser.open(url)


def service(action: str) -> None:
    if action == "status":
        print(json.dumps(local.status()))
    elif action == "restart":
        local.service_start(restart=True)
    else:
        getattr(local, f"service_{action}")()


def _refuse_second_remote(replace: bool) -> None:
    if not replace and read_toml("config.toml").get("remote"):
        raise CliError("a remote is already configured (one is allowed); use --replace or cairn remote remove")


def _restart_local() -> None:
    """A running server reads the remote only at startup."""
    if port := local_port():
        local.start(restart=True)
        local.wait_ready(port, 20)


def local_enable(port: int | None, service: bool, from_git: str | None = None) -> None:
    if from_git:
        return restore(from_git, port, service)
    local.enable(port, service)
    rewire()


def restore(source: str | None, port: int | None, service: bool) -> None:
    gitmode.restore(source, port, service)
    rewire()


def local_disable() -> None:
    local.disable()
    rewire()


def rewire() -> None:
    try:
        harness.endpoint()
    except CliError:
        for args in harness.configured():
            harness.setup(args[0], uninstall=True)
        return
    for args in harness.configured():
        harness.setup(args[0], allow_writes="--allow-writes" in args)


def _persist(argv: list[str]) -> None:
    """Under uvx, reinstall as a tool so hooks and services don't point into uv's cache."""
    uv = shutil.which("uv")
    if not uv or "/archive-v" not in cairn_bin():
        return
    source = os.environ.get("CAIRN_SOURCE", SOURCE)
    if subprocess.run([uv, "tool", "install", *UV_TOOL_FLAGS, source]).returncode:
        raise CliError(f"uv tool install {source} failed")
    tool_bin = subprocess.run([uv, "tool", "dir", "--bin"], capture_output=True, text=True).stdout.strip()
    os.execv(f"{tool_bin}/cairn", [f"{tool_bin}/cairn", *argv])


def _message(status: int, body: Any) -> str:
    return str(body.get("message")) if isinstance(body, dict) and body.get("message") else f"HTTP {status}"


def install(use_local: bool, url: str | None, key: str | None, service: bool) -> None:
    _persist(sys.argv[1:])
    if not (use_local or url):
        use_local = _ask("Set up a personal Cairn store on this machine? [Y/n] ").lower() not in ("n", "no")
        url = _ask("Team Cairn URL (blank for none): ") or None
        if not (use_local or url):
            raise CliError("nothing to set up")
    if url:
        remote_add(url, key, replace=False)
    if use_local:
        local.enable(None, service)
    if (Path.home() / ".claude").exists() or shutil.which("claude"):
        harness.setup("claude")
    if harness.codex_home().exists() or shutil.which("codex"):
        harness.setup("codex")
    if harness.desktop_config().parent.exists():
        harness.setup("claude-desktop")


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def uninstall() -> None:
    for name in harness.HARNESSES:
        harness.setup(name, uninstall=True)
    local.stop()
    print(f"cairn: removed from harnesses; data kept in {home()}")


def upgrade() -> None:
    uv = shutil.which("uv")
    # --reinstall-package makes a git source fetch its latest commit.
    flags = ["--reinstall-package", "cairn", "--exclude-newer", "7 days"]
    if not uv or subprocess.run([uv, "tool", "upgrade", "cairn", *flags]).returncode:
        raise CliError("uv tool upgrade cairn failed")
    if local.service_file().exists():
        local.service_start(restart=True)
    for args in harness.configured():  # the upgraded binary rewrites its own config
        subprocess.run([cairn_bin(), "setup", *args])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cairn", description="Cairn knowledge store")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("serve", help="run the server (hosted: CAIRN_DB__URL; local: --local)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int)
    p.add_argument("--local", action="store_true", help="local mode, on the port from CAIRN_HOME/config.toml")
    p.set_defaults(run=lambda a: serve(a.host, a.port, a.local))

    group = sub.add_parser("local", help="the local store and server").add_subparsers(dest="action", required=True)
    p = group.add_parser("enable")
    p.add_argument("--port", type=int)
    p.add_argument("--no-service", action="store_true", help="run detached instead of as a login service")
    p.add_argument("--from-git", metavar="URL", help="restore the store from a git mirror first")
    p.set_defaults(run=lambda a: local_enable(a.port, not a.no_service, a.from_git))
    group.add_parser("disable").set_defaults(run=lambda a: local_disable())

    group = sub.add_parser("remote", help="the team remote").add_subparsers(dest="action", required=True)
    p = group.add_parser("add")
    p.add_argument("url")
    p.add_argument("--key")
    p.add_argument("--replace", action="store_true")
    p.set_defaults(run=lambda a: remote_add(a.url, a.key, a.replace))
    group.add_parser("remove").set_defaults(run=lambda a: remote_remove())
    p = group.add_parser("bootstrap", help="create a new instance's admin with its setup token")
    p.add_argument("url")
    p.add_argument("--token", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--name")
    p.set_defaults(run=lambda a: remote_bootstrap(a.url, a.token, a.email, a.name))

    group = sub.add_parser("git", help="back up the local store to git").add_subparsers(dest="action", required=True)
    p = group.add_parser("enable")
    p.add_argument("--remote", help="a private git URL to push to")
    p.add_argument("--i-know-its-private", action="store_true", help="skip the public-repository check")
    p.set_defaults(run=lambda a: gitmode.enable(a.remote, a.i_know_its_private))
    group.add_parser("disable").set_defaults(run=lambda a: gitmode.disable())
    group.add_parser("status").set_defaults(run=lambda a: gitmode.status())
    group.add_parser("push").set_defaults(run=lambda a: gitmode.push())
    group.add_parser("purge", help="rewrite the mirror's history after a purge").set_defaults(
        run=lambda a: gitmode.purge())
    p = sub.add_parser("restore", help="rebuild an empty local store from a git mirror")
    p.add_argument("source", nargs="?", help="git URL or path; omit to use this machine's ~/.cairn/mirror.git")
    p.add_argument("--port", type=int)
    p.add_argument("--no-service", action="store_true")
    p.set_defaults(run=lambda a: restore(a.source, a.port, not a.no_service))

    p = sub.add_parser("auth", help="print the MCP Authorization header (header helper)")
    p.add_argument("what", choices=["header"])
    p.add_argument("--server", help="the MCP endpoint this harness config was set up for")
    p.set_defaults(run=lambda a: auth_header(a.server))

    p = sub.add_parser("stdio", help="relay MCP over stdio to Cairn, for harnesses that only launch stdio servers")
    p.add_argument("--server", help="the MCP endpoint this harness config was set up for")
    p.set_defaults(run=lambda a: stdio(a.server))

    p = sub.add_parser("inject", help="session, prompt and subagent hook: print the standing instructions")
    p.add_argument("--hook", choices=["claude-code", "codex"])
    p.add_argument("--budget", type=int, default=hooks.START_BUDGET)
    p.set_defaults(run=lambda a: hooks.emit(hooks.run(a.budget, hooks.read_input())))

    sub.add_parser("briefing", help="what Cairn gives a session started here").set_defaults(run=lambda a: briefing())
    p = sub.add_parser("session", help="a session's Cairn changes, drafts included")
    p.add_argument("id")
    p.set_defaults(run=lambda a: session_changes(a.id))
    p = sub.add_parser("attach", help="upload a file to a page; its text becomes searchable")
    p.add_argument("page", help="a page ref, e.g. acme:n12")
    p.add_argument("path")
    p.add_argument("--name", help="what to call it on the page (default: the file name)")
    p.set_defaults(run=lambda a: attach(a.page, a.path, a.name))
    p = sub.add_parser("drafts", help="subagents' drafts awaiting promotion, this session's or all")
    p.add_argument("--session")
    p.set_defaults(run=lambda a: drafts(a.session))
    p = sub.add_parser("bind", help="tie a page to the repo holding a path, so sessions there get its rules")
    p.add_argument("page", help="a page ref, e.g. acme:n12")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("--remove", action="store_true", help="unbind instead")
    p.set_defaults(run=lambda a: bind(a.page, a.path, a.remove))

    p = sub.add_parser("ui", help="open the web UI, logged in")
    p.add_argument("--remote", action="store_true", help="the team server's UI, when local is also set up")
    p.set_defaults(run=lambda a: ui(a.remote))

    p = sub.add_parser("setup", help="connect a harness to Cairn")
    p.add_argument("harness", choices=list(harness.HARNESSES))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--allow-writes", action="store_true", help="let the agent write without prompting")
    p.set_defaults(run=lambda a: harness.setup(a.harness, a.dry_run, a.uninstall, a.allow_writes))

    p = sub.add_parser("service", help="the local server's login service")
    p.add_argument("action", choices=["install", "uninstall", "start", "restart", "stop", "status"])
    p.set_defaults(run=lambda a: service(a.action))

    p = sub.add_parser("install", help="set up local and/or remote, then the harnesses")
    p.add_argument("--local", action="store_true")
    p.add_argument("--remote")
    p.add_argument("--key")
    p.add_argument("--no-service", action="store_true")
    p.set_defaults(run=lambda a: install(a.local, a.remote, a.key, not a.no_service))
    sub.add_parser("uninstall", help="remove Cairn from the harnesses and stop the server; data is kept").set_defaults(
        run=lambda a: uninstall())
    sub.add_parser("upgrade").set_defaults(run=lambda a: upgrade())
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    try:
        args.run(args)
    except FAILURES as exc:
        print(f"cairn: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
