"""
news.py — RSS (Google News) + GDELT fallback.
All blocking I/O is wrapped in asyncio.to_thread() so the Telegram
event loop is never blocked.
"""

import asyncio
import hashlib
import logging
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import feedparser
import httpx

log = logging.getLogger(__name__)

TIMEOUT = 15  # seconds per request

# Company feeds: how old an article may be and still count as "new".
# Google News RSS ranks by relevance, not recency, and re-surfaces old coverage
# whenever a company is in the news — so without a tight window, 2025 articles
# reappear as fresh. 7 days is generous for company news, which is infrequent.
PARATAXIS_MAX_AGE_DAYS = 7

# Blocked sources — SEO/content-farm sites that publish keyword-stuffed junk
# (often redirecting to gambling/adult pages). Matched against the publisher
# name Google News appends to titles ("... - Gwara Media") and the URL.
# Applies to ALL feeds, not just market_news. Add new offenders here.
BLOCKED_SOURCES = [
    "gwara media",
    "gwaramedia",
    "gwara-media",
    # 이투데이 — extremely ad-heavy / poorly optimised; reliably freezes browsers.
    "이투데이",
    "etoday",
    "tradingview",
]


def _is_blocked_source(title: str, url: str = "") -> bool:
    """True if the article comes from a blacklisted source."""
    hay = f"{title} {url}".lower()
    return any(s in hay for s in BLOCKED_SOURCES)


COMPANY_QUERIES: dict[str, list[str]] = {
    "parataxis": [
        "파라택시스코리아",
        "파라택시스 코리아",
        "288330",
        "KOSDAQ 288330",
        "PARATAXIS KOREA",
    ],
    "bitmax":        ["비트맥스", "Bitmax Korea"],
    "bitplanet":     ["비트플래닛", "비트플래닛 코스닥", "Bitplanet 049470"],
    "parataxiseth":  ["파라택시스이더리움", "파라택시스 이더리움", "Parataxis Ethereum", "신시웨이", "Sinsiway", "290560 KOSDAQ"],
    "microstrategy": ["스트래티지 비트코인", "마이크로스트래티지", "세일러 비트코인",
                      "MicroStrategy", "MSTR bitcoin", "Strategy MicroStrategy"],
    "bitmine":       ["Bitmine Immersion", "BMNR", "Bitmine Ethereum", "비트마인"],
    "market_news":   [
        # Korean — regulation / policy / legislation
        "가상자산 규제", "디지털자산법", "디지털자산기본법",
        "가상자산 이용자보호법", "스테이블코인 규제", "가상자산 과세",
        "코인 입법", "가상자산 입법", "CBDC", "클래리티법",
        "FIU 가상자산", "가상자산사업자",
        # Korean — institutional / treasury / macro
        "비트코인 기관투자", "비트코인 보유 기업", "가상자산 보유 기업",
        "비트코인 재무", "한국은행 가상자산",
        "비트코인 보안", "양자컴 비트코인",
        # Korean — ecosystem (NOTE: terms for companies with their own tabs
        # — 스트래티지/마이크로스트래티지, 비트마인, 메타플래닛 — are deliberately
        # excluded here so those stories land in their own tabs, not Market News.)
        "이더리움 재단", "이더리움 생태계",
        "솔라나", "리플 XRP", "XRP 규제",
        # Korean — ETF / products
        "비트코인 ETF", "이더리움 ETF", "가상자산 ETF",
        # English — institutional / regulatory
        "Bitcoin treasury company", "Bitcoin ETF institutional",
        "crypto regulation", "stablecoin bill", "digital asset law",
        "Ethereum ETF", "Ethereum Foundation", "SEC crypto",
        "corporate Bitcoin holdings", "XRP ETF", "Solana institutional",
    ],
}


# ── URL normalisation ──────────────────────────────────────────────────────────

def _normalise_url(url: str) -> str:
    """Strip tracking params and lowercase scheme+host for stable de-dup keys."""
    url = url.strip()
    try:
        p    = urllib.parse.urlparse(url)
        kept = [
            (k, v) for k, v in urllib.parse.parse_qsl(p.query)
            if not k.lower().startswith(("utm_", "ref", "source", "sid", "sref"))
        ]
        return urllib.parse.urlunparse(p._replace(
            scheme=p.scheme.lower(),
            netloc=p.netloc.lower(),
            query=urllib.parse.urlencode(kept),
        ))
    except Exception:
        return url


