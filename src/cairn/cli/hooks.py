# Stdlib only, and nothing a hook may not need: every harness hook runs this, on every Bash command and file read.
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from ..gitremote import remote_of
from .config import fetch, home, local_port, proven_token, remote, write_private

CACHE_MAX_AGE = 7 * 86400
REFRESH_EVERY = 300  # seconds between a session's checks for changed instructions
START_BUDGET, AREA_BUDGET, SUBAGENT_BUDGET = 8000, 3000, 6000
START_PARTS = 4  # session and subagent starts run this many hooks, each with its own budget under the harness's cap
MAX_COMMAND = 4000  # a rule's pattern sees this much of a command, so a slow one stays bounded
SUBAGENT = ("You are a subagent: what you add to Cairn is kept as a draft for the session that spawned you to "
            "promote. Report what you learned in your final message too.\n\n")
REFRESHED = "Cairn's standing instructions changed during this session; each page below replaces its earlier copy.\n\n"
CLEARED = "Cairn's standing instructions changed during this session: none are flagged now."
ENTERED = "You're now working in a repo Cairn has a page for. Its rules and status:\n\n"
DRAFTS = ("Subagents added these to Cairn as drafts, kept out of search and injection until you decide. Review them "
          "with the cairn-drafts skill: promote what is worth keeping, archive the rest.\n")
FILE_TOOLS = ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit")
CAIRN_WRITES = ("mcp__cairn__write", "mcp__cairn__page")
_REF = re.compile(r"\b[a-z][a-z0-9-]{0,31}:[en]\d+\b")


def entry(argv: list[str]) -> int:
    def arg(name: str) -> int | None:
        return int(argv[argv.index(name) + 1]) if name in argv else None

    try:
        given = read_input()
    except ValueError:  # the event is unknown, so say only what fits any event
        emit({"systemMessage": "Cairn: hook input is not valid JSON"})
        return 0
    emit(run(arg("--budget") or START_BUDGET, given, arg("--part"), arg("--parts") or 1))
    return 0


def read_input() -> dict[str, Any]:
    """The harness's event, or {} when run by hand."""
    data: dict[str, Any] = {} if sys.stdin.isatty() else json.loads(sys.stdin.buffer.read() or b"{}")
    return data


def emit(hook: dict[str, Any]) -> None:
    if hook:
        print(json.dumps(hook))


def run(budget: int, given: dict[str, Any], part: int | None = None, parts: int = 1) -> dict[str, Any]:
    event = given.get("hook_event_name") or "SessionStart"
    if event in ("SessionStart", "SubagentStart"):
        return _start(budget, given, event, part, parts)  # falls back to the cached copy itself
    out: dict[str, Any] = {}
    try:  # a broken hook must not break the session
        if event == "SubagentStop":
            _subagent_done(given)
        elif event == "PreToolUse":
            out = _before_tool(given)
        elif event == "PostToolUse":
            out = _after_tool(given)
        elif event == "UserPromptSubmit":
            out = _prompt(budget, given)
        if event != "SubagentStop" and not given.get("agent_id") and (drafts := _take_drafts(given)):
            out = out or _hook(event, "")
            said = out["hookSpecificOutput"].get("additionalContext")
            out["hookSpecificOutput"]["additionalContext"] = f"{said}\n\n{drafts}" if said else drafts
    except Exception:  # noqa: BLE001
        pass
    return out


