"""Opt-in shaping for import-docs, aimed at nodes that retrieval can find.

These options used to default off, so an ordinary import produced the
legacy shape: path-prefixed titles full of tokens nobody searches, links
pointing at file paths that are not titles and so connect nothing, and
every heading its own node. That shape is close to unretrievable, which
is most of why a freshly imported graph can hold a thousand notes and
still answer nothing - and nobody turned the options on, because turning
on an option requires already knowing the default was wrong.

The good shape is now the default. ``ImportOptions.legacy()`` restores
the old behaviour exactly, for anyone who needs to reproduce an existing
import rather than improve one.

Each option exists because of how AgentHive's retrieval actually works
(retrieval.py on the server):

- Anchors are matched against node TITLES only, as whole-word tokens, and
  only against APPROVED nodes. Body text is never searched.
- Off an exact title, the best match is the node whose title tokens cover
  every query token, ranked by fewest extra title words. So a short title
  made of the words people would type beats a long one, and a path such
  as ``runbooks/rb-velociraptor-down.md`` only adds noise tokens.
- Graph edges come from a node's ``links`` resolving to ANOTHER node's
  exact title (case-insensitive). The legacy importer links each node to
  its file path, which is never a title, so nothing is connected.
- Two nodes with the same title collide: only one is visible to
  retrieval. Titles produced here are therefore made unique.

Nothing here talks to AgentHive; it only shapes ``Section`` objects.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import docimport
from .docimport import Section

# Headings (after markup is stripped) that rarely answer a question: link
# lists, change logs, feedback forms, and the alert/task routing tables
# that duplicate what the document title already says.
_BOILERPLATE_HEADING = re.compile(
    r"(references?|related(\s+(docs?|documents?|documentation|links?|reading|runbooks?))?"
    r"|see\s+also|external\s+resources|changelog|change\s+(log|history)"
    r"|revision\s+history|feedback|alert\s+match|task\s+match|template)",
    re.IGNORECASE,
)
_THEMATIC_BREAK = re.compile(r"^\s{0,3}([-_*])(\s*\1){2,}\s*$")
_ADMONITION_START = re.compile(r"^(!!!|\?\?\?\+?)\s")
_DOC_PREFIX = re.compile(r"^(RB|KB|ADR|SOP|HOWTO)\s*[-\u2013\u2014:]\s*", re.IGNORECASE)
_MD_LINK = re.compile(r"\]\(([^)\s#]+\.md)(?:#[^)]*)?\)")


@dataclass
class ImportOptions:
    #: "all" splits on every heading (legacy). "h2" splits on H1/H2 only, so
    #: H3 and deeper stay inside their parent and keep their context.
    split: str = "h2"
    #: Strip ``{#anchor}``, ``**``/``__``/backticks and list numbering from
    #: headings, and thematic breaks (``---``, ``___``) from bodies.
    strip_markup: bool = True
    #: Drop boilerplate sections and admonition-only bodies.
    drop_boilerplate: bool = True
    #: "path" is the legacy ``<path> — <heading>``. "doc" is
    #: ``<document title> — <heading>``, with a breadcrumb and a ``Source:``
    #: line added to the body (retrieval returns no ``links``, so the body is
    #: the only place an agent can see where a note came from).
    title_style: str = "doc"
    #: One hub node per document (title = document title, body = summary and
    #: an outline), which every section links to by exact title.
    doc_nodes: bool = True
    #: Documents whose kept text totals at most this many characters become a
    #: single node instead of hub plus sections. 0 disables.
    whole_doc_under: int = 1200
    #: A section longer than this is split again at its next heading level
    #: (breadcrumb kept), so one H2 holding fifteen H3s does not become a
    #: 14,000 character node. 0 disables. Only applies with ``split="h2"``.
    max_section_chars: int = 6000
    #: Link each hub to the hubs of the other imported documents it links to.
    link_docs: bool = True
    #: Skip files whose frontmatter tags include any of these.
    exclude_tags: list[str] = field(default_factory=list)

    @classmethod
    def legacy(cls) -> ImportOptions:
        """The pre-1.13 shape, exactly.

        Kept so an existing import can be reproduced byte for byte.
        Not recommended for a new one: it is the shape this module was
        written to replace.
        """
        return cls(split="all", strip_markup=False, drop_boilerplate=False,
                   title_style="path", doc_nodes=False, whole_doc_under=0,
                   max_section_chars=0, link_docs=False)

    def __post_init__(self) -> None:
        if self.split not in ("all", "h2"):
            raise ValueError(f"split must be 'all' or 'h2', not {self.split!r}")
        if self.title_style not in ("path", "doc"):
            raise ValueError(f"title_style must be 'path' or 'doc', not {self.title_style!r}")
        if self.doc_nodes or self.whole_doc_under or self.link_docs:
            self.title_style = "doc"  # hubs and links only make sense with doc titles
        if (self.whole_doc_under or self.link_docs) and not self.doc_nodes:
            self.doc_nodes = True

    @property
    def shaping(self) -> bool:
        """True when anything beyond the legacy plan is requested."""
        return (self.split != "all" or self.strip_markup or self.drop_boilerplate
                or self.title_style != "path" or self.doc_nodes
                or self.whole_doc_under > 0 or self.link_docs
                or self.max_section_chars > 0)

    @classmethod
    def retrieval_preset(cls, exclude_tags: list[str] | None = None) -> ImportOptions:
        return cls(split="h2", strip_markup=True, drop_boilerplate=True,
                   title_style="doc", doc_nodes=True, whole_doc_under=4000,
                   max_section_chars=3000, link_docs=False,
                   exclude_tags=list(exclude_tags or ["template"]))


# ---------------------------------------------------------------------------
# Text clean-up
# ---------------------------------------------------------------------------

def clean_heading(text: str) -> str:
    text = re.sub(r"\s*\{[#:][^}]*\}\s*$", "", text)       # {#anchor}, {: .class}
    text = re.sub(r"(\*\*|__|`)", "", text)
    text = re.sub(r"^\s*(\d+[.)]|step\s+\d+:)\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip().rstrip(":")
    return text


def clean_doc_title(text: str) -> str:
    return clean_heading(_DOC_PREFIX.sub("", clean_heading(text)))


def clean_body(body: str) -> str:
    """Drop thematic breaks outside fenced code, collapse blank runs."""
    out: list[str] = []
    in_fence = False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and _THEMATIC_BREAK.match(line):
            continue
        out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def strip_admonitions(body: str) -> str:
    """Remove ``!!! type`` blocks (marker plus its indented lines). Used on
    a document's intro, where they are usually format notes about the
    document itself rather than content."""
    out: list[str] = []
    in_adm = False
    for line in body.splitlines():
        if _ADMONITION_START.match(line):
            in_adm = True
            continue
        if in_adm and (not line.strip() or line.startswith(("    ", "\t"))):
            continue
        in_adm = False
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def is_admonition_only(body: str) -> bool:
    """True when every non-blank line is an admonition marker or sits
    inside one (4-space indented), e.g. a lone ``!!! note`` block."""
    seen = False
    in_adm = False
    for line in body.splitlines():
        if not line.strip():
            continue
        if _ADMONITION_START.match(line):
            seen = in_adm = True
        elif in_adm and line.startswith(("    ", "\t")):
            continue
        else:
            return False
    return seen


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------

@dataclass
class _Part:
    level: int            # 0 = text before any heading
    heading: str
    crumbs: tuple         # ancestor headings (not including this one)
    body: str


def split_parts(text: str, max_level: int) -> list[_Part]:
    """Like ``docimport.split_sections`` but remembers heading level and
    parents, and only starts a new part at headings of level <= max_level
    (deeper headings stay in the body)."""
    parts: list[_Part] = []
    stack: list[tuple[int, str]] = []
    cur = _Part(0, "", (), "")
    lines: list[str] = []
    in_fence = False

    def flush() -> None:
        cur.body = "\n".join(lines)
        parts.append(cur)

    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            rest = stripped[level:].strip()
            if rest and level <= max_level:
                flush()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                cur = _Part(level, rest, tuple(h for _, h in stack), "")
                stack.append((level, rest))
                lines = []
                continue
        lines.append(line)
    flush()
    return parts


def split_adaptive(text: str, base_level: int, max_chars: int) -> list[_Part]:
    """``split_parts`` at ``base_level``, then re-split any part longer than
    ``max_chars`` at the next heading level down, repeatedly, keeping the
    parent chain in ``crumbs``. A part with no deeper headings stays whole."""
    def refine(part: _Part, level: int) -> list[_Part]:
        if not max_chars or len(part.body) <= max_chars or level >= 6:
            return [part]
        subs = split_parts(part.body, level + 1)
        if len(subs) == 1:  # no deeper headings
            return [part]
        chain = (*part.crumbs, part.heading) if part.heading else part.crumbs
        out = [_Part(part.level, part.heading, part.crumbs, subs[0].body)] if subs[0].body.strip() else []
        for sub in subs[1:]:
            out.extend(refine(_Part(sub.level, sub.heading, (*chain, *sub.crumbs), sub.body), sub.level))
        return out

    parts: list[_Part] = []
    for part in split_parts(text, base_level):
        parts.extend(refine(part, base_level))
    return parts


def _frontmatter_value(raw: str, key: str) -> str:
    """First ``key: value`` line inside the frontmatter block (nested keys
    such as ``confluence_properties: Alert-Name`` included)."""
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(rf"^\s*{re.escape(key)}:\s*(.*?)\s*$", line)
        if m:
            return m.group(1).strip().strip("'\"")
    return ""


# ---------------------------------------------------------------------------
# One document -> nodes
# ---------------------------------------------------------------------------

@dataclass
class _Doc:
    rel: str
    title: str
    sections: list[Section]
    targets: list[str]    # relative paths of other .md files it links to


def shape_file(path: Path, root: Path, min_chars: int, only_tags, opts: ImportOptions,
               stats: Counter, taken_titles: set | None = None) -> _Doc | None:
    rel = path.relative_to(root).as_posix()
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    tags, text = docimport._split_frontmatter(raw)
    if only_tags and not (set(tags) & set(only_tags)):
        return None
    if opts.exclude_tags and (set(tags) & set(opts.exclude_tags)):
        stats["excluded_by_tag"] += 1
        return None

    if opts.split == "h2":
        parts = split_adaptive(text, 2, opts.max_section_chars)
    else:
        parts = split_parts(text, 6)
    h1 = next((p.heading for p in parts if p.level == 1), "")
    doc_title = clean_doc_title(_frontmatter_value(raw, "title") or h1 or Path(rel).stem)
    if taken_titles is not None:
        # Sections link to the hub by exact title, so the hub title must be
        # unique across the plan *before* anything is built from it.
        if doc_title.lower() in taken_titles:
            doc_title = f"{doc_title} ({Path(rel).stem})"
            stats["title_disambiguated"] += 1
        taken_titles.add(doc_title.lower())
    targets = []
    for m in _MD_LINK.finditer(text):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), m.group(1)))
        if target != rel and target not in targets:
            targets.append(target)

    tidy = (lambda s: clean_heading(s)) if opts.strip_markup else (lambda s: s.strip())
    tidy_body = clean_body if opts.strip_markup else (lambda s: s.strip())

    intro_parts: list[str] = []
    quick = ""
    kept: list[tuple[_Part, str]] = []
    seen_h1 = False
    for part in parts:
        heading = tidy(part.heading)
        body = tidy_body(part.body)
        if opts.doc_nodes and (part.level == 0 or (part.level == 1 and not seen_h1)):
            seen_h1 = seen_h1 or part.level == 1
            if body:
                intro_parts.append(body)
            continue
        if opts.drop_boilerplate:
            if part.level >= 2 and _BOILERPLATE_HEADING.fullmatch(clean_heading(part.heading)):
                stats["boilerplate_heading"] += 1
                continue
            if is_admonition_only(body):
                stats["admonition_only"] += 1
                continue
        if opts.doc_nodes and heading.lower() == "quick summary" and not quick:
            quick = body
            stats["merged_into_doc_node"] += 1
            continue
        if len(body) < min_chars:
            stats["empty_or_below_min_chars"] += 1
            continue
        kept.append((part, body))

    intro = "\n\n".join(intro_parts)
    if opts.drop_boilerplate:
        intro = strip_admonitions(intro)
    if opts.doc_nodes and len(intro) < min_chars and not quick and not kept:
        stats["empty_document"] += 1
        return None

    def src(body: str) -> str:
        return f"{body}\n\nSource: {rel}" if opts.title_style == "doc" else body

    def crumb(part: _Part) -> str:
        chain = [c for c in (*part.crumbs, part.heading) if c]
        chain = [tidy(c) for c in chain]
        if chain and chain[0].lower() in (doc_title.lower(), tidy(h1).lower()):
            chain = chain[1:]
        return " \u203a ".join(chain)

    def label_for(part: _Part) -> str:
        """Short title suffix: the last two breadcrumb levels, or just the
        last if that is still long. The full chain is in the body."""
        chain = [tidy(c) for c in (*part.crumbs, part.heading) if c]
        if chain and chain[0].lower() in (doc_title.lower(), tidy(h1).lower()):
            chain = chain[1:]
        label = " \u203a ".join(chain[-2:])
        if len(label) > 60 and len(chain) > 1:
            label = chain[-1]
        return label if len(label) <= 80 else label[:80].rsplit(" ", 1)[0] + "\u2026"

    out: list[Section] = []
    if opts.title_style == "path":
        for part, body in kept:
            heading = tidy(part.heading)
            title = rel if not heading else f"{rel} \u2014 {heading}"
            out.append(Section(title=title, body=body, source=rel, tags=tags))
        return _Doc(rel, doc_title, out, targets)

    if opts.doc_nodes:
        meta = [f"{label}: {v}" for label, key in (("Service", "Service"), ("Alert", "Alert-Name"))
                if (v := _frontmatter_value(raw, key))]
        summary = "\n\n".join(x for x in (intro, quick, "  \n".join(meta)) if x)
        total = len(summary) + sum(len(b) for _, b in kept)
        if opts.whole_doc_under and total <= opts.whole_doc_under:
            body = summary
            for part, b in kept:
                body += f"\n\n## {crumb(part) or tidy(part.heading)}\n\n{b}"
            out.append(Section(doc_title, src(body.strip()), rel, tags, [rel], "doc"))
            stats["whole_document_nodes"] += 1
        else:
            outline = "; ".join(crumb(p) for p, _ in kept)
            body = summary
            if outline:
                body += f"\n\nSections: {outline}"
            out.append(Section(doc_title, src(body.strip()), rel, tags, [rel], "doc"))
            for part, b in kept:
                label = crumb(part)
                out.append(Section(
                    f"{doc_title} \u2014 {label_for(part)}",
                    src(f"{doc_title} \u203a {label}\n\n{b}"),
                    rel, tags, [doc_title, rel]))
    else:
        for part, b in kept:
            label = crumb(part)
            title = f"{doc_title} \u2014 {label_for(part)}" if label else doc_title
            body = f"{doc_title} \u203a {label}\n\n{b}" if label else b
            out.append(Section(title, src(body), rel, tags, [rel]))
    return _Doc(rel, doc_title, out, targets)


def shape_plan(files: list[Path], root: Path, min_chars: int, only_tags,
               opts: ImportOptions, stats: Counter | None = None) -> list[Section]:
    stats = stats if stats is not None else Counter()
    taken: set = set()
    docs = [d for f in files if (d := shape_file(f, root, min_chars, only_tags, opts, stats, taken))]
    by_rel = {d.rel: d for d in docs}

    if opts.link_docs and opts.doc_nodes:
        for d in docs:
            hub = next((s for s in d.sections if s.kind == "doc"), None)
            if hub is None:
                continue
            for target in d.targets:
                other = by_rel.get(target)
                if other and other.title not in hub.links:
                    hub.links.insert(len(hub.links) - 1, other.title)  # keep source last
                    stats["doc_links"] += 1

    # Retrieval keeps ONE node per title, so a repeat would be invisible.
    # Hub titles are already unique; this catches repeated headings.
    seen: set = set()
    out: list[Section] = []
    for d in docs:
        for s in d.sections:
            n = 1
            title = s.title
            while title.strip().lower() in seen:
                n += 1
                title = f"{s.title} ({n})"
            if n > 1:
                stats["title_disambiguated"] += 1
                s.title = title
            seen.add(title.strip().lower())
            out.append(s)
    return out