def _url_key(url: str) -> str:
    return hashlib.md5(_normalise_url(url).encode()).hexdigest()


# ── Time parsing ──────────────────────────────────────────────────────────────

def _parse_entry_dt(entry) -> datetime | None:
    """
    Return a timezone-aware datetime from a feedparser entry, or None.

    Tries the raw RFC-2822 string first (better tz fidelity), then falls back
    to feedparser's pre-parsed struct_time.

    Defensively normalises any naive datetime to UTC so comparisons with
    timezone-aware cutoff values never raise TypeError.
    """
    # Raw string path — preserves explicit timezone offset
    for field in ("published", "updated"):
        raw = entry.get(field, "")
        if raw:
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except Exception:
                pass

    # Struct-time fallback — treat as UTC
    for field in ("published_parsed", "updated_parsed"):
        t = entry.get(field)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except Exception:
                pass

    return None


def _dt_to_display(dt: datetime | None) -> str:
    if dt is None:
        return ""
    try:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _dt_to_kst_display(dt: datetime | None) -> str:
    """
    The article's own publication date, in KST, for the watchlist sheet.

    Returns "" when the feed gave no parseable date — which is itself the
    signal that the age filter could not verify the article, so a blank here
    should never appear alongside a logged row.
    """
    if dt is None:
        return ""
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M KST")
    except Exception:
        return ""


# ── RSS fetch ──────────────────────────────────────────────────────────────────

def _rss_url(query: str) -> str:
    return (
        f"https://news.google.com/rss/search"
        f"?q={urllib.parse.quote(query)}&hl=ko&gl=KR&ceid=KR:ko"
    )


def _fetch_rss_sync(query: str, limit: int) -> list[dict]:
    """
    Fetch one RSS query. Items carry an internal '_dt' key (datetime | None)
    for sorting; strip it before returning results to consumers.
    """
    try:
        feed = feedparser.parse(
            _rss_url(query),
            agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        items = []
        blocked = 0
        for e in feed.entries[:limit]:
            dt = _parse_entry_dt(e)
            title     = e.get("title", "")
            publisher = e.get("source", {}).get("title", "")
            link      = e.get("link", "")
            # Source blacklist — drop SEO/content-farm junk before it enters
            # the pipeline at all (applies to every feed).
            if _is_blocked_source(f"{title} {publisher}", link):
                blocked += 1
                continue
            items.append({
                "title":     title,
                "publisher": publisher,
                "time":      _dt_to_display(dt),
                "published": _dt_to_kst_display(dt),   # article's own date, KST
                "url":       link,
                "_dt":       dt,
            })
        if blocked:
            log.info("[rss] blocked %d item(s) from blacklisted sources for '%s'", blocked, query)
        return items
    except Exception as exc:
        log.warning("RSS fetch failed for '%s': %s", query, exc)
        return []


def _strip_dt(item: dict) -> dict:
    return {k: v for k, v in item.items() if k != "_dt"}


# ── Google News URL resolution ────────────────────────────────────────────────
# Google News RSS gives redirect links (news.google.com/rss/articles/CBMi...)
# rather than the publisher's real URL. Those resolve differently depending on
# the viewer's Google session / region / consent state, so recipients without a
# matching session hit a Google consent or error page instead of the article.
# Resolving to the publisher URL before we store/send fixes this for everyone.

_RESOLVE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}

# Without a consent cookie, Google redirects server-side clients to
# consent.google.com instead of serving the article, which breaks resolution.
# These are the standard "consent already given" cookies.
_RESOLVE_COOKIES = {
    "CONSENT": "YES+cb.20220301-11-p0.en+FX+678",
    "SOCS": "CAESHAgBEhIaAB",
}

# Google-owned hosts that are never a valid final destination
_GOOGLE_HOSTS = ("news.google.com", "accounts.google.com", "policies.google.com",
                 "support.google.com", "consent.google.com")


def _is_google_url(u: str) -> bool:
    return any(h in u for h in _GOOGLE_HOSTS)


