"""
Send measured usage to AgentHive, so it stops grading its own homework.

:mod:`traces` reads what the harness billed. This posts it. The split is
deliberate: reading is pure and testable against fixtures, sending needs
credentials and a network, and mixing the two would make the part that
matters hard to verify.

What gets sent is counts and identifiers - never prompt text, paths or
titles; :mod:`traces` has nowhere to put those and this module adds
nothing. The server re-checks that on arrival rather than trusting it,
because a client-side guarantee is only as good as the client.

Nothing here is required for AgentHive to work. It is the measurement
path, and a session must never fail because measurement did.
"""

from __future__ import annotations

import json
import os
import pathlib
import time

from . import traces
from .client import AgentHiveConfigError, AgentHiveError, get_config, request

#: Don't re-send a session whose numbers have not moved. Transcripts are
#: append-only, so an unchanged size and mtime means an unchanged
#: session, and re-posting it would be pure noise.
_SEEN_NAME = "usage-sent.json"

#: Sessions per request. The endpoint caps at 100.
BATCH = 50


def _state_path() -> pathlib.Path:
    base = pathlib.Path(
        os.environ.get("AGENTHIVE_HOOK_STATE_DIR")
        or (pathlib.Path.home() / ".local" / "state" / "agenthive"))
    base.mkdir(parents=True, exist_ok=True)
    return base / _SEEN_NAME


def _load_seen() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_seen(seen: dict) -> None:
    # Keep the newest 2,000. Unbounded local state is how a measurement
    # feature turns into a disk complaint.
    trimmed = dict(sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:2000])
    try:
        _state_path().write_text(json.dumps(trimmed))
    except OSError:
        pass


def _signature(path: pathlib.Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return ""
    return f"{int(stat.st_mtime)}:{stat.st_size}"


def collect(force: bool = False, home: str = "", limit: int = 200) -> list[dict]:
    """Measured usage for sessions whose transcripts changed since last time."""
    seen = {} if force else _load_seen()
    reports = []
    for path in traces.discover(home=home, limit=limit):
        signature = _signature(path)
        if not signature:
            continue
        if seen.get(str(path)) == signature:
            continue
        report = traces.read_session(path)
        if report:
            report["_path"] = str(path)
            report["_signature"] = signature
            reports.append(report)
    return reports


def send(reports: list[dict]) -> dict:
    """Post reports to AgentHive and remember what went.

    Only sessions the server accepted are marked sent, so a failed run
    is retried next time rather than silently skipped.
    """
    if not reports:
        return {"sent": 0, "batches": 0, "unpriced": 0}

    try:
        _, _, team_id = get_config()
    except AgentHiveConfigError:
        return {"sent": 0, "batches": 0, "unpriced": 0, "error": "not configured"}

    seen = _load_seen()
    sent = batches = unpriced = 0

    for start in range(0, len(reports), BATCH):
        chunk = reports[start:start + BATCH]
        payload = [{k: v for k, v in r.items() if not k.startswith("_")}
                   for r in chunk]
        try:
            result = request("POST", f"/teams/{team_id}/usage",
                             {"sessions": payload})
        except AgentHiveError:
            # Leave the rest unmarked; a later run picks them up.
            break
        batches += 1
        sent += int(result.get("stored") or 0)
        unpriced += int(result.get("unpriced") or 0)
        for report in chunk:
            seen[report["_path"]] = report["_signature"]

    _save_seen(seen)
    return {"sent": sent, "batches": batches, "unpriced": unpriced}


def report(force: bool = False, home: str = "") -> dict:
    """Collect and send in one call. Never raises.

    Called from the session-end hook, where an exception would surface
    as a broken session for something the user did not ask for.
    """
    started = time.time()
    try:
        result = send(collect(force=force, home=home))
    except Exception as exc:  # noqa: BLE001
        return {"sent": 0, "error": type(exc).__name__}
    result["seconds"] = round(time.time() - started, 2)
    return result
