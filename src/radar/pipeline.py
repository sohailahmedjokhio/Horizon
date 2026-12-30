"""Collect, score, verify and write one Innovation Radar report.

Items are scored in batches, not one request each, so a day fits in a small
free-tier request quota.
"""

import asyncio
import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any, TypeVar

from pydantic import ValidationError
from rich.console import Console

from ..ai.client import AIClient, create_ai_client
from ..ai.prompting.common import EVIDENCE_RULES, UNTRUSTED_INPUT_RULE
from ..ai.utils import parse_json_response
from ..cli.icons import get_icons
from ..models import Config, ContentItem, RadarConfig
from ..processing import ProfileRegistry
from ..processing.deduplication import merge_cross_source_duplicates
from ..scrapers.collector import FetchReport, SourceCollector, sub_source_label
from .evidence import verify
from .models import CRITERIA, Discovery, Insights, Reference, Report
from .state import RadarState, github_repo, name_key

logger = logging.getLogger(__name__)
T = TypeVar("T")
KINDS = {"project", "ai_tool", "technology", "other"}
RETRY_DELAYS = (15, 45, 90)
RULES = f"- {UNTRUSTED_INPUT_RULE}\n{EVIDENCE_RULES}\n- Never output a URL. Refer to items only by id."


class RadarError(RuntimeError):
    """The run cannot produce a trustworthy report."""


def to_discovery(item: ContentItem, index: int) -> Discovery:
    url = str(item.url)
    repo = github_repo(url)
    stars = re.sub(r"\D", "", str(item.metadata.get("stars_total") or ""))
    label = "GitHub" if item.source_type.value == "github" else (
        "Hacker News" if item.source_type.value == "hackernews" else sub_source_label(item)
    )
    comments = " | ".join(comment.text[:200] for comment in item.comments[:2])
    text = re.sub(r"<[^>]+>", " ", item.content or "")
    if comments:
        text = f"{text[:500]} Comments: {comments}"
    return Discovery(
        id=f"i{index}", name=item.title, url=f"https://github.com/{repo}" if repo else url, source=label,
        text=re.sub(r"\s+", " ", text).strip(), repo=repo, stars=int(stars) if stars else None,
    )


def limit_candidates(items: list[Discovery], limit: int) -> list[Discovery]:
    """Take turns between sources so a busy one cannot use the whole budget."""
    groups: dict[str, list[Discovery]] = defaultdict(list)
    for item in items:
        groups[item.source].append(item)
    kept: list[Discovery] = []
    position = 0
    while len(kept) < limit and any(position < len(group) for group in groups.values()):
        kept.extend(group[position] for group in groups.values() if position < len(group))
        position += 1
    return kept[:limit]


def weighted_score(criteria: dict[str, int]) -> float:
    return round(sum(criteria[name] * weight for name, weight in CRITERIA.items()), 1)


def significant_development(item: Discovery, earlier: dict[str, Any], today: str, wait_days: int) -> str:
    """Describe growth that justifies covering a repository again, else return ''."""
    before, now = earlier.get("stars"), item.stars
    waited = date.fromisoformat(earlier["date"]) + timedelta(days=wait_days) <= date.fromisoformat(today)
    if not waited or not before or not now or now < max(before * 3, before + 1000):
        return ""
    return f"Previously covered on {earlier['date']}: stars grew from {before:,} to {now:,}."


def without_repeats(items: list[Discovery], state: RadarState, today: str, wait_days: int) -> list[Discovery]:
    kept, names = [], set()
    for item in items:
        earlier = state.previous(item, before=today)
        if earlier:
            item.development = significant_development(item, earlier, today, wait_days)
            if not item.development:
                continue
        key = name_key(item.name)
        if key and key in names:
            continue
        names.add(key)
        kept.append(item)
    return kept