def _decode_via_batchexecute(client, url: str, body: str) -> str | None:
    """
    Resolve the NEW Google News link format (tokens starting AU_yqL...), where
    the publisher URL is NOT embedded in the base64 and the article page is a JS
    shell. Google's own front-end fetches the destination from a batchexecute
    endpoint using a signature + timestamp embedded in the page; we do the same.

    Returns the publisher URL, or None if anything doesn't line up.
    NOTE: this depends on Google's internal endpoint and can break without notice.
    It is wrapped by the caller so failure just falls back to the original link.
    """
    import re as _re
    import json as _json
    import urllib.parse as _up

    sg = _re.search(r'data-n-a-sg="([^"]+)"', body)
    ts = _re.search(r'data-n-a-ts="([^"]+)"', body)
    if not (sg and ts):
        return None

    # Article token sits between /articles/ and the query string.
    m = _re.search(r"/articles/([^?/]+)", url)
    if not m:
        return None
    art_id = m.group(1)

    inner = _json.dumps([
        "garturlreq",
        [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1,
          None, None, None, None, None, 0, 1],
         "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
        art_id, int(ts.group(1)), sg.group(1),
    ])
    payload = _json.dumps([[["Fbv4je", inner, None, "generic"]]])

    r = client.post(
        "https://news.google.com/_/DotsSplashUi/data/batchexecute",
        content="f.req=" + _up.quote(payload),
        headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
    )
    # Response is Google's ")]}'"-prefixed chunked format and the destination
    # sits inside ESCAPED json (\"https://...\"), so allow backslash-quotes.
    m = _re.search(r'\\?"(https?://(?!news\.google\.com)[^"\\]+)\\?"', r.text)
    return m.group(1) if m else None


def resolve_google_news_url_sync(url: str, timeout: float = 10.0) -> str:
    """
    Resolve a Google News redirect URL to the publisher's direct article URL.
    Returns the ORIGINAL url unchanged if resolution fails, so this can never
    make things worse than not resolving at all.
    """
    import re as _re
    import html as _html

    if not url or "news.google.com" not in url:
        return url  # already a direct publisher link

    try:
        with httpx.Client(follow_redirects=True, timeout=timeout,
                          headers=_RESOLVE_HEADERS,
                          cookies=_RESOLVE_COOKIES) as client:
            r = client.get(url)

            # 1) Redirects landed us on the publisher already — best case.
            final = str(r.url)
            if final.startswith("http") and not _is_google_url(final):
                return final

            # Still stuck behind Google's consent wall — the cookies above
            # didn't take. Flag it loudly; nothing below can succeed.
            if "consent.google.com" in final:
                log.warning("[resolve] BLOCKED by consent wall (cookies rejected): %s",
                            url[:70])
                return url

            body = r.text

            # 2) New opaque format (AU_yqL...): ask Google's own endpoint.
            try:
                got = _decode_via_batchexecute(client, url, body)
                if got:
                    return got
            except Exception as exc:
                log.warning("[resolve] batchexecute failed: %s: %s",
                            type(exc).__name__, exc)

        # 3) Older interstitials carry the destination in data-n-au.
        m = _re.search(r'data-n-au="(https?://[^"]+)"', body)
        if m:
            return _html.unescape(m.group(1))

        # 4) <meta http-equiv="refresh" content="0; url=...">
        m = _re.search(
            r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]*content=["\'][^;]*;\s*url=(https?://[^"\'>\s]+)',
            body, _re.I)
        if m:
            return _html.unescape(m.group(1))

        # 5) JS redirect (location.replace / location.href)
        m = _re.search(
            r'location\.(?:replace\(|href\s*=\s*)["\'](https?://[^"\']+)["\']', body)
        if m and not _is_google_url(m.group(1)):
            return _html.unescape(m.group(1))

        # 6) First non-Google anchor on the page.
        for m in _re.finditer(r'<a[^>]+href="(https?://[^"]+)"', body):
            candidate = _html.unescape(m.group(1))
            if not _is_google_url(candidate):
                return candidate

        # Nothing worked — log enough detail to diagnose (visible at INFO level).
        log.warning(
            "[resolve] no publisher URL found. final=%s status=%s len=%d snippet=%r",
            final[:120], r.status_code, len(body), body[:200].replace("\n", " ")
        )

    except Exception as exc:
        log.warning("[resolve] EXCEPTION for %s -> %s: %s",
                    url[:60], type(exc).__name__, exc)

    return url  # fall back to the original Google link


async def resolve_news_urls(urls: list[str], concurrency: int = 5) -> list[str]:
    """
    Resolve many Google News URLs in parallel (bounded concurrency).
    Order is preserved. Failures fall back to the original URL.
    """
    sem = asyncio.Semaphore(concurrency)

    async def _one(u: str) -> str:
        async with sem:
            return await asyncio.to_thread(resolve_google_news_url_sync, u)

    return await asyncio.gather(*[_one(u) for u in urls])


