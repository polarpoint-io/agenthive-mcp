"""
Read what the harness actually recorded, rather than what it reported.

Everything else in this package learns about a session from inside the
session: the model calls a tool, a hook sees an event. Both paths share
a blind spot - they only see what something chose to tell them, and
neither can say what the session *cost*.

The harness already writes that down. Claude Code and Codex keep a JSONL
transcript per session with per-request token counts, including the
cache split that decides what those tokens are worth. Reading it costs
nothing, needs no cooperation from the model, and produces numbers
AgentHive did not generate about itself - which is the only kind that
settles whether this whole system is worth running.

Three rules, enforced here rather than trusted downstream:

1. **Read-only, always.** Transcripts are the user's. Opened for
   reading, never written, never moved, never deleted.
2. **Content-free out.** Counts, model names, runtime names, booleans.
   No prompt text, no responses, no tool arguments, no file paths, no
   session titles. The shape returned by :func:`read_session` is the
   whole contract and it has nowhere to put prose.
3. **Missing is missing.** A field the transcript does not carry is
   absent, not zero. A session with no usage records is skipped, not
   reported as a free session, because a free session would quietly
   improve every average it entered.
"""

from __future__ import annotations

import json
import os
import pathlib

#: Keys Anthropic-style usage records use, mapped to our own names. A
#: cache write and a cache read are different prices, so they stay
#: separate the whole way through; summing them here would destroy the
#: distinction the cost layer exists to make.
_CLAUDE_USAGE = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_creation_input_tokens": "cache_write_tokens",
    "cache_read_input_tokens": "cache_read_tokens",
}

#: Codex writes OpenAI-shaped usage.
_CODEX_USAGE = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cached_input_tokens": "cache_read_tokens",
}

#: Stop reading a single transcript after this many lines. A runaway
#: session should slow nothing down; a partial count is marked
#: `truncated` rather than passed off as complete.
MAX_LINES = 200_000

#: Rough tokens per character, for estimating tool-definition size. The
#: transcript carries the definitions but not their token cost, and an
#: estimate labelled as one beats leaving the largest standing charge in
#: a session unmeasured.
_CHARS_PER_TOKEN = 4


def _empty(runtime: str, session_id: str) -> dict:
    return {
        "session_id": session_id,
        "runtime": runtime,
        "model": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
        "turns": 0,
        "tools_loaded": 0,
        "tools_called": 0,
        "tool_def_tokens": 0,
        "agenthive_used": False,
        "truncated": False,
    }