def allocate(items: list[Discovery], radar: RadarConfig) -> dict[str, list[Discovery]]:
    """Fill the sections in score order, using every discovery at most once.

    Projects, the longest section, picks twice per round so that the narrower
    sections cannot take all of the best items.
    """
    remaining = sorted(items, key=lambda item: item.score, reverse=True)
    sections: dict[str, list[Discovery]] = {"projects": [], "tools": [], "github": []}
    limits = {"projects": radar.projects, "tools": radar.tools, "github": radar.github}
    fits: dict[str, Callable[[Discovery], bool]] = {
        "projects": lambda item: item.kind in {"project", "ai_tool"},
        "tools": lambda item: item.kind == "ai_tool",
        "github": lambda item: item.repo is not None and item.page_verified and item.kind != "technology",
    }
    progress = True
    while progress:
        progress = False
        for name in ("projects", "tools", "github", "projects"):
            if len(sections[name]) >= limits[name]:
                continue
            match = next((item for item in remaining if fits[name](item)), None)
            if match:
                remaining.remove(match)
                sections[name].append(match)
                progress = True
    for section in sections.values():
        section.sort(key=lambda item: item.score, reverse=True)
    return sections


class RadarPipeline:
    def __init__(self, config: Config, state: RadarState, console: Console, client: AIClient | None = None):
        self.config = config
        self.radar = config.radar or RadarConfig()
        self.state = state
        self.console = console
        self.profile = ProfileRegistry.from_config(config).get(self.radar.profile)
        self.client = client or create_ai_client(config.ai)
        self.requests = 0

    def log(self, message: str) -> None:
        self.console.print(f"[radar] {message}", markup=False, highlight=False)

    async def ask(self, system: str, payload: Any, parse: Callable[[dict], T]) -> T:
        """Send one JSON request, retrying provider errors and invalid answers."""
        user = json.dumps(payload, ensure_ascii=False)
        error: Exception | None = None
        for attempt in range(len(RETRY_DELAYS) + 1):
            if self.requests:
                await asyncio.sleep(self.config.ai.throttle_sec)
            self.requests += 1
            try:
                answer = parse_json_response(await self.client.complete(system=system, user=user))
                if answer is None:
                    raise ValueError("the answer was not a JSON object")
                return parse(answer)
            except (ValueError, KeyError, TypeError) as exc:  # Includes ValidationError.
                error, delay = exc, 0
            except Exception as exc:
                status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                if status in (400, 401, 403, 404):
                    raise RadarError(f"AI provider rejected the request (HTTP {status}); check key and model") from exc
                error, delay = exc, RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            if attempt < len(RETRY_DELAYS):
                self.log(f"AI request failed ({type(error).__name__}); retrying in {delay}s")
                await asyncio.sleep(delay)
        raise RadarError(f"AI request failed after {len(RETRY_DELAYS) + 1} attempts: {type(error).__name__}") from error

    async def collect(self) -> FetchReport:
        since = datetime.now(timezone.utc) - timedelta(hours=self.config.collection.time_window_hours)
        icons = get_icons(self.config.display.icon_style)
        report = await SourceCollector(self.config, Console(quiet=True), icons).fetch(since)
        for outcome in report.outcomes:
            self.log(f"source {outcome.source_name}: {outcome.status}, {len(outcome.items)} items")
            for name, reason in outcome.failures.items():
                self.log(f"  failed: {name}: {reason[:200]}")
        if report.status in {"failure", "not_attempted"} or not report.items:
            raise RadarError("No source returned any items")
        return report

    async def score(self, items: list[Discovery]) -> list[Discovery]:
        names = ", ".join(f'"{name}": <1-10>' for name in CRITERIA)
        system = f"""You score discoveries for a daily innovation report.

{RULES}

{self.profile.analysis_prompt}

# Kinds

- ai_tool: a usable AI-powered tool, product or application.
- project: any other working or experimental project, product, startup, robot or developer tool.
- technology: research or a technique without a usable product yet.
- other: news, opinion, tutorials, funding, listicles, or anything unsuitable.

# Output

Return JSON only, with one result for every input id:
{{"results": [{{"id": "<id>", "name": "<short product or project name>", "kind": "<kind>", {names}, "reason": "<max 15 words>"}}]}}"""
        scored: list[Discovery] = []
        size = self.radar.score_batch_size
        batches = [items[start:start + size] for start in range(0, len(items), size)]
        failures = 0
        max_chars = self.profile.definition.content.analysis_max_chars
        for number, batch in enumerate(batches, 1):
            by_id = {item.id: item for item in batch}

            def parse(answer: dict) -> list[Discovery]:
                found = {}
                for row in answer["results"]:
                    item = by_id.get(str(row.get("id")))
                    try:
                        criteria = {name: min(max(int(row[name]), 1), 10) for name in CRITERIA}
                    except (KeyError, TypeError, ValueError):
                        continue
                    if item is None:
                        continue
                    kind = row.get("kind") if row.get("kind") in KINDS else "other"
                    found[item.id] = item.model_copy(update={
                        "name": item.repo or str(row.get("name") or item.name)[:100],
                        "kind": kind, "criteria": criteria, "score": weighted_score(criteria),
                        "reason": str(row.get("reason") or "")[:300],
                    })
                if len(found) < len(batch) / 2:
                    raise ValueError("too few items were scored")
                return list(found.values())

            payload = [
                {"id": item.id, "title": item.name, "source": item.source, "stars": item.stars,
                 "text": item.text[:max_chars]}
                for item in batch
            ]
            try:
                results = await self.ask(system, payload, parse)
            except RadarError as exc:
                failures += 1
                self.log(f"scoring batch {number}/{len(batches)} failed: {exc}")
                if failures * 2 > len(batches):
                    raise RadarError("More than half of the scoring batches failed") from exc
                continue
            scored.extend(results)
            self.log(f"scored batch {number}/{len(batches)}: {len(results)} of {len(batch)} items")
        if not scored:
            raise RadarError("No item could be scored")
        return scored

    async def describe(self, items: list[Discovery]) -> list[Discovery]:
        system = f"""You write entries for a daily innovation report.

{RULES}

{self.profile.enrichment_prompt}

# Output

Return JSON only, with one entry for every input id:
{{"entries": [{{"id": "<id>", "what": "<what it does>", "problem": "<problem it solves>", "why": "<why it is interesting and what makes it different>", "status": "<current development status, only as far as the evidence shows>"}}]}}"""
        written: dict[str, dict] = {}

        def parse(answer: dict) -> None:
            for row in answer["entries"]:
                if all(str(row.get(field) or "").strip() for field in ("id", "what", "problem", "why", "status")):
                    written[str(row["id"])] = row

        # The second round only asks for entries missing from the first.
        for size in (10, 5):
            missing = [item for item in items if item.id not in written]
            for start in range(0, len(missing), size):
                payload = [
                    {"id": item.id, "name": item.name, "listed_on": item.source, "description": item.text[:900],
                     "verified_facts": item.status_facts, "stars": item.stars, "languages": item.stack,
                     "page_excerpt": item.page_text[:self.profile.definition.content.enrichment_max_chars]}
                    for item in missing[start:start + size]
                ]
                await self.ask(system, payload, parse)
        for item in items:
            if row := written.get(item.id):
                for field in ("what", "problem", "why", "status"):
                    setattr(item, field, str(row[field]).strip())
        return [item for item in items if item.id in written]

    async def insights(self, chosen: list[Discovery], pool: list[Discovery], finalists: list[Discovery]) -> Insights:
        radar = self.radar
        system = f"""You are the editor of a daily innovation report. Today's discoveries are the input.

{RULES}

{self.profile.enrichment_prompt}

Write three things:

1. Exactly {radar.opportunities} startup opportunities. These are YOUR OWN business ideas, inspired by patterns or gaps in the discoveries. Do not describe an existing listed product as if it were your idea. Prefer specific niches a solo founder or small team could start on. Put the ids that inspired each idea in inspired_by.
2. Exactly {radar.technologies} emerging technologies visible in the discoveries. Each needs at least one supporting id in evidence.
3. The single most interesting discovery. top_id must be one of: {", ".join(item.id for item in finalists)}.

Return JSON only:
{{"opportunities": [{{"title": "", "problem": "", "solution": "", "customers": "", "business_model": "", "why": "", "inspired_by": ["<id>"]}}],
"technologies": [{{"name": "", "what": "<what is emerging>", "why": "<why it matters>", "opportunities": "<what it might enable>", "evidence": ["<id>"]}}],
"top_id": "<id>", "top_reason": "<three to five sentences on why it deserves attention>"}}"""
        known = {item.id for item in pool}

        def parse(answer: dict) -> Insights:
            result = Insights.model_validate(answer)
            for idea in result.opportunities:
                idea.inspired_by = [ref for ref in idea.inspired_by if ref in known]
            for tech in result.technologies:
                tech.evidence = [ref for ref in tech.evidence if ref in known]
            result.technologies = [tech for tech in result.technologies if tech.evidence][:radar.technologies]
            result.opportunities = result.opportunities[:radar.opportunities]
            if len(result.technologies) < radar.technologies or len(result.opportunities) < radar.opportunities:
                raise ValueError("too few opportunities or technologies with valid evidence")
            if result.top_id not in {item.id for item in finalists}:
                raise ValueError("top_id is not a finalist")
            return result

        chosen_ids = {item.id for item in chosen}
        payload = [
            {"id": item.id, "name": item.name, "kind": item.kind, "score": item.score,
             "summary": item.what or item.text[:300], "why": item.why if item.id in chosen_ids else item.reason}
            for item in pool
        ]
        return await self.ask(system, payload, parse)

    async def run(self, today: str) -> Report:
        fetched = await self.collect()
        merged = [to_discovery(item, i) for i, item in enumerate(merge_cross_source_duplicates(fetched.items))]
        fresh = [item for item in merged if not self.state.was_rejected(item.url, today)]
        fresh = without_repeats(fresh, self.state, today, self.radar.repeat_after_days)
        candidates = limit_candidates(fresh, self.radar.max_candidates)
        self.log(f"{fetched.total_fetched} collected, {len(merged)} unique, {len(fresh)} new, {len(candidates)} to score")
        if not candidates:
            raise RadarError("Every collected item was already covered")

        scored = await self.score(candidates)
        scored.sort(key=lambda item: item.score, reverse=True)
        # Scoring yields clean names, which can reveal repeats that raw titles hid.
        scored = without_repeats(scored, self.state, today, self.radar.repeat_after_days)
        good = [item for item in scored if item.kind != "other" and item.score >= self.radar.min_score]
        rejected = [item for item in scored if item.kind == "other" or item.score < self.radar.min_score]

        wanted = self.radar.projects + self.radar.tools + self.radar.github
        buildable = [item for item in good if item.kind != "technology"]
        shortlist = buildable[:wanted * 2]
        # Keep enough of each kind on the shortlist to fill the narrower sections.
        for matches in (lambda i: i.kind == "ai_tool", lambda i: i.repo is not None):
            shortlist += [item for item in buildable if matches(item) and item not in shortlist][:10]
        verified = await verify(shortlist)
        self.log(f"{len(good)} passed the score threshold, {len(verified)} of {len(shortlist)} verified")

        sections = allocate(verified, self.radar)
        written = await self.describe([item for section in sections.values() for item in section])
        kept = {item.id for item in written}
        sections = {name: [item for item in section if item.id in kept] for name, section in sections.items()}
        if not written:
            raise RadarError("No verified discovery passed the quality threshold today")

        technologies = [item for item in good if item.kind == "technology"][:15]
        pool = [*written, *technologies]
        finalists = sorted(written, key=lambda item: item.score, reverse=True)[:5]
        insights = await self.insights(written, pool, finalists)
        for name, section in sections.items():
            self.log(f"section {name}: {len(section)} entries")
        self.log(f"done with {self.requests} AI requests")

        failed = [
            name if outcome.failures else outcome.source_name
            for outcome in fetched.outcomes if outcome.status in {"failure", "partial_failure"}
            for name in (outcome.failures or [outcome.source_name])
            if not name.startswith("story:")
        ]
        report = Report(
            date=today, collected=fetched.total_fetched, evaluated=len(scored), failed_sources=failed, **sections,
            opportunities=insights.opportunities, technologies=insights.technologies,
            top=next(item for item in finalists if item.id == insights.top_id), top_reason=insights.top_reason,
            references={item.id: Reference(name=item.name, url=item.url) for item in pool},
        )
        # Page excerpts were only input for the writer.
        for item in [*report.discoveries, report.top]:
            item.page_text = item.text = ""
        self.state.save_report(report, rejected)
        return report