# ── Parataxis Korea pipeline ───────────────────────────────────────────────────

def _get_parataxis_news_sync(limit: int, no_age_limit: bool = False) -> list[dict]:
    """
    Run all Parataxis query variants, merge results, de-dup by normalised URL,
    discard items older than PARATAXIS_MAX_AGE_DAYS (unless no_age_limit=True), sort newest-first.
    """
    cutoff     = None if no_age_limit else datetime.now(timezone.utc) - timedelta(days=PARATAXIS_MAX_AGE_DAYS)
    seen_keys: set[str] = set()
    merged:    list[dict] = []

    for query in COMPANY_QUERIES["parataxis"]:
        for item in _fetch_rss_sync(query, limit):
            url = item.get("url", "")
            if not url:
                continue
            key = _url_key(url)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            dt: datetime | None = item["_dt"]
            # Age filter. An item with an UNPARSEABLE date is dropped too:
            # we cannot verify it is recent, and Google News re-surfaces old
            # coverage constantly. Keeping undated items was how June 2025
            # articles reached the watchlist in December 2026.
            if cutoff is not None and (dt is None or dt < cutoff):
                log.info("Parataxis: dropping item (date=%s) %s",
                         item.get("published") or "unparseable", item["title"][:60])
                continue

            merged.append(item)

    merged.sort(
        key=lambda it: it["_dt"] if it["_dt"] is not None else datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    result = [_strip_dt(it) for it in merged[:limit]]
    log.info("Parataxis news: %d items after merge/filter/sort (limit=%d)", len(result), limit)
    return result


# ── GDELT fallback ─────────────────────────────────────────────────────────────

def _fetch_gdelt_sync(company_key: str, limit: int) -> list[dict]:
    queries = COMPANY_QUERIES.get(company_key, [company_key])
    query   = urllib.parse.quote(queries[0])
    url     = (
        "https://api.gdeltproject.org/api/v2/doc/doc"
        f"?query={query}&mode=artlist&maxrecords={limit}&format=json"
    )
    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            r = client.get(url)
        r.raise_for_status()
        return [
            {
                "title":     a.get("title", ""),
                "publisher": a.get("domain", ""),
                "time":      a.get("seendate", "")[:16].replace("T", " ") if a.get("seendate") else "",
                "url":       a.get("url", ""),
            }
            for a in r.json().get("articles", [])[:limit]
        ]
    except Exception as exc:
        log.warning("GDELT fetch failed for %s: %s", company_key, exc)
        return []


# Per-company exclusion terms — drop articles whose title contains these,
# to filter out keyword collisions (e.g. "bitplanet" fuzzy-matching "metaplanet",
# the Japanese Bitcoin treasury company, which is unrelated to KOSDAQ Bitplanet).
COMPANY_EXCLUSIONS = {
    "bitplanet": ["metaplanet", "메타플래닛"],
    # Companies with their own watchlist tab shouldn't be duplicated into
    # Market News — those stories belong in Strategy / Bitmine / etc.
    "market_news": [
        "스트래티지", "마이크로스트래티지", "microstrategy", "mstr", "세일러", "saylor",
        # English "Strategy" (the company) — matched with a following word so we
        # don't block legitimate uses like "treasury strategy" / "regulatory strategy".
        "strategy sell", "strategy buy", "strategy bitcoin", "strategy shares",
        "strategy stock", "strategy's bitcoin", "strategy announces",
        "비트마인", "bitmine", "bmnr",
        "비트맥스", "bitmax",
        "비트플래닛", "bitplanet",
        "파라택시스", "parataxis",
    ],
}


# ── Generic pipeline (bitmax / bitplanet / microstrategy / market_news) ────────

def _get_news_sync(company_key: str, limit: int = 5, max_age_days: int | None = None) -> list[dict]:
    key       = company_key.lower()
    queries   = COMPANY_QUERIES.get(key, [company_key])
    exclusions = [e.lower() for e in COMPANY_EXCLUSIONS.get(key, [])]
    results   = []
    seen_urls: set[str] = set()

    cutoff = None
    if max_age_days is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    # For market_news we want VOLUME: query every keyword and don't stop early.
    # But we throttle requests to avoid Google News rate-limiting (serving empty
    # feeds), which happens when we hammer it too fast. 12 per query is plenty.
    is_market = (key == "market_news")
    per_query_fetch = 20 if is_market else limit

    import time as _time
    for i, q in enumerate(queries):
        for item in _fetch_rss_sync(q, per_query_fetch):
            url = item.get("url", "")
            if not url or url in seen_urls:
                continue
            # Source blacklist: drop SEO/content-farm junk outright.
            if _is_blocked_source(item.get("title", ""), url):
                continue
            # Exclusion filter: drop articles whose title contains an excluded
            # term (keyword-collision guard, e.g. metaplanet vs bitplanet).
            if exclusions:
                title_lower = item.get("title", "").lower()
                if any(ex in title_lower for ex in exclusions):
                    continue
            # Age filter: drop items older than cutoff.
            # Items with an unparseable date (_dt is None) are dropped when a
            # cutoff is set, since we can't verify they're recent.
            if cutoff is not None:
                dt = item.get("_dt")
                if dt is None or dt < cutoff:
                    continue
            seen_urls.add(url)
            results.append(item)  # keep _dt for now; we sort then strip below
        if not is_market and len(results) >= limit:
            break
        # Throttle: small pause between queries so we don't trip Google News
        # rate-limiting. Only needed for market_news (many keywords per cycle).
        if is_market and i < len(queries) - 1:
            _time.sleep(0.4)

    # GDELT fallback only when we still need more AND no strict age filter
    if len(results) < limit and cutoff is None and not is_market:
        for item in _fetch_gdelt_sync(company_key, limit):
            url = item.get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                results.append(item)

    # Sort newest-first so the freshest articles are kept, then strip _dt
    def _key(it):
        dt = it.get("_dt")
        return dt if dt is not None else datetime.min.replace(tzinfo=timezone.utc)
    results.sort(key=_key, reverse=True)
    results = [_strip_dt(it) if "_dt" in it else it for it in results]

    # market_news: return the whole fresh set (capped generously) so the
    # scheduler can log them all. Other feeds: keep the tight limit.
    if is_market:
        return results[:50]
    return results[:limit]



def _get_parataxiseth_news_sync(limit: int, no_age_limit: bool = False) -> list[dict]:
    """
    Run all Parataxis Ethereum / Sinsiway query variants, merge, de-dup, sort newest-first.
    Searches both new branding (Parataxis Ethereum) and old (Sinsiway/신시웨이).
    """
    cutoff     = None if no_age_limit else datetime.now(timezone.utc) - timedelta(days=PARATAXIS_MAX_AGE_DAYS)
    seen_keys: set[str] = set()
    merged:    list[dict] = []

    for query in COMPANY_QUERIES["parataxiseth"]:
        for item in _fetch_rss_sync(query, limit):
            url = item.get("url", "")
            if not url:
                continue
            key = _url_key(url)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            dt: datetime | None = item["_dt"]
            # Same fix as the Parataxis pipeline: undated items are dropped
            # when a cutoff is set, not kept.
            if cutoff is not None and (dt is None or dt < cutoff):
                log.info("Parataxis ETH: dropping item (date=%s) %s",
                         item.get("published") or "unparseable", item["title"][:60])
                continue
            merged.append(item)

    merged.sort(
        key=lambda it: it["_dt"] if it["_dt"] is not None else datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    result = [_strip_dt(it) for it in merged[:limit]]
    log.info("Parataxis ETH news: %d items after merge/filter/sort (limit=%d)", len(result), limit)
    return result


# ── Public async entry point ──────────────────────────────────────────────────

async def get_news(company_key: str, limit: int = 5, no_age_limit: bool = False) -> list[dict]:
    """Async entry point — runs blocking fetch in a thread pool.
    Pass no_age_limit=True for on-demand fetches to bypass the age cutoff.
    """
    key = company_key.lower()
    if key == "parataxis":
        return await asyncio.to_thread(_get_parataxis_news_sync, limit, no_age_limit)
    if key == "parataxiseth":
        return await asyncio.to_thread(_get_parataxiseth_news_sync, limit, no_age_limit)
    # market_news gets a strict 3-day age filter so only genuinely recent
    # articles surface (Google News RSS ranks by relevance, not date, so
    # without this it serves stale-but-relevant articles).
    max_age = None if no_age_limit else (3 if key == "market_news" else None)
    return await asyncio.to_thread(_get_news_sync, key, limit, max_age)
