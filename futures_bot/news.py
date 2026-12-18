"""Global crypto / macro / geopolitical intelligence.

Design constraints
------------------
* no paid API keys, no scraping behind logins;
* every headline is timestamped and source-weighted;
* a single shocking headline can put the system in risk-off mode, but news is
  never a standalone entry trigger (weights are capped by the agents config);
* macro context (DXY, US 10y yield, Fear & Greed) is fetched separately and
  degrades gracefully when a provider is unavailable.
"""
from __future__ import annotations

import email.utils
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import requests

from bot.news import SHOCK_TERMS, SOURCE_TRUST, score_text

from .models import MacroView, NewsItemView, NewsView, clamp, now_ms

log = logging.getLogger("futures.news")

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_CRYPTO_HINTS = {
    "crypto", "bitcoin", "ethereum", "blockchain", "token", "defi", "nft",
    "exchange", "stablecoin", "altcoin", "solana", "binance", "coinbase",
    "etf", "web3", "mining", "wallet",
}
_GEO_HINTS = {
    "war", "military", "missile", "troops", "invasion", "sanctions",
    "conflict", "geopolitical", "nato", "russia", "ukraine", "israel",
    "iran", "taiwan", "china", "coup", "election", "tariff", "trade war",
    "embargo", "strait", "attack", "ceasefire", "border",
}
_MACRO_HINTS = {
    "federal reserve", "fed", "interest rate", "inflation", "cpi", "gdp",
    "unemployment", "jobs report", "treasury", "yield", "dollar", "dxy",
    "recession", "monetary policy", "ecb", "boj", "stimulus", "debt ceiling",
}

_CATEGORY_BY_FEED = {
    "coindesk": "crypto", "cointelegraph": "crypto", "decrypt": "crypto",
    "cryptoslate": "crypto",
}


