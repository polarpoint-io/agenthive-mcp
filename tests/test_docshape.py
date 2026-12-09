"""docshape.py - opt-in, retrieval-oriented shaping for import-docs - and the
cli flags that switch it on. Defaults must leave the legacy plan untouched."""
import os
import sys
from collections import Counter

import pytest
from fake_agenthive import FakeAgentHive

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agenthive_mcp import cli, docimport, docshape
from agenthive_mcp.docshape import ImportOptions

TOKEN = "test-token-abc123"
TEAM_ID = "team-xyz"

LONG = "Restart the service and watch the logs for a clean start. " * 3  # > 40 chars

RUNBOOK = f"""---
title: 'RB - Widget Down'
tags:
  - runbook
  - widget
confluence_properties:
  Service: widget
  Alert-Name: WidgetDown
---

# RB — Widget: Service unavailable

The widget service is not answering. {LONG}

!!! note "AI Agent Runbook Format"
    This note is about the document, not the incident.

---

## Alert Match

| Field | Value |
|---|---|
| Alert name | `WidgetDown` |

## Quick Summary

Widget is a small service. Restart it. {LONG}

---

## WHAT

___

{LONG}

## HOW

### 1. Confirm the alert {{#confirm}}

{LONG}

### 2. **Diagnose**

```bash
# a comment that is not a heading
kubectl get pods
```

{LONG}

## References

- [Other](other.md)
"""


@pytest.fixture()
def fake_server():
    server = FakeAgentHive(token=TOKEN, team_id=TEAM_ID)
    try:
        yield server
    finally:
        server.close()


@pytest.fixture()
def env(fake_server, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTHIVE_URL", fake_server.base_url)
    monkeypatch.setenv("AGENTHIVE_TOKEN", TOKEN)
    monkeypatch.setenv("AGENTHIVE_TEAM_ID", TEAM_ID)
    monkeypatch.setenv("AGENTHIVE_HOOK_STATE_DIR", str(tmp_path / "state"))
    return fake_server


def write(path, name, text):
    full = path / name
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text)
    return full


def titles(sections):
    return [s.title for s in sections]


# ---- defaults are unchanged ---------------------------------------------

def test_default_options_shape(tmp_path):
    """Shaping is the default now, and the reason is retrieval.

    The legacy shape produced path-prefixed titles and links pointing at
    file paths, which are not titles and therefore connect nothing. An
    import in that shape is close to unfindable, and leaving the fix
    behind an option meant it needed someone who already knew the
    default was wrong.
    """
    assert ImportOptions().shaping

    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    (default,) = [s for s in docimport.plan(str(tmp_path))][:1]
    assert "runbooks/" not in default.title
    assert ".md" not in default.title


def test_legacy_options_reproduce_the_old_plan_exactly(tmp_path):
    """ImportOptions.legacy() is byte-for-byte the pre-1.13 shape.

    Kept so an existing import can be reproduced rather than only
    improved - changing the default must not strand anyone mid-migration.
    """
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    legacy = docimport.plan(str(tmp_path), options=ImportOptions.legacy())

    assert not ImportOptions.legacy().shaping
    assert all(s.title.startswith("runbooks/") for s in legacy)
    assert all(s.links == [] for s in legacy)  # cli falls back to [source]


# ---- text clean-up ------------------------------------------------------

def test_clean_heading_strips_anchor_bold_numbering_and_trailing_colon():
    assert docshape.clean_heading("2. **Diagnose** {#diagnose}") == "Diagnose"
    assert docshape.clean_heading("Step 2: Restart `agent`:") == "Restart agent"


def test_clean_doc_title_drops_the_rb_kb_prefix():
    assert docshape.clean_doc_title("RB - Velociraptor Down") == "Velociraptor Down"
    assert docshape.clean_doc_title("KB \u2014 DORA metrics") == "DORA metrics"
    assert docshape.clean_doc_title("Keyboard shortcuts") == "Keyboard shortcuts"


