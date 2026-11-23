"""News grounding for POLITICAL_RISK_AGENT.

The original project used "Grounding with Bing Search". Here the provider is
pluggable:
  * GdeltNews   - the free GDELT DOC 2.0 API (global news, no key needed)
  * FixtureNews - offline sample headlines for tests and demos

Swap in a Bedrock Agent action group, a Lambda scraper, or a commercial news
API by implementing `NewsProvider.search`.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Protocol

import httpx

from ..config import Settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    source: str
    published: str  # YYYY-MM-DD or ""

    def to_dict(self) -> dict:
        return asdict(self)


class NewsProvider(Protocol):
    def search(self, country: str, max_results: int = 8) -> list[Article]: ...


class GdeltNews:
    URL = "https://api.gdeltproject.org/api/v2/doc/doc"
    TOPICS = "(tariff OR sanctions OR strike OR \"export controls\" OR port OR protest OR election OR conflict)"
    MIN_INTERVAL_S = 5.5  # GDELT asks for at most one request every 5 seconds

    def __init__(self, timeout: float = 15.0, fallback: NewsProvider | None = None) -> None:
        self._client = httpx.Client(timeout=timeout, headers={"User-Agent": "riskwise-poc/0.1"})
        self._fallback = fallback
        self._lock = threading.Lock()
        self._last_call = 0.0

    def search(self, country: str, max_results: int = 8) -> list[Article]:
        params = {
            "query": f'"{country}" {self.TOPICS} sourcelang:english',
            "mode": "artlist",
            "format": "json",
            "maxrecords": str(max_results),
            "timespan": "30d",
            "sort": "datedesc",
        }
        try:
            with self._lock:
                wait = self.MIN_INTERVAL_S - (time.monotonic() - self._last_call)
                if wait > 0:
                    time.sleep(wait)
                resp = self._client.get(self.URL, params=params)
                self._last_call = time.monotonic()
            resp.raise_for_status()
            data = resp.json()  # GDELT sends plain text when rate-limited, so this raises
        except Exception as exc:
            log.warning("GDELT search failed for %s: %s", country, exc)
            return self._fallback.search(country, max_results) if self._fallback else []

        articles = []
        for a in data.get("articles", [])[:max_results]:
            seen = a.get("seendate", "")
            published = f"{seen[0:4]}-{seen[4:6]}-{seen[6:8]}" if len(seen) >= 8 else ""
            articles.append(Article(a.get("title", "").strip(), a.get("url", ""), a.get("domain", ""), published))
        return articles


_SAMPLE_HEADLINES: dict[str, list[str]] = {
    "Germany": [
        "Port workers in Hamburg announce rolling strike over wage talks",
        "EU weighs new tariff measures on imported electrical steel",
        "German industrial output stabilises after weak quarter",
    ],
    "South Korea": [
        "Transformer makers report record backlog as grid demand surges",
        "Metalworkers union threatens strike at heavy-industry shipyards",
        "Seoul responds to new US export controls on advanced equipment",
        "Freight rates from Busan rise amid port congestion",
    ],
    "China": [
        "Beijing expands export controls on graphite and rare-earth inputs",
        "US raises tariff rates on Chinese HVAC components",
        "Shanghai port throughput hits new monthly high",
        "Sanctions list adds several industrial machinery suppliers",
    ],
    "Mexico": [
        "Nearshoring boom lifts Monterrey manufacturing capacity",
        "Rail blockade by protest groups delays northbound freight",
    ],
    "Vietnam": [
        "Vietnam electronics exports grow on new trade agreements",
        "Power supply in northern industrial zones improves",
    ],
    "Japan": [
        "Yen weakness keeps Japanese capital equipment competitive",
        "Robotics makers expand capacity to meet overseas demand",
    ],
}


class FixtureNews:
    """Offline sample data. Titles are tagged [Sample] so they're never mistaken for real news."""

    def search(self, country: str, max_results: int = 8) -> list[Article]:
        slug = country.lower().replace(" ", "-")
        return [
            Article(f"[Sample] {title}", f"https://example.com/sample/{slug}/{i + 1}", "sample-fixture", "")
            for i, title in enumerate(_SAMPLE_HEADLINES.get(country, [])[:max_results])
        ]


def get_news_provider(settings: Settings) -> NewsProvider:
    if settings.news_provider == "gdelt":
        return GdeltNews(fallback=FixtureNews())
    return FixtureNews()
