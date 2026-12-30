"""Render a stored report as Markdown for email and as a Jekyll post."""

import html
import json
from pathlib import Path

from ..ai.markdown_utils import _escape_markdown_text, _is_safe_markdown_link_url
from ..services.pages import _escape_jekyll_liquid
from .models import Discovery, Report


def text(value: str) -> str:
    return _escape_markdown_text(html.escape(value, quote=False))


def link(name: str, url: str) -> str:
    return f"[{text(name)}]({url})" if _is_safe_markdown_link_url(url) else text(name)


def _heading(number: int, item: Discovery) -> str:
    return f"### {number}. {link(item.name, item.url)} · {item.score:.1f}/10"


def _status(item: Discovery) -> str:
    facts = f" ({text(item.status_facts)})" if item.status_facts else ""
    return f"{text(item.status)}{facts}"


def _fields(pairs: list[tuple[str, str]]) -> str:
    return "\n".join(f"- **{label}:** {value}" for label, value in pairs if value)


def _entry(number: int, item: Discovery, pairs: list[tuple[str, str]]) -> str:
    pairs = [*pairs, ("New since last time", text(item.development))]
    return f"{_heading(number, item)}\n\n{_fields(pairs)}"


def _section(title: str, entries: list[str], wanted: int, note: str = "") -> str:
    parts = [f"## {title}"]
    if note:
        parts.append(note)
    if len(entries) < wanted:
        parts.append(f"*Only {len(entries)} met the quality bar today.*" if entries else "*Nothing met the quality bar today.*")
    return "\n\n".join([*parts, *entries])


def _refs(report: Report, ids: list[str]) -> str:
    return ", ".join(link(ref.name, ref.url) for i in ids if (ref := report.references.get(i)))


def render(report: Report, *, projects: int = 10, tools: int = 5, github: int = 5) -> str:
    top = report.top
    summary = (
        f"**Most interesting today:** {link(top.name, top.url)}. {text(top.what)}\n\n"
        f"{report.collected} items collected, {report.evaluated} evaluated, "
        f"{len(report.discoveries)} selected. Scores are AI judgments from 1 to 10."
    )
    sections = [
        _section(f"A. {projects} Interesting Projects", [
            _entry(n, i, [
                ("What it does", text(i.what)), ("Problem it solves", text(i.problem)),
                ("Why it is interesting", text(i.why)), ("Status", _status(i)), ("Found on", text(i.source)),
            ]) for n, i in enumerate(report.projects, 1)
        ], projects),
        _section(f"B. {tools} New AI Tools", [
            _entry(n, i, [
                ("What it does", text(i.what)), ("What makes it different", text(i.why)), ("Status", _status(i)),
            ]) for n, i in enumerate(report.tools, 1)
        ], tools),
        _section(f"C. {len(report.opportunities)} Startup Opportunities", [
            f"### {n}. {text(o.title)}\n\n" + _fields([
                ("Problem", text(o.problem)), ("Proposed solution", text(o.solution)),
                ("Potential customers", text(o.customers)), ("Business model", text(o.business_model)),
                ("Why it is interesting", text(o.why)), ("Inspired by", _refs(report, o.inspired_by)),
            ]) for n, o in enumerate(report.opportunities, 1)
        ], 0, "**AI-generated ideas, not existing companies.** Validate demand before building."),
        _section(f"D. {github} GitHub Projects", [
            _entry(n, i, [
                ("What it does", text(i.what)), ("Technology", text(", ".join(i.stack)) or "Not reported by GitHub"),
                ("Stars", f"{i.stars:,}" if i.stars is not None else "Not available"),
                ("Why it is interesting", text(i.why)), ("Status", _status(i)),
            ]) for n, i in enumerate(report.github, 1)
        ], github),
        _section(f"E. {len(report.technologies)} Emerging Technologies", [
            f"### {n}. {text(t.name)}\n\n" + _fields([
                ("What is emerging", text(t.what)), ("Why it matters", text(t.why)),
                ("Opportunities", text(t.opportunities)), ("Seen in", _refs(report, t.evidence)),
            ]) for n, t in enumerate(report.technologies, 1)
        ], 0),
        "\n\n".join([
            "## F. Today's Most Interesting Discovery",
            f"### {link(top.name, top.url)} · {top.score:.1f}/10", text(top.what), text(report.top_reason),
        ]),
    ]
    if report.failed_sources:
        sections.append(f"*Sources unavailable today: {text(', '.join(report.failed_sources))}*")
    return "\n\n".join([f"# Innovation Radar: {report.date}", summary, *sections]) + "\n"


def save_post(report: Report, markdown: str, posts: Path) -> Path:
    posts.mkdir(parents=True, exist_ok=True)
    fields = {
        "layout": "default", "title": f"Innovation Radar: {report.date}", "lang": "en", "radar": True,
        "top_name": report.top.name, "top_summary": report.top.what,
        "entries": len(report.discoveries),
    }
    # JSON scalars are valid YAML, so titles cannot break out of the front matter.
    front = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items())
    body = markdown.partition("\n")[2].strip()  # Jekyll shows the title itself.
    path = posts / f"{report.date}-radar-en.md"
    path.write_text(f"---\n{front}\ndate: {report.date}\n---\n\n{_escape_jekyll_liquid(body)}", encoding="utf-8")
    return path
