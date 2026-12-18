"""News collection + sentiment scoring.

What this does
--------------
1. Pulls public RSS feeds (CoinDesk, Cointelegraph, Decrypt, CryptoSlate and a
   Google News crypto query) - no API key, no paid service.
2. Scores every headline with a crypto-tuned lexicon that understands
   negation ("SEC denies ETF approval" is not bullish) and intensity.
3. Weights each item by source trust and recency, then aggregates to a single
   number in [-1, +1] that the strategy ensemble consumes.

What this deliberately does NOT do
----------------------------------
It does not pretend to "know everything happening in the world".  Headlines
are noisy, lagging and frequently already priced in.  That is why sentiment is
one *input* with a capped weight, and why extreme negative sentiment is used
as a brake (block new entries) rather than as a trade trigger.
"""
from __future__ import annotations

import email.utils
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from .models import NewsItem, clamp

log = logging.getLogger("news")

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# ---------------------------------------------------------------------------
# lexicon: (weight, phrase).  Multi-word phrases are matched as substrings.
# ---------------------------------------------------------------------------
POSITIVE: list[tuple[float, str]] = [
    (1.0, "all-time high"), (1.0, "record high"), (0.9, "breakout"),
    (0.9, "surge"), (0.9, "soar"), (0.8, "rally"), (0.8, "bullish"),
    (0.8, "approval"), (0.8, "approved"), (0.9, "etf approval"),
    (0.8, "institutional"), (0.7, "inflow"), (0.7, "adoption"),
    (0.7, "partnership"), (0.7, "upgrade"), (0.6, "accumulate"),
    (0.6, "accumulation"), (0.6, "buyback"), (0.6, "burn"),
    (0.6, "halving"), (0.5, "recovery"), (0.5, "rebound"),
    (0.5, "gains"), (0.5, "profit"), (0.5, "outperform"),
    (0.5, "support"), (0.4, "launch"), (0.4, "integration"),
    (0.4, "mainstream"), (0.4, "optimism"), (0.4, "momentum"),
    (0.4, "demand"), (0.4, "whale buying"), (0.5, "rate cut"),
    (0.4, "dovish"), (0.4, "stimulus"), (0.5, "treasury"),
    (0.4, "reserve"), (0.3, "stable"), (0.3, "rise"), (0.3, "climb"),
]

NEGATIVE: list[tuple[float, str]] = [
    (1.0, "crash"), (1.0, "hack"), (1.0, "exploit"), (1.0, "rug pull"),
    (1.0, "bankruptcy"), (0.9, "plunge"), (0.9, "plummet"), (0.9, "collapse"),
    (0.9, "sell-off"), (0.9, "selloff"), (0.9, "liquidation"),
    (0.9, "insolvency"), (0.9, "stolen"), (0.8, "breach"),
    (0.8, "lawsuit"), (0.8, "sues"), (0.8, "fraud"), (0.8, "scam"),
    (0.8, "ban"), (0.8, "banned"), (0.8, "delist"), (0.8, "halt"),
    (0.8, "bearish"), (0.8, "dump"), (0.8, "outflow"), (0.8, "panic"),
    (0.7, "investigation"), (0.7, "warns"), (0.7, "warning"),
    (0.7, "recession"), (0.7, "default"), (0.7, "vulnerability"),
    (0.7, "hawkish"), (0.7, "rate hike"), (0.7, "inflation"),
    (0.7, "tariff"), (0.6, "outage"), (0.6, "shutdown"),
    (0.6, "fear"), (0.6, "risk-off"), (0.6, "downgrade"),
    (0.6, "probe"), (0.6, "charges"), (0.6, "subpoena"),
    (0.5, "falls"), (0.5, "drop"), (0.5, "slump"), (0.5, "sinks"),
    (0.5, "losses"), (0.5, "pressure"), (0.5, "unwind"),
    (0.5, "liquidations"), (0.4, "decline"), (0.4, "weak"),
    (0.4, "uncertainty"), (0.4, "delay"), (0.4, "rejected"),
    (0.4, "rejects"), (0.4, "war"), (0.4, "conflict"), (0.4, "sanctions"),
]

