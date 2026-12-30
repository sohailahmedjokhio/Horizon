"""Check that shortlisted discoveries exist, and gather facts for the writer."""

import asyncio
import os
from datetime import datetime, timezone

import httpx

from ..common.url_security import UnsafeURLError, safe_request
from ..extractors.trafilatura import TrafilaturaExtractor
from ..models import TrafilaturaExtractorConfig
from .models import Discovery

PAGE_CHARS = 1800
API = "https://api.github.com"


def _age(value: str | None, now: datetime) -> str:
    if not value:
        return "unknown"
    days = max((now - datetime.fromisoformat(value.replace("Z", "+00:00"))).days, 0)
    return "today" if days == 0 else f"{days} day{'s' if days != 1 else ''} ago"


async def _github(item: Discovery, client: httpx.AsyncClient) -> bool:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Horizon-Aggregator"}
    if token := os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"

    async def get(path: str, accept: str | None = None) -> httpx.Response:
        extra = {"Accept": accept} if accept else {}
        return await client.get(f"{API}/repos/{item.repo}{path}", headers=headers | extra, follow_redirects=True)

    response = await get("")
    if response.status_code in (404, 410, 451):
        return False
    response.raise_for_status()
    repo = response.json()
    now = datetime.now(timezone.utc)
    item.stars = repo["stargazers_count"]
    item.page_verified = True
    facts = [
        "archived by its owner" if repo.get("archived") else "public repository",
        f"created {_age(repo.get('created_at'), now)}",
        f"last push {_age(repo.get('pushed_at'), now)}",
    ]
    if license_id := (repo.get("license") or {}).get("spdx_id"):
        facts.append("custom license" if license_id == "NOASSERTION" else f"{license_id} license")
    languages, readme, release = await asyncio.gather(
        get("/languages"), get("/readme", "application/vnd.github.raw+json"), get("/releases/latest"),
        return_exceptions=True,
    )
    if isinstance(languages, httpx.Response) and languages.is_success:
        item.stack = list(languages.json())[:4]
    if isinstance(readme, httpx.Response) and readme.is_success:
        item.page_text = readme.text[:PAGE_CHARS * 2]
    if isinstance(release, httpx.Response):
        if release.is_success:
            facts.append(f"latest release {release.json().get('tag_name')}")
        elif release.status_code == 404:
            facts.append("no published release")
    item.status_facts = ", ".join(facts)
    return True


async def _page(item: Discovery, client: httpx.AsyncClient, extractor: TrafilaturaExtractor) -> bool:
    try:
        response = await safe_request(client, "HEAD", item.url)
        if response.status_code in (404, 410):
            # Some sites answer HEAD wrongly, so confirm before discarding a discovery.
            response = await safe_request(client, "GET", item.url, max_bytes=5 * 1024 * 1024)
            if response.status_code in (404, 410):
                return False
    except UnsafeURLError:
        return False
    text = await extractor.extract(item.url, client)
    item.page_text = (text or "")[:PAGE_CHARS]
    item.page_verified = bool(text) or response.is_success
    if text:
        item.status_facts = "page reachable"
    elif item.page_verified:
        item.status_facts = "page responds, but its contents could not be read automatically"
    else:
        item.status_facts = "page could not be checked automatically"
    return True


async def verify(items: list[Discovery], *, concurrency: int = 8) -> list[Discovery]:
    """Drop items whose page is gone. Keep items a temporary error left unchecked."""
    slots = asyncio.Semaphore(concurrency)
    extractor = TrafilaturaExtractor(TrafilaturaExtractorConfig())

    async def check(item: Discovery) -> bool:
        async with slots:
            try:
                return await (_github(item, client) if item.repo else _page(item, client, extractor))
            except httpx.HTTPError as exc:
                item.status_facts = f"could not be checked ({type(exc).__name__})"
                return True

    async with httpx.AsyncClient(timeout=15) as client:
        alive = await asyncio.gather(*(check(item) for item in items))
    return [item for item, ok in zip(items, alive) if ok]