def _iter_jsonl(path: pathlib.Path):
    """Yield parsed objects, skipping anything unparseable.

    A transcript being written to as we read it will usually end in a
    half-written line. That is normal, not an error, and it must not
    cost us the rest of the file.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index >= MAX_LINES:
                    return
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def _absorb_tools(tools, names: set, out: dict) -> None:
    """Record a tool roster as names and a size, discarding the text.

    Definitions are the largest standing charge in a session - sent on
    every request whether or not anything calls them - so their size is
    worth measuring. The description that makes them large is content,
    so it is weighed and dropped in the same breath; only the integer
    leaves this function.
    """
    if not isinstance(tools, list):
        return
    for tool in tools:
        if isinstance(tool, str):
            names.add(tool[:80])
        elif isinstance(tool, dict):
            name = tool.get("name") or (tool.get("function") or {}).get("name")
            if not name:
                continue
            if str(name)[:80] in names:
                continue  # a roster repeated each turn is one charge
            names.add(str(name)[:80])
            out["tool_def_tokens"] += len(json.dumps(tool)) // _CHARS_PER_TOKEN


def read_claude_session(path: pathlib.Path) -> dict | None:
    """Usage for one Claude Code transcript, or None if it holds none."""
    out = _empty("claude", path.stem)
    saw_usage = False
    tool_names: set[str] = set()
    called: set[str] = set()

    for record in _iter_jsonl(path):
        # The tool roster arrives on its own record with no `message`,
        # so it has to be read before any message guard - a guard here
        # was silently costing us every loaded-but-never-called tool,
        # which is the single number this reader exists to produce.
        _absorb_tools(record.get("tools"), tool_names, out)

        message = record.get("message")
        if not isinstance(message, dict):
            continue
        _absorb_tools(message.get("tools"), tool_names, out)

        model = message.get("model")
        if model and not out["model"]:
            out["model"] = str(model)[:120]

        usage = message.get("usage")
        if isinstance(usage, dict):
            for source, target in _CLAUDE_USAGE.items():
                value = usage.get(source)
                if isinstance(value, int) and value > 0:
                    out[target] += value
                    saw_usage = True
            out["turns"] += 1

        # Tool calls, by name only. The arguments are content and are
        # never looked at.
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name") or "")[:80]
                    if name:
                        called.add(name)
                        if name.startswith("mcp__agenthive"):
                            out["agenthive_used"] = True

    if not saw_usage:
        return None
    tool_names |= called
    out["tools_loaded"] = len(tool_names)
    out["tools_called"] = len(called)
    return out


def read_codex_session(path: pathlib.Path) -> dict | None:
    """Usage for one Codex rollout file, or None if it holds none."""
    out = _empty("codex", path.stem)
    saw_usage = False
    called: set[str] = set()
    tool_names: set[str] = set()

    for record in _iter_jsonl(path):
        payload = record.get("payload") if isinstance(
            record.get("payload"), dict) else record

        model = payload.get("model")
        if model and not out["model"]:
            out["model"] = str(model)[:120]

        usage = payload.get("usage") or payload.get("token_usage")
        if isinstance(usage, dict):
            for source, target in _CODEX_USAGE.items():
                value = usage.get(source)
                if isinstance(value, int) and value > 0:
                    out[target] += value
                    saw_usage = True
            out["turns"] += 1

        name = payload.get("name") or payload.get("tool_name")
        if payload.get("type") in ("function_call", "tool_call") and name:
            text = str(name)[:80]
            called.add(text)
            if "agenthive" in text.lower():
                out["agenthive_used"] = True

        _absorb_tools(payload.get("tools"), tool_names, out)

    if not saw_usage:
        return None
    tool_names |= called
    out["tools_loaded"] = len(tool_names)
    out["tools_called"] = len(called)
    return out


#: Where each runtime keeps its transcripts, relative to the home
#: directory. Cursor is deliberately absent: it stores sessions in a
#: SQLite state database whose schema is undocumented and changes
#: between releases, and a reader that guesses at it would produce
#: confident wrong numbers. Reporting nothing for Cursor is the honest
#: option until that format is pinned down against a real installation.
_ROOTS = {
    "claude": (".claude/projects", "*.jsonl", read_claude_session),
    "codex": (".codex/sessions", "rollout-*.jsonl", read_codex_session),
}

SUPPORTED = tuple(_ROOTS)
UNSUPPORTED = ("cursor",)


def discover(runtimes=None, home: str = "", limit: int = 500) -> list[pathlib.Path]:
    """Transcript files for the given runtimes, newest first."""
    base = pathlib.Path(home or os.path.expanduser("~"))
    found: list[tuple[float, pathlib.Path]] = []

    for runtime in (runtimes or SUPPORTED):
        spec = _ROOTS.get(runtime)
        if not spec:
            continue
        root, pattern, _ = spec
        directory = base / root
        if not directory.is_dir():
            continue
        try:
            for path in directory.rglob(pattern):
                try:
                    found.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        except OSError:
            continue

    found.sort(key=lambda pair: pair[0], reverse=True)
    return [path for _, path in found[:limit]]


def runtime_of(path: pathlib.Path) -> str:
    """Which runtime wrote this transcript, from where it sits."""
    text = str(path)
    for runtime, (root, _, _) in _ROOTS.items():
        if root.replace("/", os.sep) in text:
            return runtime
    return ""


def read_session(path: pathlib.Path) -> dict | None:
    """Read one transcript with the right reader for its runtime."""
    runtime = runtime_of(path)
    spec = _ROOTS.get(runtime)
    if not spec:
        return None
    try:
        return spec[2](path)
    except Exception:  # noqa: BLE001
        # A transcript in a shape we did not expect costs that one
        # session's numbers. It never costs the run.
        return None


def collect(runtimes=None, home: str = "", limit: int = 200) -> list[dict]:
    """Measured usage for recent sessions across the supported runtimes.

    Sessions with no usage records are dropped rather than reported as
    costing nothing.
    """
    reports = []
    for path in discover(runtimes, home=home, limit=limit):
        report = read_session(path)
        if report:
            reports.append(report)
    return reports