NEGATORS = {"not", "no", "never", "without", "denies", "denied", "unlikely", "fails"}
INTENSIFIERS = {"record", "massive", "huge", "major", "sharp", "surge", "plunge", "extreme"}

SOURCE_TRUST = {
    "reuters": 1.15,
    "bloomberg": 1.15,
    "coindesk": 1.0,
    "cointelegraph": 0.9,
    "decrypt": 0.9,
    "cryptoslate": 0.85,
    "google news": 0.7,
}

# events that deserve an immediate risk reduction regardless of score
SHOCK_TERMS = {"hack", "exploit", "breach", "bankruptcy", "insolvency", "rug pull", "stolen"}


@dataclass
class NewsSnapshot:
    score: float = 0.0
    items: list[NewsItem] = field(default_factory=list)
    fetched_ts: int = 0
    shock: bool = False
    shock_reason: str = ""
    headline_count: int = 0

    @property
    def label(self) -> str:
        if self.score >= 0.45:
            return "very positive"
        if self.score >= 0.15:
            return "positive"
        if self.score <= -0.45:
            return "very negative"
        if self.score <= -0.15:
            return "negative"
        return "neutral"

    def top(self, n: int = 3) -> list[NewsItem]:
        return sorted(self.items, key=lambda i: abs(i.score), reverse=True)[:n]


class NewsEngine:
    def __init__(self, config):
        self.enabled = bool(config.get("news.enabled", True))
        self.feeds: list[str] = list(config.get("news.feeds", []) or [])
        self.refresh_minutes = int(config.get("news.refresh_minutes", 15))
        self.max_age_hours = float(config.get("news.max_age_hours", 12))
        self._snapshot = NewsSnapshot()
        self._last_fetch = 0.0
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (compatible; crypto-bot/1.0; +https://example.local)",
                "Accept": "application/rss+xml, application/xml, text/xml, */*",
            }
        )

    # ------------------------------------------------------------------ api
    def snapshot(self, force: bool = False) -> NewsSnapshot:
        if not self.enabled:
            return NewsSnapshot()
        age = time.monotonic() - self._last_fetch
        if force or age > self.refresh_minutes * 60 or not self._snapshot.items:
            self.refresh()
        return self._snapshot

    def refresh(self) -> NewsSnapshot:
        items: list[NewsItem] = []
        for url in self.feeds:
            try:
                items.extend(self._fetch_feed(url))
            except Exception as exc:
                log.debug("feed failed %s: %s", url, exc)
        self._last_fetch = time.monotonic()

        cutoff = time.time() - self.max_age_hours * 3600
        fresh = [i for i in items if i.published / 1000 >= cutoff] or items
        self._snapshot = self._aggregate(fresh)
        log.info(
            "news refreshed: %d headlines, sentiment %+.2f (%s)",
            len(fresh),
            self._snapshot.score,
            self._snapshot.label,
        )
        return self._snapshot

    # --------------------------------------------------------------- parsing
    def _fetch_feed(self, url: str) -> list[NewsItem]:
        resp = self._session.get(url, timeout=12)
        resp.raise_for_status()
        source = _source_name(url)
        root = ET.fromstring(resp.content)

        out: list[NewsItem] = []
        # RSS 2.0
        for item in root.iter():
            tag = _local(item.tag)
            if tag not in ("item", "entry"):
                continue
            title = _child_text(item, "title")
            if not title:
                continue
            link = _child_text(item, "link")
            if not link:
                node = item.find("{http://www.w3.org/2005/Atom}link")
                if node is not None:
                    link = node.attrib.get("href", "")
            published = _parse_date(
                _child_text(item, "pubDate")
                or _child_text(item, "published")
                or _child_text(item, "updated")
                or _child_text(item, "dc:date")
            )
            clean = _clean(title)
            score, matched = score_text(clean)
            out.append(
                NewsItem(
                    title=clean,
                    source=source,
                    published=published,
                    url=link,
                    score=score,
                    matched=matched,
                )
            )
        return out

    # ----------------------------------------------------------- aggregation
    def _aggregate(self, items: list[NewsItem]) -> NewsSnapshot:
        if not items:
            return NewsSnapshot(fetched_ts=int(time.time() * 1000))

        now = time.time()
        total_w = 0.0
        weighted = 0.0
        shock = False
        shock_reason = ""

        for item in items:
            age_h = max(0.0, (now - item.published / 1000) / 3600)
            recency = math.exp(-age_h / 6.0)          # half-life ~4h
            trust = SOURCE_TRUST.get(item.source.lower(), 0.8)
            weight = recency * trust
            weighted += item.score * weight
            total_w += weight

            if abs(item.score) >= 0.6:
                for term in SHOCK_TERMS:
                    if term in item.title.lower() and item.score < 0:
                        shock = True
                        shock_reason = item.title[:120]
                        break

        score = clamp(weighted / total_w) if total_w else 0.0

        # a cluster of one-sided headlines is more meaningful than one story
        neg = sum(1 for i in items if i.score < -0.2)
        pos = sum(1 for i in items if i.score > 0.2)
        if neg >= 5 and neg > pos * 2:
            score = clamp(score - 0.08)
        if pos >= 5 and pos > neg * 2:
            score = clamp(score + 0.08)

        return NewsSnapshot(
            score=score,
            items=items,
            fetched_ts=int(now * 1000),
            shock=shock,
            shock_reason=shock_reason,
            headline_count=len(items),
        )