def _start(budget: int, given: dict[str, Any], event: str, part: int | None, parts: int) -> dict[str, Any]:
    marker, subagent, agent = _marker(given), event == "SubagentStart", given.get("agent_id")
    lead = not part  # the whole block, or the first of the parts: it alone keeps the session's records and speaks
    where = _remote(given)
    cache = home() / "cache" / ("inject.json" if lead else f"inject-{part}.json")
    request = {"budget": SUBAGENT_BUDGET if subagent else budget, "remote": where,
               "audience": "subagent" if subagent else "main"}
    if part is not None:
        request |= {"part": part, "parts": parts}
    try:
        answer = _api("/inject", request, time.monotonic() + 4.0, start=True)
        if answer is None:
            return _hook(event, "") if lead else {}
        status, body = answer
        if status == 200:
            text: str = body["text"]
            same = False
            if marker is not None:
                if not subagent:
                    record = marker if lead else marker.with_name(f"{marker.name}.part{part}")
                    changed, gone, now = _pages_changed(record, body["pages"])
                    same = not changed and not gone
                    write_private(record, json.dumps(now))
                if lead:
                    _clean_old(marker.parent)
                    if not subagent and given.get("source") != "resume":  # compaction drops the briefings shown
                        _seen(marker).unlink(missing_ok=True)
                    _cache_actions(marker, "subagent" if subagent else "main", body["actions"], replace=True)
                    if where:  # this start already briefed the repo it runs in
                        _first(marker, f"area {agent} {where}")
            if not subagent:
                write_private(cache, json.dumps(body))
            # A resumed session still holds the context it was given, so only send it again if it changed.
            text = "" if same and given.get("source") == "resume" else text
            if subagent and lead:
                text = SUBAGENT + text
            return _hook(event, text) if text or lead else {}
        if status in (401, 403):
            cache.unlink(missing_ok=True)
            return _hook(event, "", "Cairn: credentials rejected; run cairn remote add") if lead else {}
        reason = f"server error {status}"
    except Exception as exc:  # noqa: BLE001
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        reason = "timed out" if timed_out else "server unreachable"
    try:
        fresh = cache.stat().st_mtime > time.time() - CACHE_MAX_AGE
        cached: str | None = json.loads(cache.read_text())["text"] if fresh else None
    except Exception:  # noqa: BLE001
        cached = None
    if not lead:
        return _hook(event, cached) if cached else {}
    if subagent:  # the user already heard at session start
        return _hook(event, SUBAGENT + (cached or ""))
    if cached is None:
        return _hook(event, "", f"Cairn: {reason}; no cached context")
    return _hook(event, cached, f"Cairn: {reason}; showing cached context")


def _prompt(budget: int, given: dict[str, Any]) -> dict[str, Any]:
    marker = _marker(given)
    if marker is None:
        return {}
    said = []
    deadline = time.monotonic() + 2.0
    if not _touched_within(marker, REFRESH_EVERY):
        with contextlib.suppress(OSError):  # throttles the next prompts even if this check fails
            marker.touch(0o600)
        request = {"budget": budget, "remote": _remote(given)}
        answer = _api("/inject", request | {"only": []}, deadline)  # the page digests alone
        if answer and answer[0] == 200:
            changed, gone, now = _pages_changed(marker, answer[1]["pages"])
            # Only the pages that changed, so a refresh stays within one hook however many pages are flagged.
            pages = _api("/inject", request | {"only": changed}, deadline) if changed else (200, {"text": ""})
            if (changed or gone) and pages and pages[0] == 200:
                gone_line = f"No longer sent: {', '.join(gone)}." if gone else ""
                said.append(REFRESHED + "\n\n".join(t for t in (pages[1]["text"], gone_line) if t) if now else CLEARED)
                _cache_actions(marker, "main", answer[1]["actions"], replace=True)
                write_private(marker, json.dumps(now))
    return _hook("UserPromptSubmit", "\n\n".join(said)) if said else {}


def _before_tool(given: dict[str, Any]) -> dict[str, Any]:
    tool, tool_input = given.get("tool_name"), given.get("tool_input") or {}
    marker = _marker(given)
    if tool != "Bash" or marker is None:
        return {}
    command, agent = str(tool_input.get("command", ""))[:MAX_COMMAND], given.get("agent_id")
    try:
        rules = json.loads(_actions(marker).read_text()).get("subagent" if agent else "main", {}).values()
    except (OSError, ValueError, AttributeError):
        return {}
    due = [r for r in rules if any(matches(p, command) for p in r["actions"])
           and _first(marker, f"rule {agent} {r['ref']}")]
    if not due:
        return {}
    text = "Cairn rules for this command:\n" + "\n".join(
        f"- {r['ref']}: {r['title']}" + (f" — {r['body']}" if r["body"] else "") for r in due)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}