def test_clean_body_removes_thematic_breaks_but_not_inside_code():
    body = "intro\n\n---\n\n___\n\n```\n---\nkeep\n```\n\nend\n\n---"
    cleaned = docshape.clean_body(body)
    assert "\n---\n" in cleaned          # the one inside the fence survives
    assert cleaned.count("---") == 1
    assert "___" not in cleaned
    assert not cleaned.endswith("---")


def test_is_admonition_only():
    assert docshape.is_admonition_only('!!! note "x"\n    some text\n\n    more')
    assert not docshape.is_admonition_only('!!! note\n    text\n\nreal content')
    assert not docshape.is_admonition_only("plain")


# ---- splitting ----------------------------------------------------------

def test_split_parts_h2_keeps_deeper_headings_in_the_body():
    parts = docshape.split_parts("# T\nintro\n## A\na\n### A1\nx\n## B\nb", 2)
    assert [(p.level, p.heading) for p in parts] == [(0, ""), (1, "T"), (2, "A"), (2, "B")]
    assert "### A1" in parts[2].body


def test_split_parts_records_breadcrumbs_for_every_level():
    parts = docshape.split_parts("# T\n## A\n### A1\nx\n", 6)
    leaf = parts[-1]
    assert leaf.heading == "A1" and leaf.crumbs == ("T", "A")


def test_split_parts_ignores_headings_inside_fences():
    parts = docshape.split_parts("## A\n```\n# not a heading\n```\n", 6)
    assert [p.heading for p in parts] == ["", "A"]


def test_adaptive_split_only_divides_oversized_sections():
    text = "## Big\n" + "### One\n" + "a" * 50 + "\n### Two\n" + "b" * 50 + "\n## Small\n" + "c" * 10
    parts = docshape.split_adaptive(text, 2, max_chars=80)
    assert [(p.heading, p.crumbs) for p in parts if p.heading] == [
        ("One", ("Big",)), ("Two", ("Big",)), ("Small", ())]
    unsplit = docshape.split_adaptive(text, 2, max_chars=0)
    assert [p.heading for p in unsplit if p.heading] == ["Big", "Small"]


# ---- shaped plan --------------------------------------------------------

def sections_only(**kw):
    """Options with every hub/link behaviour off.

    `__post_init__` couples these: doc_nodes, whole_doc_under and
    link_docs each force doc titles, and the last two force doc_nodes
    back on. A test about one rule has to switch off all three or it is
    quietly testing the defaults instead. Naming that here means the
    next default change does not break these tests again.
    """
    kw.setdefault("doc_nodes", False)
    kw.setdefault("whole_doc_under", 0)
    kw.setdefault("link_docs", False)
    return ImportOptions(**kw)


def shaped(tmp_path, **kw):
    """Plan with explicit options.

    `whole_doc_under` defaults to 0 here so a test asking for hub plus
    sections gets them: the shared fixture is short, and the real
    default would (correctly) collapse it into a single node.
    """
    stats = Counter()
    opts = sections_only(**kw)
    return docimport.plan(str(tmp_path), only_tags=["runbook"], options=opts, stats=stats), stats


