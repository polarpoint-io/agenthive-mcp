"""The trace reader has to be right about money and silent about content.

These tests pin both: the cache split survives (because it decides the
price), and nothing resembling prompt text can reach the output shape.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest

from agenthive_mcp import traces


def _write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def _claude_home(tmp_path, records, name="sess-a.jsonl"):
    _write(tmp_path / ".claude" / "projects" / "repo" / name, records)
    return tmp_path


CLAUDE_RECORDS = [
    {"tools": [{"name": "Read", "description": "x" * 400},
               {"name": "Bash", "description": "y" * 400},
               {"name": "mcp__agenthive__retrieve_context", "description": "z" * 400}]},
    {"message": {"model": "claude-opus-5-20251101", "role": "assistant",
                 "usage": {"input_tokens": 100, "output_tokens": 50,
                           "cache_creation_input_tokens": 2000,
                           "cache_read_input_tokens": 18000},
                 "content": [{"type": "tool_use", "name": "Read",
                              "input": {"file_path": "/home/surj/secret.txt"}}]}},
    {"message": {"model": "claude-opus-5-20251101", "role": "assistant",
                 "usage": {"input_tokens": 20, "output_tokens": 300,
                           "cache_read_input_tokens": 20000},
                 "content": [{"type": "tool_use",
                              "name": "mcp__agenthive__retrieve_context",
                              "input": {"anchor": "deploys"}}]}},
]


def test_claude_sums_each_token_kind_separately(tmp_path):
    home = _claude_home(tmp_path, CLAUDE_RECORDS)
    (report,) = traces.collect(home=str(home))

    assert report["input_tokens"] == 120
    assert report["output_tokens"] == 350
    # The split is the point: these must not be folded together.
    assert report["cache_write_tokens"] == 2000
    assert report["cache_read_tokens"] == 38000
    assert report["turns"] == 2


def test_claude_detects_agenthive_and_counts_unused_tools(tmp_path):
    home = _claude_home(tmp_path, CLAUDE_RECORDS)
    (report,) = traces.collect(home=str(home))

    assert report["agenthive_used"] is True
    assert report["tools_loaded"] == 3
    assert report["tools_called"] == 2      # Bash was loaded, never called
    assert report["tool_def_tokens"] > 0


def test_report_carries_no_content(tmp_path):
    """The strongest guarantee here: nothing readable gets out.

    The fixture plants a file path and an anchor string inside tool
    arguments. Neither may appear anywhere in the serialized report.
    """
    home = _claude_home(tmp_path, CLAUDE_RECORDS)
    (report,) = traces.collect(home=str(home))
    blob = json.dumps(report)

    assert "secret.txt" not in blob
    assert "/home/surj" not in blob
    assert "deploys" not in blob
    assert "description" not in blob
    # Only these keys, ever.
    assert set(report) == set(traces._empty("claude", "x"))


def test_session_without_usage_is_dropped_not_zeroed(tmp_path):
    """A session reported as free would improve every average it entered."""
    home = _claude_home(tmp_path, [{"message": {"role": "user"}}])
    assert traces.collect(home=str(home)) == []


def test_half_written_final_line_does_not_lose_the_file(tmp_path):
    path = tmp_path / ".claude" / "projects" / "r" / "s.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(CLAUDE_RECORDS[1]) + "\n" + '{"message": {"usa')

    (report,) = traces.collect(home=str(tmp_path))
    assert report["cache_read_tokens"] == 18000


def test_codex_maps_cached_input_to_cache_read(tmp_path):
    _write(tmp_path / ".codex" / "sessions" / "2026" / "rollout-1.jsonl", [
        {"payload": {"model": "gpt-5", "usage": {
            "input_tokens": 500, "output_tokens": 80, "cached_input_tokens": 9000}}},
        {"payload": {"type": "function_call", "name": "shell"}},
    ])
    (report,) = traces.collect(home=str(tmp_path))

    assert report["runtime"] == "codex"
    assert report["model"] == "gpt-5"
    assert report["cache_read_tokens"] == 9000
    assert report["tools_called"] == 1


def test_cursor_is_declared_unsupported_rather_than_guessed(tmp_path):
    """Reporting nothing beats reporting a confident wrong number."""
    assert "cursor" in traces.UNSUPPORTED
    assert "cursor" not in traces.SUPPORTED
    assert traces.discover(["cursor"], home=str(tmp_path)) == []


def test_missing_home_directories_are_not_an_error(tmp_path):
    assert traces.collect(home=str(tmp_path / "nowhere")) == []


def test_unreadable_transcript_costs_only_itself(tmp_path):
    home = _claude_home(tmp_path, CLAUDE_RECORDS, name="good.jsonl")
    bad = home / ".claude" / "projects" / "repo" / "bad.jsonl"
    bad.write_text("not json at all\nstill not json\n")

    assert len(traces.collect(home=str(home))) == 1


@pytest.mark.parametrize("name", ["input_tokens", "output_tokens",
                                   "cache_write_tokens", "cache_read_tokens"])
def test_every_priced_kind_is_present_in_the_shape(name):
    assert name in traces._empty("claude", "s")
