"""
GDELT Disruption MCP Connector (SRC-GDELT)
==========================================

A Model Context Protocol server for the GDELT DOC 2.0 API. It serves SRC-GDELT
for the Bottleneck framework (M0.5) "killer-watchlist": a near-real-time scan of
global news for SUPPLY DISRUPTIONS — strikes, plant fires, export bans, force
majeure, shutdowns — around a commodity, company, or node.

Tools:
  * disruption_scan -> name a subject (a commodity/company/node); the tool ANDs it
                       with a built-in disruption lexicon and returns recent
                       matching news (title, date, source, country, url) + a count
  * news_volume     -> the coverage-volume timeline for a query, to catch a SPIKE
                       (a disruption igniting), with a simple spike read
  * news_search     -> raw GDELT ArtList passthrough (full query-operator support)
                       for custom searches

No API key required (GDELT is free + open). Rolling ~3-month window only -> the
data is latest-window, so SRC-GDELT is PIT_NONE: snapshot daily (archiver) or the
"was the disruption present at the signal date" backtest is impossible. Key per
the blueprint = event + time.

Transports: stdio (default) or streamable-http (MCP_TRANSPORT=http -> /mcp).
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

BASE = os.environ.get("GDELT_BASE", "https://api.gdeltproject.org/api/v2/doc/doc")
MAX_RPS = float(os.environ.get("GDELT_MAX_RPS", "2"))
USER_AGENT = os.environ.get("GDELT_USER_AGENT", "gdelt-disruption-mcp/1.0")

# What a supply disruption looks like in the news (OR-joined into the query).
DISRUPTION_TERMS = [
    "strike", '"force majeure"', '"export ban"', '"export controls"',
    "shutdown", "fire", "explosion", "outage", '"production halt"',
    "curtailment", "sabotage", "flooding", "earthquake", "shortage",
    '"supply disruption"',
]

_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
mcp = FastMCP("gdelt-disruption", transport_security=_security)


# ----------------------------------------------------------------------------
# HTTP layer
# ----------------------------------------------------------------------------

class _RateLimiter:
    def __init__(self, rps: float) -> None:
        self._min_interval = 1.0 / rps
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            delta = time.monotonic() - self._last
            if delta < self._min_interval:
                await asyncio.sleep(self._min_interval - delta)
            self._last = time.monotonic()


_limiter = _RateLimiter(MAX_RPS)


async def _gdelt(params: dict) -> Any:
    await _limiter.wait()
    p = dict(params)
    p["format"] = "json"
    async with httpx.AsyncClient(timeout=45.0, follow_redirects=True,
                                 headers={"User-Agent": USER_AGENT}) as c:
        r = await c.get(BASE, params=p)
    txt = (r.text or "").strip()
    if r.status_code >= 400:
        raise RuntimeError(f"GDELT {r.status_code}: {txt[:200] or '(empty)'}")
    if not txt:
        return {}
    # GDELT returns an HTML/plain error page (not JSON) for malformed queries
    if txt[0] not in "{[":
        raise RuntimeError(f"GDELT rejected the query: {txt[:200]}")
    try:
        return r.json()
    except Exception:
        raise RuntimeError(f"GDELT non-JSON: {txt[:200]}")


def _quote(subject: str) -> str:
    s = subject.strip()
    return f'"{s}"' if (" " in s and not s.startswith('"')) else s


def _articles(body: Any) -> list[dict]:
    arts = (body or {}).get("articles") if isinstance(body, dict) else None
    out = []
    for a in arts or []:
        out.append({
            "title": a.get("title"),
            "seendate": a.get("seendate"),
            "domain": a.get("domain"),
            "source_country": a.get("sourcecountry"),
            "language": a.get("language"),
            "url": a.get("url"),
        })
    return out


# ----------------------------------------------------------------------------
# Tools
# ----------------------------------------------------------------------------

@mcp.tool()
async def disruption_scan(subject: str, extra_terms: str | None = None,
                          timespan: str = "1w", max_records: int = 50) -> dict:
    """Scan global news for supply DISRUPTIONS around a subject (killer-watchlist).

    ANDs your subject with a built-in disruption lexicon (strike, fire, export
    ban, force majeure, shutdown, curtailment, ...) and returns recent matching
    articles, newest first.

    Args:
        subject: Commodity / company / node, e.g. "gallium" or "Yunnan smelter".
        extra_terms: Optional extra OR-terms to add to the lexicon (space/OR-separated).
        timespan: Lookback window: e.g. "24H", "3d", "1w" (default), "1m", "3m".
        max_records: Max articles (default 50, up to 250).
    Returns:
        Matching articles (title, date, source, country, url) and a count.
    """
    subj = _quote(subject)
    terms = list(DISRUPTION_TERMS)
    if extra_terms:
        terms += [t for t in extra_terms.replace(" OR ", " ").split() if t]
    query = f"{subj} ({' OR '.join(terms)})"
    try:
        body = await _gdelt({"query": query, "mode": "artlist",
                             "timespan": timespan, "sort": "datedesc",
                             "maxrecords": str(max(1, min(max_records, 250)))})
    except RuntimeError as e:
        return {"subject": subject, "found": False, "note": str(e)}
    arts = _articles(body)
    return {
        "subject": subject, "timespan": timespan, "found": bool(arts),
        "article_count": len(arts),
        "query_used": query,
        "articles": arts,
        "note": "Disruption news for the killer-watchlist. A cluster of fresh "
                "hits = a live disruption; pair with news_volume for the spike."
                if arts else
                "No disruption news in this window — quiet (no flag right now).",
        "pit_note": "GDELT is latest-window only (PIT_NONE). Snapshot daily to "
                    "backtest whether a disruption was present at a signal date.",
    }


@mcp.tool()
async def news_volume(query: str, timespan: str = "3m") -> dict:
    """Coverage-volume timeline for a query — catch a SPIKE (disruption igniting).

    Args:
        query: GDELT query (e.g. 'gallium ("export ban" OR shortage)').
        timespan: Window, e.g. "1m", "3m" (default), "6m".
    Returns:
        The daily volume series and a spike read (latest vs the window average).
    """
    try:
        body = await _gdelt({"query": query, "mode": "timelinevol",
                             "timespan": timespan})
    except RuntimeError as e:
        return {"query": query, "found": False, "note": str(e)}
    tl = (body or {}).get("timeline") or []
    data = (tl[0].get("data") if tl else []) or []
    series = [{"date": d.get("date"), "value": d.get("value")} for d in data
              if d.get("value") is not None]
    if len(series) < 3:
        return {"query": query, "found": False,
                "note": "Not enough timeline data for a spike read."}
    vals = [s["value"] for s in series]
    latest = vals[-1]
    avg = sum(vals) / len(vals)
    peak = max(vals)
    ratio = round(latest / avg, 2) if avg else None
    if ratio is None:
        read = "n/a"
    elif ratio >= 2:
        read = "SPIKING (latest >=2x window average — coverage igniting)"
    elif ratio >= 1.3:
        read = "elevated"
    elif latest >= peak * 0.95:
        read = "at window high"
    else:
        read = "normal / quiet"
    return {"query": query, "timespan": timespan, "found": True,
            "latest_value": latest, "window_average": round(avg, 4),
            "latest_vs_avg_x": ratio, "spike_read": read,
            "series": series[-30:]}


@mcp.tool()
async def news_search(query: str, timespan: str = "1w", max_records: int = 50,
                      sort: str = "datedesc") -> dict:
    """Raw GDELT article search (full query-operator support).

    Supports GDELT operators inside `query`: OR/AND, "exact phrase", domain:,
    sourcecountry:, theme:, tone</tone>/toneabs>, etc.

    Args:
        query: The GDELT query string.
        timespan: Window (default "1w").
        max_records: Max articles (default 50, up to 250).
        sort: "datedesc" (default), "dateasc", "tonedesc", "toneasc", "hybridrel".
    Returns:
        Matching articles (title, date, source, country, url).
    """
    try:
        body = await _gdelt({"query": query, "mode": "artlist",
                             "timespan": timespan, "sort": sort,
                             "maxrecords": str(max(1, min(max_records, 250)))})
    except RuntimeError as e:
        return {"query": query, "found": False, "note": str(e)}
    arts = _articles(body)
    return {"query": query, "timespan": timespan, "found": bool(arts),
            "article_count": len(arts), "articles": arts}


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    print(f"[gdelt-disruption] build-1 | dns_rebinding_protection="
          f"{_security.enable_dns_rebinding_protection} | no_key | "
          f"transport={os.environ.get('MCP_TRANSPORT', 'stdio')}",
          file=sys.stderr, flush=True)
    transport = os.environ.get("MCP_TRANSPORT", "stdio").lower()
    if transport in ("http", "streamable-http", "streamable_http"):
        mcp.settings.host = os.environ.get("HOST", "0.0.0.0")
        mcp.settings.port = int(os.environ.get("PORT", "8000"))
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