# ---------------------------------------------------------------------------
# text scoring
# ---------------------------------------------------------------------------
def score_text(text: str) -> tuple[float, list[str]]:
    lowered = f" {text.lower()} "
    tokens = re.findall(r"[a-z0-9\-']+", lowered)
    matched: list[str] = []
    raw = 0.0

    for weight, phrase in POSITIVE:
        if phrase in lowered:
            if _negated(lowered, phrase):
                raw -= weight * 0.8
                matched.append(f"!{phrase}")
            else:
                raw += weight
                matched.append(phrase)
    for weight, phrase in NEGATIVE:
        if phrase in lowered:
            if _negated(lowered, phrase):
                raw += weight * 0.8
                matched.append(f"!{phrase}")
            else:
                raw -= weight
                matched.append(phrase)

    if not matched:
        return 0.0, []

    boost = 1.0
    if any(word in tokens for word in INTENSIFIERS):
        boost = 1.25

    # saturating map so one dramatic headline cannot dominate the average
    score = math.tanh(raw * boost / 1.8)
    return clamp(score), matched


def _negated(text: str, phrase: str) -> bool:
    idx = text.find(phrase)
    if idx < 0:
        return False
    window = text[max(0, idx - 30) : idx]
    words = re.findall(r"[a-z']+", window)
    return any(w in NEGATORS for w in words[-3:])


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _local(tag: str) -> str:
    return tag.split("}")[-1].lower()


def _child_text(node: ET.Element, name: str) -> str:
    for child in node:
        if _local(child.tag) == name.lower():
            return (child.text or "").strip()
    return ""


def _clean(text: str) -> str:
    text = _TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def _parse_date(raw: str) -> int:
    if not raw:
        return int(time.time() * 1000)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (TypeError, ValueError):
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return int(time.time() * 1000)


def _source_name(url: str) -> str:
    host = url.split("//")[-1].split("/")[0].lower()
    if "coindesk" in host:
        return "coindesk"
    if "cointelegraph" in host:
        return "cointelegraph"
    if "decrypt" in host:
        return "decrypt"
    if "cryptoslate" in host:
        return "cryptoslate"
    if "news.google" in host:
        return "google news"
    if "reuters" in host:
        return "reuters"
    return host.replace("www.", "")