def test_h2_split_with_doc_titles_and_hub_node(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    secs, stats = shaped(tmp_path, split="h2", strip_markup=True, drop_boilerplate=True,
                         doc_nodes=True)
    assert titles(secs) == ["Widget Down", "Widget Down \u2014 WHAT", "Widget Down \u2014 HOW"]
    hub = secs[0]
    assert hub.kind == "doc"
    assert "The widget service is not answering" in hub.body
    assert "Widget is a small service" in hub.body          # Quick Summary merged in
    assert "AI Agent Runbook Format" not in hub.body         # intro admonition dropped
    assert "Alert: WidgetDown" in hub.body and "Service: widget" in hub.body
    assert "Sections: WHAT; HOW" in hub.body
    assert hub.body.rstrip().endswith("Source: runbooks/rb-widget-down.md")
    assert stats["boilerplate_heading"] == 2   # Alert Match, References
    assert stats["merged_into_doc_node"] == 1


def test_sections_link_to_the_hub_by_its_exact_title(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    secs, _ = shaped(tmp_path, split="h2", doc_nodes=True)
    known = {s.title.strip().lower() for s in secs}
    for s in secs[1:]:
        assert s.links[0] == "Widget Down"
        assert s.links[0].lower() in known            # what retrieval.build_graph needs
        assert s.links[-1] == "runbooks/rb-widget-down.md"


def test_body_has_breadcrumb_no_trailing_rules_and_no_markup_in_titles(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    secs, _ = shaped(tmp_path, split="all", strip_markup=True, drop_boilerplate=True,
                     title_style="doc")
    by_title = {s.title: s for s in secs}
    confirm = by_title["Widget Down \u2014 HOW \u203a Confirm the alert"]
    assert confirm.body.startswith("Widget Down \u203a HOW \u203a Confirm the alert\n\n")
    assert "Diagnose" in " ".join(by_title)           # bold and number stripped
    assert not any("{#" in t or "**" in t for t in by_title)
    assert not any(s.body.rstrip().endswith("---") for s in secs)


def test_path_style_keeps_path_titles_even_when_cleaning(tmp_path):
    """title_style="path" is still available, and still does what it says.

    No longer the default - path titles are what made imported nodes
    hard to find - but an explicit request for it must keep working.
    """
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    # split="all" so H3s are their own sections: "Diagnose" lives under
    # an H2, and the default split="h2" would (correctly) keep it there.
    secs, _ = shaped(tmp_path, strip_markup=True, title_style="path",
                     split="all")
    assert all(s.title.startswith("runbooks/rb-widget-down.md") for s in secs)
    assert any(s.title.endswith("Diagnose") for s in secs)


def test_drop_boilerplate_drops_admonition_only_sections(tmp_path):
    write(tmp_path, "a.md", "---\ntags: [kb]\n---\n# A\n## Tip\n!!! tip \"x\"\n    " + LONG
          + "\n## Real\n" + LONG)
    stats = Counter()
    # Path titles and no hub, so the assertion is about the admonition
    # rule alone rather than about everything else the defaults now do.
    secs = docimport.plan(str(tmp_path), only_tags=["kb"], stats=stats,
                          options=sections_only(drop_boilerplate=True,
                                                title_style="path"))
    assert [s.title for s in secs] == ["a.md \u2014 Real"]
    assert stats["admonition_only"] == 1


def test_exclude_tag_skips_whole_files_with_or_without_shaping(tmp_path):
    write(tmp_path, "t.md", f"---\ntags: [kb, template]\n---\n# T\n## S\n{LONG}")
    write(tmp_path, "k.md", f"---\ntags: [kb]\n---\n# K\n## S\n{LONG}")
    legacy = docimport.plan(str(tmp_path), only_tags=["kb"], exclude_tags=["template"])
    assert {s.source for s in legacy} == {"k.md"}
    stats = Counter()
    secs = docimport.plan(str(tmp_path), only_tags=["kb"], exclude_tags=["template"],
                          options=ImportOptions(split="h2"), stats=stats)
    assert {s.source for s in secs} == {"k.md"}
    assert stats["excluded_by_tag"] == 1


def test_short_documents_become_one_whole_document_node(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    secs, stats = shaped(tmp_path, split="h2", strip_markup=True, drop_boilerplate=True,
                         doc_nodes=True, whole_doc_under=10_000)
    assert titles(secs) == ["Widget Down"]
    assert "## WHAT" in secs[0].body and "## HOW" in secs[0].body
    assert stats["whole_document_nodes"] == 1


def test_whole_doc_under_zero_keeps_hub_plus_sections(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    secs, _ = shaped(tmp_path, split="h2", doc_nodes=True, whole_doc_under=0)
    assert len(secs) > 1


def test_duplicate_document_titles_are_made_unique(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    write(tmp_path, "runbooks/rb-widget-down-old.md", RUNBOOK)
    secs, stats = shaped(tmp_path, split="h2", doc_nodes=True)
    keys = [t.lower() for t in titles(secs)]
    assert len(keys) == len(set(keys))
    assert "Widget Down (rb-widget-down-old)" in titles(secs) or \
           "Widget Down (rb-widget-down)" in titles(secs)
    assert stats["title_disambiguated"] >= 1
    # every section still links to a hub that exists
    hubs = {s.title for s in secs if s.kind == "doc"}
    assert all(s.links[0] in hubs for s in secs if s.kind == "section")


def test_repeated_headings_in_one_document_get_distinct_titles(tmp_path):
    write(tmp_path, "a.md", f"---\ntags: [kb]\n---\n# A\n## Notes\n{LONG}\n## Notes\n{LONG} more")
    # Sections only: a hub node would be a third title and this test is
    # about two same-named headings not colliding with each other.
    secs = docimport.plan(str(tmp_path), only_tags=["kb"],
                          options=sections_only(title_style="doc"))
    keys = [t.lower() for t in titles(secs)]
    assert len(keys) == len(set(keys)) == 2


def test_link_docs_connects_hubs_of_documents_that_reference_each_other(tmp_path):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    write(tmp_path, "runbooks/other.md",
          f"---\ntitle: 'KB - Other Thing'\ntags: [runbook]\n---\n# Other\n## S\n{LONG}")
    secs, stats = shaped(tmp_path, split="h2", doc_nodes=True, link_docs=True)
    hub = next(s for s in secs if s.title == "Widget Down")
    assert "Other Thing" in hub.links
    assert hub.links[-1] == "runbooks/rb-widget-down.md"
    assert stats["doc_links"] == 1


def test_options_validate_their_choices():
    with pytest.raises(ValueError):
        ImportOptions(split="h9")
    with pytest.raises(ValueError):
        ImportOptions(title_style="nope")


def test_doc_nodes_imply_doc_titles():
    assert ImportOptions(doc_nodes=True).title_style == "doc"
    assert ImportOptions(whole_doc_under=100).doc_nodes


# ---- cli ----------------------------------------------------------------

def test_cli_default_still_posts_the_file_path_as_the_only_link(tmp_path, env):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    assert cli.main(["import-docs", str(tmp_path), "--apply"]) == 0
    assert all(n["links"] == ["runbooks/rb-widget-down.md"] for n in env.nodes.values())


def test_cli_preset_dry_run_writes_nothing_and_shows_doc_titles(tmp_path, env, capsys):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    assert cli.main(["import-docs", str(tmp_path), "--only-tag", "runbook",
                     "--preset", "retrieval", "--whole-doc-under", "0"]) == 0
    out = capsys.readouterr().out
    assert "Widget Down \u2014 HOW" in out and "Nothing written" in out
    assert env.nodes == {}


def test_cli_preset_apply_posts_hub_links_and_skips_template_files(tmp_path, env):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    write(tmp_path, "tpl.md", f"---\ntags: [runbook, template]\n---\n# T\n## S\n{LONG}")
    assert cli.main(["import-docs", str(tmp_path), "--preset", "retrieval",
                     "--whole-doc-under", "0", "--apply"]) == 0
    nodes = list(env.nodes.values())
    assert {n["title"] for n in nodes} == {
        "Widget Down", "Widget Down \u2014 WHAT", "Widget Down \u2014 HOW"}
    how = next(n for n in nodes if n["title"].endswith("HOW"))
    assert how["links"] == ["Widget Down", "runbooks/rb-widget-down.md"]
    assert "runbook" in how["tags"] and "doc-import" in how["tags"]


def test_cli_individual_flags_override_the_preset(tmp_path, env, capsys):
    write(tmp_path, "runbooks/rb-widget-down.md", RUNBOOK)
    cli.main(["import-docs", str(tmp_path), "--preset", "retrieval",
              "--whole-doc-under", "100000"])
    assert "1 node(s) would be created" in capsys.readouterr().out


def test_cli_rejects_a_bad_split_value(tmp_path, env):
    write(tmp_path, "a.md", "# A\n" + LONG)
    with pytest.raises(SystemExit):
        cli.main(["import-docs", str(tmp_path), "--split", "h9"])