class NewsEngine:
    def __init__(self, config):
        self.cfg = config
        self.enabled = bool(config.get("news.enabled", True))
        self.crypto_feeds = list(config.get("news.feeds", []) or [])
        self.macro_feeds = list(config.get("news.macro_feeds", []) or [])
        self.refresh_minutes = max(1, int(config.get("news.refresh_minutes", 10)))
        self.max_age_hours = float(config.get("news.max_age_hours", 12))
        self.max_headlines = int(config.get("news.max_headlines", 120))
        self.timeout = int(config.get("news.timeout_seconds", 12))
        self.fng_url = str(config.get("news.fear_greed_url", ""))
        self.dxy_url = str(config.get("news.dxy_url", ""))
        self.yields_url = str(config.get("news.yields_url", ""))
        self.risk_off_threshold = float(config.get("news.risk_off_threshold", -0.45))
        self.risk_on_threshold = float(config.get("news.risk_on_threshold", 0.30))

        self._view = NewsView()
        self._last_fetch = 0.0
        self._macro = MacroView()
        self._last_macro = 0.0
        self._macro_warnings: list[str] = []
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; futures-bot/1.0)",
            "Accept": "application/rss+xml, application/atom+xml, text/xml, */*",
        })

    # ------------------------------------------------------------------ api
    def snapshot(self, force: bool = False) -> NewsView:
        if not self.enabled:
            return NewsView(ts=now_ms())
        stale = time.time() - self._last_fetch > self.refresh_minutes * 60
        if force or stale or not self._view.ts:
            self._view = self._refresh()
            self._last_fetch = time.time()
        return self._view

    def macro(self, force: bool = False) -> MacroView:
        if not self.enabled:
            return MacroView(ts=now_ms())
        if force or time.time() - self._last_macro > self.refresh_minutes * 60 or not self._macro.ts:
            self._macro = self._refresh_macro()
            self._last_macro = time.time()
        return self._macro

    def shock(self) -> tuple[bool, str]:
        view = self.snapshot()
        cutoff = now_ms() - 6 * 3_600_000
        for item in view.headlines:
            if item.published and item.published >= cutoff and item.score <= -0.5:
                title = item.title.lower()
                for term in SHOCK_TERMS:
                    if term in title:
                        return True, f"{term}: {item.title[:160]}"
        return False, ""

    # -------------------------------------------------------------- fetching
    def _refresh(self) -> NewsView:
        items: list[NewsItemView] = []
        for url in self.crypto_feeds[:12]:
            items.extend(self._fetch_feed(url, default_category="crypto"))
        for url in self.macro_feeds[:12]:
            items.extend(self._fetch_feed(url, default_category="macro"))

        # de-duplicate by normalised title
        seen: set[str] = set()
        unique: list[NewsItemView] = []
        for item in sorted(items, key=lambda i: i.published, reverse=True):
            key = re.sub(r"[^a-z0-9]+", "", item.title.lower())[:90]
            if not key or key in seen:
                continue
            seen.add(key)
            unique.append(item)
            if len(unique) >= self.max_headlines:
                break

        crypto_items = [i for i in unique if i.category == "crypto"]
        macro_items = [i for i in unique if i.category == "macro"]
        geo_items = [i for i in unique if i.category == "geopolitical"]
        crypto = self._aggregate(crypto_items)
        macro = self._aggregate(macro_items)
        geo = self._aggregate(geo_items)
        combined = clamp(0.6 * crypto + 0.25 * macro + 0.15 * geo)
        confidence = self._confidence(unique)

        label = "neutral"
        if combined >= 0.45:
            label = "very positive"
        elif combined >= 0.15:
            label = "positive"
        elif combined <= -0.45:
            label = "very negative"
        elif combined <= -0.15:
            label = "negative"

        view = NewsView(
            crypto=crypto,
            macro=macro,
            geopolitical=geo,
            confidence=confidence,
            count=len(unique),
            ts=now_ms(),
            label=label,
            headlines=unique[:40],
            macro_view=self.macro(),
            warnings=list(self._macro_warnings),
        )
        return view

    def _fetch_feed(self, url: str, default_category: str) -> list[NewsItemView]:
        try:
            resp = self._session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:
            log.debug("feed failed %s: %s", url, exc)
            return []

        entries = list(root.iter("item")) or list(root.iter("entry"))
        out: list[NewsItemView] = []
        source_hint = _source_from_url(url)
        for entry in entries[:60]:
            title = _text(entry, "title")
            if not title:
                continue
            link = _link(entry)
            published = _published(entry)
            if published and (time.time() - published / 1000) > self.max_age_hours * 3600:
                continue
            source = _text(entry, "source") or source_hint or "unknown"
            category = self._categorize(title, default_category, source)
            score, matched = score_text(title)
            if score == 0.0:
                score, matched = score_text(f"{title} {_text(entry, 'description')[:300]}")
            trust = _trust(source)
            out.append(NewsItemView(
                title=title.strip()[:300],
                source=source.strip()[:80],
                url=link,
                published=published or now_ms(),
                score=clamp(score * trust),
                matched=matched[:8],
                category=category,
            ))
        return out

    def _categorize(self, title: str, default: str, source: str) -> str:
        lowered = title.lower()
        if any(word in lowered for word in _GEO_HINTS):
            return "geopolitical"
        if any(word in lowered for word in _CRYPTO_HINTS):
            return "crypto"
        if any(word in lowered for word in _MACRO_HINTS):
            return "macro"
        src = source.lower()
        for key, category in _CATEGORY_BY_FEED.items():
            if key in src:
                return category
        return default

    def _aggregate(self, items: Iterable[NewsItemView]) -> float:
        total = 0.0
        weight_sum = 0.0
        now = time.time()
        for item in items:
            age_h = max(0.0, (now - item.published / 1000) / 3600.0) if item.published else 6.0
            recency = math.exp(-age_h / max(1.0, self.max_age_hours / 2.0))
            trust = _trust(item.source)
            weight = max(0.05, recency * trust)
            total += item.score * weight
            weight_sum += weight
        return clamp(total / weight_sum) if weight_sum else 0.0

    def _confidence(self, items: list[NewsItemView]) -> float:
        if not items:
            return 0.0
        now = time.time()
        recent = 0
        for item in items:
            if item.published and (now - item.published / 1000) < 6 * 3600:
                recent += 1
        coverage = min(1.0, len(items) / 30.0)
        freshness = min(1.0, recent / 8.0)
        agreement = _agreement([i.score for i in items])
        return clamp(0.20 + 0.30 * coverage + 0.25 * freshness + 0.25 * agreement, 0.0, 1.0)

    # ---------------------------------------------------------------- macro
    def _refresh_macro(self) -> MacroView:
        warnings: list[str] = []
        fng, fng_ok = self._fear_greed(warnings)
        dxy, dxy_ok = self._dxy(warnings)
        yields, yields_ok = self._yields(warnings)
        risk_on = clamp(
            -0.45 * dxy - 0.35 * yields + 0.20 * ((fng - 50) / 50.0)
        )
        self._macro_warnings = warnings
        return MacroView(
            risk_on=risk_on,
            dxy_trend=dxy,
            yields_trend=yields,
            fear_greed=int(fng),
            ts=now_ms(),
            warnings=warnings,
        )

    def _fear_greed(self, warnings: list[str]) -> tuple[int, bool]:
        if not self.fng_url:
            return 50, False
        try:
            resp = self._session.get(self.fng_url, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
            rows = payload.get("data") or []
            value = int(float(rows[0]["value"])) if rows else 50
            return max(0, min(100, value)), True
        except Exception as exc:
            warnings.append(f"fear & greed unavailable: {exc}")
            return 50, False

    def _csv_series(self, url: str, warnings: list[str], label: str) -> list[float]:
        if not url:
            return []
        try:
            resp = self._session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            lines = resp.text.splitlines()
            values: list[float] = []
            for line in lines[1:]:
                parts = line.split(",")
                if len(parts) < 2:
                    continue
                raw = parts[-1].strip()
                if raw in {"", ".", "null", "NA"}:
                    continue
                try:
                    values.append(float(raw))
                except ValueError:
                    continue
            return values[-30:]
        except Exception as exc:
            warnings.append(f"{label} unavailable: {exc}")
            return []

    def _dxy(self, warnings: list[str]) -> tuple[float, bool]:
        values = self._csv_series(self.dxy_url, warnings, "DXY")
        if len(values) < 6:
            return 0.0, False
        change = (values[-1] - values[-6]) / values[-6] * 100.0
        return clamp(change / 2.5), True

    def _yields(self, warnings: list[str]) -> tuple[float, bool]:
        values = self._csv_series(self.yields_url, warnings, "US10Y")
        if len(values) < 6:
            return 0.0, False
        change = values[-1] - values[-6]
        return clamp(change / 0.35), True

    def to_dict(self) -> dict[str, Any]:
        return self._view.to_dict()


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------
def _text(entry: ET.Element, tag: str) -> str:
    for node in entry.iter():
        name = node.tag.split("}")[-1].lower()
        if name == tag and node.text:
            return _WS_RE.sub(" ", _TAG_RE.sub(" ", node.text)).strip()
    return ""


def _link(entry: ET.Element) -> str:
    for node in entry.iter():
        name = node.tag.split("}")[-1].lower()
        if name == "link":
            href = node.attrib.get("href")
            if href:
                return href.strip()
            if node.text:
                return node.text.strip()
    return ""


def _published(entry: ET.Element) -> int:
    for tag in ("pubDate", "published", "updated", "date"):
        raw = _text(entry, tag)
        if not raw:
            continue
        try:
            dt = email.utils.parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except Exception:
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except Exception:
                continue
    return 0


def _source_from_url(url: str) -> str:
    match = re.search(r"https?://([^/]+)", url or "")
    if not match:
        return ""
    host = match.group(1).lower().replace("www.", "")
    return host.split(".")[0]


def _trust(source: str) -> float:
    lowered = (source or "").lower()
    for name, trust in SOURCE_TRUST.items():
        if name in lowered:
            return trust
    return 0.75


def _agreement(scores: list[float]) -> float:
    if not scores:
        return 0.0
    # 1 when every headline points the same way, 0 when evenly split
    mean = sum(scores) / len(scores)
    if mean == 0:
        return 0.0
    same = sum(1 for s in scores if (s > 0) == (mean > 0)) / len(scores)
    return max(0.0, (same - 0.5) * 2.0)


__all__ = ["NewsEngine"]