def _after_tool(given: dict[str, Any]) -> dict[str, Any]:
    marker, tool, agent = _marker(given), given.get("tool_name", ""), given.get("agent_id")
    if marker is None:
        return {}
    deadline = time.monotonic() + 1.0
    if tool in CAIRN_WRITES:
        refs = sorted(set(_REF.findall(json.dumps(given.get("tool_response")))))
        if refs:
            _api("/stamp", {"refs": refs, "session": given["session_id"], "agent": agent}, deadline)
        return {}
    tool_input = given.get("tool_input") or {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    where = remote_of(path) if tool in FILE_TOOLS and path else None
    if not where or not _first(marker, f"area {agent} {where}"):
        return {}
    audience = "subagent" if agent else "main"
    answer = _api("/inject", {"budget": AREA_BUDGET, "remote": where, "audience": audience, "area_only": True},
                  deadline)
    if answer is None or answer[0] != 200 or not answer[1]["text"]:
        return {}
    _cache_actions(marker, audience, answer[1]["actions"], replace=False)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": ENTERED + answer[1]["text"]}}


def _subagent_done(given: dict[str, Any]) -> None:
    marker, agent = _marker(given), given.get("agent_id")
    if marker is None or not agent:
        return
    from urllib.parse import urlencode  # only here: the other hooks never build a query

    answer = _api(f"/drafts?{urlencode({'session': given['session_id'], 'agent': agent})}", None,
                  time.monotonic() + 2.0)
    if answer and answer[0] == 200 and answer[1]:
        lines = "".join(f"- {d['ref']} {d['type']} on {d['page']}: {d['title']}\n" for d in answer[1])
        with os.fdopen(os.open(_pending(marker), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
            f.write(lines)


def _take_drafts(given: dict[str, Any]) -> str:
    marker = _marker(given)
    if marker is None:
        return ""
    taken = _pending(marker).with_name(f"{_pending(marker).name}.{os.getpid()}")
    try:  # a rename hands the list to exactly one hook
        _pending(marker).rename(taken)
    except OSError:
        return ""
    lines = taken.read_text()
    taken.unlink(missing_ok=True)
    return DRAFTS + lines if lines else ""


def matches(pattern: str, command: str) -> bool:
    try:
        return re.search(pattern, command) is not None
    except re.error:
        return False


def _api(path: str, payload: dict[str, Any] | None, deadline: float, start: bool = False) -> tuple[int, Any] | None:
    if port := local_port():
        if start:
            from . import local  # only session starts may start the server

            local.ensure_running(port, min(3.0, deadline - time.monotonic()))
        found: tuple[str, str] | None = (f"http://127.0.0.1:{port}",
                                         proven_token(port, max(0.2, deadline - time.monotonic())))
    else:
        found = remote()
    if found is None:
        return None
    return fetch(f"{found[0]}/api/v1{path}", payload, found[1], timeout=max(0.2, deadline - time.monotonic()))


def _remote(given: dict[str, Any]) -> str | None:
    return remote_of(given.get("cwd") or os.getcwd())


def _hook(event: str, context: str, message: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    if message:
        out["systemMessage"] = message
    return out


def _marker(given: dict[str, Any]) -> Path | None:
    session = given.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    return home() / "cache" / f"session-{hashlib.sha256(session.encode()).hexdigest()[:32]}"


def _seen(marker: Path) -> Path:
    return marker.with_name(marker.name + ".seen")


def _actions(marker: Path) -> Path:
    return marker.with_name(marker.name + ".actions.json")


def _pending(marker: Path) -> Path:
    return marker.with_name(marker.name + ".drafts")


def _first(marker: Path, key: str) -> bool:
    # True the first time this session sees key; parallel hooks append, so a race shows a briefing twice at worst.
    seen = _seen(marker)
    with contextlib.suppress(OSError):
        if key in seen.read_text().splitlines():
            return False
    with contextlib.suppress(OSError):
        seen.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(seen, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
            f.write(key + "\n")
    return True


def _cache_actions(marker: Path, audience: str, rules: list[dict[str, Any]], replace: bool) -> None:
    try:
        cached = json.loads(_actions(marker).read_text())
    except (OSError, ValueError):
        cached = {}
    cached[audience] = ({} if replace else cached.get(audience, {})) | {r["ref"]: r for r in rules}
    with contextlib.suppress(OSError):
        write_private(_actions(marker), json.dumps(cached))


def _touched_within(path: Path, seconds: float) -> bool:
    try:
        return path.stat().st_mtime > time.time() - seconds
    except OSError:
        return False


def _pages_changed(record: Path, pages: list[dict[str, str]]) -> tuple[list[str], list[str], dict[str, list[str]]]:
    # Against the pages this session was last sent: the keys new or changed, and the labels no longer sent.
    now = {p["key"]: [p["label"], p["digest"]] for p in pages}
    try:
        before = json.loads(record.read_text())
    except (OSError, ValueError):
        before = None
    if not isinstance(before, dict):  # nothing recorded yet, or a record from an older version
        return list(now), [], now
    return [k for k, v in now.items() if before.get(k) != v], [v[0] for k, v in before.items() if k not in now], now


def _clean_old(folder: Path) -> None:
    for old in folder.glob("session-*"):
        with contextlib.suppress(OSError):  # another hook may be cleaning up too
            if old.stat().st_mtime < time.time() - CACHE_MAX_AGE:
                old.unlink()
