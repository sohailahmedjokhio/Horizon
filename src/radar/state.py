"""Persistent radar memory: past reports, covered projects and deliveries.

The directory is published on a branch, so it must never hold addresses or secrets.
"""

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..common.files import atomic_write_text
from ..processing.deduplication import deduplication_url_key
from .models import Discovery, Report

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
REJECTED_DAYS = 14
_NOT_REPOSITORIES = {
    "about", "apps", "blog", "collections", "customer-stories", "enterprise", "features", "login",
    "marketplace", "orgs", "readme", "search", "security", "settings", "sponsors", "topics", "trending",
}


def github_repo(url: str) -> str | None:
    """Return ``owner/repo`` for any URL inside a GitHub repository."""
    parsed = urlsplit(url)
    if (parsed.hostname or "").lower().removeprefix("www.") != "github.com":
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0].lower() in _NOT_REPOSITORIES:
        return None
    return f"{parts[0]}/{parts[1].removesuffix('.git')}"


def url_key(url: str) -> str:
    if repo := github_repo(url):
        return f"github:{repo.lower()}"
    _, _, _, host, _, path, query = deduplication_url_key(url)
    return f"url:{host.removeprefix('www.')}{path}" + (f"?{query}" if query else "")


def name_key(name: str) -> str | None:
    """Match one product across sites. Short names are too ambiguous to compare."""
    key = re.sub(r"[\W_]+", "", name.rsplit("/", 1)[-1].casefold())
    return f"name:{key}" if len(key) >= 5 else None


class RadarState:
    def __init__(self, root: Path):
        self.root = root
        self.reports_dir = root / "reports"
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.covered: dict[str, dict[str, Any]] = self._read("covered.json")
        self.rejected: dict[str, str] = self._read("rejected.json")
        self.deliveries: dict[str, dict[str, Any]] = self._read("deliveries.json")

    def _read(self, name: str) -> dict:
        path = self.root / name
        # A corrupt file must stop the run: treating it as empty would resend and repeat.
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(value, dict):
            raise ValueError(f"Invalid radar state file: {path}")
        return value

    def _write(self, name: str, value: dict) -> None:
        text = json.dumps(value, indent=1, ensure_ascii=False, sort_keys=True)
        atomic_write_text(self.root / name, text + "\n")

    def report_path(self, day: str) -> Path:
        if not DATE_RE.fullmatch(day):
            raise ValueError(f"Invalid report date: {day!r}")
        return self.reports_dir / f"{day}.json"

    def load_report(self, day: str) -> Report | None:
        path = self.report_path(day)
        return Report.model_validate_json(path.read_text(encoding="utf-8")) if path.exists() else None

    def report_days(self) -> list[str]:
        return sorted(path.stem for path in self.reports_dir.glob("*.json") if DATE_RE.fullmatch(path.stem))

    def previous(self, discovery: Discovery, *, before: str) -> dict[str, Any] | None:
        """Return earlier coverage, ignoring the same day so a forced rerun can replace it."""
        for key in (url_key(discovery.url), name_key(discovery.name)):
            if key and (entry := self.covered.get(key)) and entry["date"] < before:
                return entry
        return None

    def was_rejected(self, url: str, today: str) -> bool:
        cutoff = (date.fromisoformat(today) - timedelta(days=REJECTED_DAYS)).isoformat()
        return cutoff <= self.rejected.get(url_key(url), "") < today

    def save_report(self, report: Report, rejected: list[Discovery]) -> None:
        # A forced rerun replaces the day, so forget what the discarded version covered.
        self.covered = {k: v for k, v in self.covered.items() if v["date"] != report.date}
        for item in report.discoveries:
            entry = {"date": report.date, "name": item.name, "stars": item.stars}
            for key in (url_key(item.url), name_key(item.name)):
                if key:
                    self.covered[key] = entry
        cutoff = (date.fromisoformat(report.date) - timedelta(days=REJECTED_DAYS)).isoformat()
        self.rejected = {k: day for k, day in self.rejected.items() if day >= cutoff}
        self.rejected.update({url_key(item.url): report.date for item in rejected})
        self._write("covered.json", self.covered)
        self._write("rejected.json", self.rejected)
        # Last, because an existing report marks the day as generated.
        atomic_write_text(self.report_path(report.date), report.model_dump_json(indent=1) + "\n")

    def mark_delivered(self, day: str, recipients: int, sent_at: str) -> None:
        self.deliveries[day] = {"recipients": recipients, "sent_at": sent_at}
        self._write("deliveries.json", self.deliveries)
