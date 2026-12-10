#!/usr/bin/env python3
"""Read-only GammaFlip public daily GEX context. Never gates or creates a trade signal."""
import re
import threading
import time
import urllib.request
from html.parser import HTMLParser

URL = "https://gammaflip.io/gex"
SUPPORTED = {"BTC", "ETH", "SOL", "XRP", "HYPE"}
_CACHE = {}
_LOCK = threading.RLock()
_TTL = 1800


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._row = None
        self._cell = None
        self._parts = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = tag
            self._parts = []

    def handle_data(self, data):
        if self._cell:
            value = " ".join(data.split())
            if value:
                self._parts.append(value)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell:
            self._row.append(" ".join(self._parts).strip())
            self._cell = None
            self._parts = []
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


def _number(value):
    try:
        cleaned = str(value).replace(",", "").replace("$", "").strip()
        match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
        return float(match.group(0)) if match else None
    except (TypeError, ValueError):
        return None


def _parse(html):
    parser = _TableParser()
    parser.feed(html)
    result = {}
    for row in parser.rows:
        if len(row) < 6:
            continue
        first = row[0].upper()
        coin = next((c for c in SUPPORTED if re.search(r"\b" + c + r"\b", first)), None)
        if not coin:
            continue
        regime_text = row[5].strip().lower()
        if "positive" in regime_text:
            regime = "POSITIVE"
        elif "negative" in regime_text:
            regime = "NEGATIVE"
        else:
            continue
        spot, flip, p1, n1 = (_number(x) for x in row[1:5])
        if not all(x is not None and x > 0 for x in (spot, flip, p1, n1)):
            continue
        result[coin] = {
            "coin": coin, "spot": spot, "gamma_flip": flip,
            "p1": p1, "n1": n1, "regime": regime,
            "source": "GammaFlip public daily GEX snapshot",
            "url": URL,
        }
    return result


def get_public_levels(coin):
    coin = str(coin or "").upper()
    if coin not in SUPPORTED:
        return None
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(coin)
        if cached and now - cached[0] < _TTL:
            return cached[1]
    request = urllib.request.Request(
        URL,
        headers={"User-Agent": "Shri-Jagdamba-Shakti-Dashboard/1.0", "Accept": "text/html"},
    )
    try:
        with urllib.request.urlopen(request, timeout=6) as response:
            if response.status != 200:
                raise RuntimeError("GammaFlip public page HTTP " + str(response.status))
            html = response.read(2_000_000).decode("utf-8", "replace")
        levels = _parse(html).get(coin)
        if not levels:
            raise RuntimeError("daily public GEX row not found for " + coin)
        with _LOCK:
            _CACHE[coin] = (time.monotonic(), levels)
        return levels
    except Exception as exc:
        # Preserve last known successful values, but label them as cached and never
        # allow this optional context feed to stop the core futures/options scanner.
        with _LOCK:
            old = _CACHE.get(coin)
        if old:
            stale = dict(old[1])
            stale["cached"] = True
            stale["warning"] = str(exc)[:120]
            return stale
        return None


def format_gammaflip_context(coin, current_price=None):
    """One compact, explicitly daily-context-only line for Telegram alerts."""
    levels = get_public_levels(coin)
    if not levels:
        return "GammaFlip: daily public level unavailable; core signal unchanged."
    flip = levels["gamma_flip"]
    relation = ""
    try:
        price = float(current_price)
        if price > 0:
            relation = " | current price " + ("above" if price >= flip else "below") + " flip"
    except (TypeError, ValueError):
        pass
    age = " | cached fallback" if levels.get("cached") else ""
    return (
        "GammaFlip daily context (not a live trigger): "
        + levels["regime"] + " gamma | flip " + format(flip, ".8g")
        + " | P1 " + format(levels["p1"], ".8g")
        + " | N1 " + format(levels["n1"], ".8g")
        + relation + age
    )
