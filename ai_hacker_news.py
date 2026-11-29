"""Public RSS news evidence for the isolated AI Hacker paper lab.

This is a lightweight, explainable news-risk filter, not an LLM or investment
recommendation. It requires two independent feeds with recent coin-relevant items.
"""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET


FEEDS = {
    "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "cointelegraph": "https://cointelegraph.com/rss",
}
COIN_TERMS = {
    "BTC": ("bitcoin", "btc"),
    "ETH": ("ethereum", "ether", "eth"),
    "BNB": ("binance coin", "bnb", "binance"),
    "ZEC": ("zcash", "zec"),
}
HIGH_RISK_TERMS = (
    "hack", "exploit", "breach", "lawsuit", "ban ", "banned",
    "liquidation", "outage", "halt", "delist", "crash", "vulnerability",
)
POSITIVE_TERMS = ("approved", "approval", "inflow", "adoption", "launch", "partnership", "record high")
NEGATIVE_TERMS = ("reject", "rejected", "outflow", "lawsuit", "hack", "exploit", "ban", "liquidation", "crash")


def _fetch_feed(url, timeout=8):
    request = Request(url, headers={
        "Accept": "application/rss+xml, application/xml, text/xml",
        "User-Agent": "LiveMarketDashboard-AIHacker/1.0",
    })
    with urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError("RSS HTTP " + str(response.status))
        return response.read()


def _item_date(value):
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def analyze_news(coin, fetch_bytes=None, now_ms=None, max_age_ms=24 * 60 * 60 * 1000):
    coin = str(coin).upper()
    if coin not in COIN_TERMS:
        return None, {"status": "UNSUPPORTED_COIN", "headlines": []}
    fetch_bytes = fetch_bytes or _fetch_feed
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    relevant_sources, headlines, errors = set(), [], []
    for source, url in FEEDS.items():
        try:
            root = ET.fromstring(fetch_bytes(url))
            for item in root.findall(".//item"):
                title = (item.findtext("title") or "").strip()
                description = (item.findtext("description") or "").strip()
                text = (title + " " + description).lower()
                if not any(term in text for term in COIN_TERMS[coin]):
                    continue
                published = _item_date(item.findtext("pubDate") or "")
                if published is None or published > now_ms or now_ms - published > max_age_ms:
                    continue
                relevant_sources.add(source)
                headlines.append({
                    "source": source,
                    "title": title[:240],
                    "published_at_ms": published,
                })
        except Exception as exc:
            errors.append(source + ": " + str(exc)[:120])

    searchable = " ".join(item["title"].lower() for item in headlines)
    negative = sum(searchable.count(term) for term in NEGATIVE_TERMS)
    positive = sum(searchable.count(term) for term in POSITIVE_TERMS)
    high_risk = any(term in searchable for term in HIGH_RISK_TERMS)
    evidence = None
    if len(relevant_sources) >= 2:
        evidence = {
            "reviewed": True,
            "timestamp_ms": now_ms,
            "source_count": len(relevant_sources),
            "risk_level": "HIGH" if high_risk else "NORMAL",
            "sentiment": "POSITIVE" if positive > negative else ("NEGATIVE" if negative > positive else "MIXED"),
        }
    return evidence, {
        "status": "OK" if evidence else "INSUFFICIENT_INDEPENDENT_NEWS",
        "sources_with_relevant_news": sorted(relevant_sources),
        "headlines": headlines[:12],
        "errors": errors,
        "sentiment": evidence.get("sentiment") if evidence else "UNKNOWN",
        "risk_level": evidence.get("risk_level") if evidence else "UNKNOWN",
        "note": "RSS headlines are a limited news-risk check, not full on-chain or fundamental due diligence.",
    }
