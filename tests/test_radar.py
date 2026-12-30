import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from src.models import ContentItem, GitHubSourceConfig, HackerNewsConfig, SourceType
from src.radar import cli, pipeline
from src.radar.models import CRITERIA, Discovery
from src.radar.pipeline import RadarError, RadarPipeline, allocate, limit_candidates, without_repeats
from src.radar.render import render, save_post
from src.radar.state import RadarState, github_repo, url_key
from src.scrapers.collector import FetchReport, SourceFetchOutcome
from src.scrapers.github import GitHubScraper
from src.scrapers.hackernews import HackerNewsScraper
from src.storage.manager import StorageManager

DAY = "2026-12-30"
ENV = {"RADAR_SMTP_USER": "me@example.com", "RADAR_SMTP_PASSWORD": "pw", "RADAR_EMAIL_TO": "you@example.com"}


@pytest.fixture
def config(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    loaded = StorageManager("data", "data/config.radar.json").load_config()
    loaded.ai.throttle_sec = 0
    return loaded


class FakeAI:
    """Answers by reading the ids in the request, as the real model must."""

    def __init__(self):
        self.calls = 0
        self.broken_first = False

    async def complete(self, system, user, temperature=None, max_tokens=None):
        self.calls += 1
        if self.broken_first and self.calls == 1:
            return "not json"
        rows = json.loads(user)
        if "You score" in system:
            kinds = ["ai_tool", "project", "technology"]
            return json.dumps({"results": [
                {"id": r["id"], "name": r["title"], "kind": kinds[int(r["id"][1:]) % 3], "reason": "r",
                 **{name: 8 for name in CRITERIA}} for r in rows]})
        if "You write entries" in system:
            return json.dumps({"entries": [
                {"id": r["id"], "what": "Does <b>x</b>", "problem": "p", "why": "w", "status": "s"} for r in rows]})
        ids = [r["id"] for r in rows]
        idea = dict(title="Idea", problem="p", solution="s", customers="c", business_model="b", why="w",
                    inspired_by=[ids[0], "made-up"])
        tech = dict(name="T", what="w", why="y", opportunities="o", evidence=[ids[0]])
        return json.dumps({"opportunities": [idea] * 5, "technologies": [tech] * 3,
                           "top_id": ids[0], "top_reason": "because"})


def item(n, repo=False):
    url = f"https://github.com/owner/project{n}" if repo else f"https://site{n}.example/"
    return ContentItem(id=f"x:{n}", source_type=SourceType.GITHUB if repo else SourceType.RSS,
                       title=f"owner/project{n}" if repo else f"Product {n}", url=url, content="text",
                       published_at=datetime.now(timezone.utc), metadata={"feed_name": "Feed"})


@pytest.fixture
def run(config, tmp_path, monkeypatch):
    async def fetch(self, since):
        return FetchReport([SourceFetchOutcome("Test", "success", [item(n, n % 2 == 0) for n in range(90)])])

    async def verify(items):
        for i in items:
            i.page_verified, i.status_facts = True, "checked"
        return items

    monkeypatch.setattr(pipeline.SourceCollector, "fetch", fetch)
    monkeypatch.setattr(pipeline, "verify", verify)
    monkeypatch.setattr(pipeline, "RETRY_DELAYS", (0, 0, 0))

    def _run(day=DAY, ai=None):
        ai = ai or FakeAI()
        state = RadarState(tmp_path / "state")
        return asyncio.run(RadarPipeline(config, state, Console(quiet=True), ai).run(day)), state, ai

    return _run


def test_report_has_every_section_and_no_project_twice(run):
    report, _, ai = run()
    assert [len(s) for s in (report.projects, report.tools, report.github)] == [10, 5, 5]
    assert (len(report.opportunities), len(report.technologies)) == (5, 3)
    urls = [d.url for d in report.discoveries]
    assert len(urls) == len(set(urls))
    assert all(d.repo for d in report.github)
    assert ai.calls <= 10  # Must fit in a small free-tier quota.
    assert report.opportunities[0].inspired_by != [] and "made-up" not in report.opportunities[0].inspired_by


def test_next_day_does_not_repeat_projects(run):
    first, _, _ = run()
    second, _, _ = run(day="2026-12-31")
    assert not {d.url for d in first.discoveries} & {d.url for d in second.discoveries}


def test_invalid_answer_is_retried(run):
    ai = FakeAI()
    ai.broken_first = True
    assert run(ai=ai)[0].projects


def test_rejected_key_stops_immediately(run):
    class Denied(Exception):
        status_code = 401

    class DeniedAI:
        calls = 0

        async def complete(self, **_):
            self.calls += 1
            raise Denied("secret-value")

    ai = DeniedAI()
    with pytest.raises(RadarError) as error:
        run(ai=ai)
    assert "secret-value" not in str(error.value)


def test_growth_brings_a_project_back(tmp_path):
    state = RadarState(tmp_path)
    state.covered["github:a/widget"] = {"date": "2026-12-01", "name": "a/widget", "stars": 500}

    def candidate(stars):
        return Discovery(id="i1", name="a/widget", url="https://github.com/A/Widget", source="GitHub", stars=stars)

    assert without_repeats([candidate(900)], state, DAY, 14) == []
    assert without_repeats([candidate(4000)], state, "2026-12-05", 14) == []
    [back] = without_repeats([candidate(4000)], state, DAY, 14)
    assert "500 to 4,000" in back.development


def test_urls_identify_projects():
    assert url_key("https://github.com/A/B/releases/tag/v1") == url_key("http://www.github.com/a/b?utm_source=x")
    assert github_repo("https://github.com/topics/ai") is None
    assert url_key("https://x.dev/p?id=1&utm_source=a") != url_key("https://x.dev/p?id=2")


def test_candidate_limit_is_shared_between_sources():
    items = [Discovery(id=f"a{n}", name="n", url="u", source="big") for n in range(50)]
    items += [Discovery(id=f"b{n}", name="n", url="u", source="small") for n in range(3)]
    kept = limit_candidates(items, 10)
    assert len(kept) == 10 and sum(i.source == "small" for i in kept) == 3


def test_unverified_repositories_stay_out_of_the_github_section(config):
    items = [Discovery(id="i1", name="n", url="u", source="s", repo="a/b", kind="project", score=9)]
    config.radar.projects = 0 + 1
    sections = allocate([*items, items[0].model_copy(update={"id": "i2"})], config.radar)
    assert sections["github"] == []


def test_rendering_escapes_untrusted_text(run, tmp_path):
    report, _, _ = run()
    report.top.name = 'Evil](https://bad.example) <script>"\n---'
    report.top.what = "{% endraw %}{{ site }}"
    markdown = render(report)
    assert "<script>" not in markdown and "](https://bad.example)" not in markdown
    assert "AI-generated ideas" in markdown
    for heading in "ABCDEF":
        assert f"\n## {heading}. " in markdown
    post = save_post(report, markdown, tmp_path / "posts").read_text(encoding="utf-8")
    assert post.count("\n---\n") == 1


@pytest.fixture
def smtp(monkeypatch):
    sent = []

    class Server:
        fail = False

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def login(self, *_):
            if Server.fail:
                raise OSError("login refused")

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr("src.services.email.EmailManager._open_smtp", lambda self: Server())
    return sent, Server


def test_email_is_sent_once_and_failures_can_be_retried(run, config, smtp, tmp_path):
    sent, server = smtp
    _, state, _ = run()
    server.fail = True
    with pytest.raises(RadarError):
        cli.command_send(config, state, DAY, False)
    assert DAY not in RadarState(state.root).deliveries

    server.fail = False
    cli.command_send(config, state, DAY, False)
    cli.command_send(config, RadarState(state.root), DAY, False)
    assert len(sent) == 1
    cli.command_send(config, state, DAY, True)
    assert len(sent) == 2


def test_published_state_has_no_private_data(run, config, smtp):
    _, state, _ = run()
    cli.command_send(config, state, DAY, False)
    text = "".join(p.read_text(encoding="utf-8") for p in state.root.rglob("*.json"))
    assert not any(value in text for value in ("me@example.com", "you@example.com"))


def test_missing_email_settings_are_named(config, monkeypatch):
    monkeypatch.delenv("RADAR_EMAIL_TO")
    with pytest.raises(RadarError, match="RADAR_EMAIL_TO"):
        cli.send(config, "s", "m")


def test_corrupt_state_stops_the_run(tmp_path):
    (tmp_path / "deliveries.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        RadarState(tmp_path)


def test_github_search_source():
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        repo = dict(full_name="a/b", html_url="https://github.com/a/b", description="d", language="Rust", topics=["x"],
                    stargazers_count=42, created_at="2026-12-28T00:00:00Z", owner={"login": "a"}, fork=False)
        return httpx.Response(200, json={"items": [repo, {**repo, "fork": True}]})

    async def fetch():
        source = GitHubSourceConfig(type="search", query="stars:>5", created_within_days=7)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await GitHubScraper([source], client).fetch(datetime.now(timezone.utc))

    result = asyncio.run(fetch())
    assert seen["q"].startswith("stars:>5 created:>=")
    assert [i.metadata["stars_total"] for i in result.items] == ["42"]


def test_show_hn_uses_its_own_score_cutoff():
    now = int(datetime.now(timezone.utc).timestamp())

    def handler(request):
        if request.url.path.endswith("topstories.json"):
            return httpx.Response(200, json=[1])
        if request.url.path.endswith("showstories.json"):
            return httpx.Response(200, json=[1, 2, 3])
        n = int(request.url.path.rsplit("/", 1)[1].split(".")[0])
        return httpx.Response(200, json=dict(id=n, title="t", by="b", time=now, score={1: 200, 2: 6, 3: 1}[n]))

    async def fetch():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            scraper = HackerNewsScraper(HackerNewsConfig(fetch_show_stories=10), client)
            return await scraper.fetch(datetime.now(timezone.utc) - timedelta(hours=1))

    assert [i.id.rsplit(":", 1)[1] for i in asyncio.run(fetch()).items] == ["1", "2"]
