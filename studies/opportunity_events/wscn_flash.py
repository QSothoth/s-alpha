"""On-demand multi-source official/macro flash fetcher for ``opportunity-research``.

Aggregates 8 free, no-auth, read-only public sources (fetched concurrently,
each response capped at 2 MiB) and applies a unified ``score`` (1-3+)
importance filter so only ``score >= 3`` high-signal items pass by default.
Sources 1-5 below plus Polymarket (odds moves, diffed against the last
snapshot), public Telegram breaking channels and Hacker News high-point
stories:

1. WallstreetCN (华尔街见闻) ``global-channel`` JSON: native ``score >= 3``,
   excluding routine daily digest templates.
2. CSRC (中国证监会) ``searchList`` JSON: scored 1-3; keeps market-wide policy
   releases (``score=3``) and filters out routine futures registration / minor
   enforcement notices (``score=1``).
3. Federal Reserve (美联储) official press RSS: scored 1-3; keeps monetary
   policy / FOMC / liquidity / financial stability releases (``score=3``) and
   filters out routine bank enforcement / threshold notices.
4. Bloomberg official Markets & Politics RSS: scored 1-3; drops podcasts,
   opinion, lifestyle/sports fluff, and keeps only top macro/geopolitical/
   systemic-tech headlines (``score=3``).
5. Reuters via Google News 24h RSS (prominence-ranked): scored 1-3; considers
   only top-ranked items (rank <= 15), drops podcasts/briefings, and keeps only
   high-impact macro/China/policy catalysts (``score=3``).

Format junk is always dropped (score=1): WallstreetCN digest templates,
Bloomberg/Reuters ``/videos/ /newsletters/ /podcasts/ /opinion/`` URLs, CSRC
ceremonial items (会见/出访/致辞/出席/调研) and lagging Fed discount-rate minutes.

``--for-agent`` emits the remaining raw material as JSON so an Agent can do its
own 1-5 scoring, cross-source semantic dedupe and opportunity cards (see
``brief_card.py`` for rendering). This module only does a mechanical dedupe
(same normalised URL or identical normalised title).

Time window is half-open ``[since, until)``; every filter applies the window
and the ``seen`` set *before* sorting and truncating. ``--state-file`` keeps a
per-source cursor (advanced only for sources fetched without any error),
``seen`` keys with their last-seen time (newest 2000 kept) and Polymarket
probability snapshots. An explicit ``--until-bjt`` is a replay and leaves the
state file untouched unless ``--commit-state`` is given.

Read-only on-demand CLI; does not run as a daemon or place orders.
"""

from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import asdict, dataclass, field
import html as _html
import math
import os
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import re
import socket
import ssl
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BJT = timezone(timedelta(hours=8))
DEFAULT_WSCN_URL = "https://api-one-wscn.awtmt.com/apiv1/content/lives"
DEFAULT_WSCN_CHANNEL = "global-channel"
DEFAULT_CSRC_URL = (
    "https://www.csrc.gov.cn/searchList/a1a078ee0bc54721ab6b148884c784a8"
)
DEFAULT_FED_RSS_URL = "https://www.federalreserve.gov/feeds/press_all.xml"
DEFAULT_BLOOMBERG_RSS_URLS: tuple[str, ...] = (
    "https://feeds.bloomberg.com/markets/news.rss",
    "https://feeds.bloomberg.com/politics/news.rss",
    "https://feeds.bloomberg.com/technology/news.rss",
    "https://feeds.bloomberg.com/economics/news.rss",
    "https://feeds.bloomberg.com/industries/news.rss",
    "https://feeds.bloomberg.com/business/news.rss",
)
DEFAULT_REUTERS_GNEWS_URL = (
    "https://news.google.com/rss/search?"
    "q=(site:reuters.com/business+OR+site:reuters.com/world/china+"
    "OR+site:reuters.com/markets/us+OR+site:reuters.com/markets/asia+"
    "OR+site:reuters.com/markets/europe+OR+site:reuters.com/markets/commodities)"
    "+-%22Stock+Price%22+when:1d"
    "&hl=en-US&gl=US&ceid=US:en"
)
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ROUTINE_DIGEST_MARKERS: tuple[str, ...] = (
    "要闻汇总",
    "你需要了解的",
    "隔夜要闻",
    "早间要闻",
    "晚间要闻",
    "午间要闻",
    "盘前要闻",
    "周末要闻",
    "华尔街见闻早餐",
)

# Bloomberg / Reuters URL path segments that are never market-moving catalysts.
OVERSEAS_NOISE_URL_PATHS: tuple[str, ...] = (
    "/videos/",
    "/audio/",
    "/newsletters/",
    "/podcasts/",
    "/opinion/",
)

# CSRC diplomatic / ceremonial items (meetings, visits, speeches, inspections).
CSRC_CEREMONY_TITLE_MARKERS: tuple[str, ...] = (
    "会见",
    "出访",
    "致辞",
    "出席",
    "调研",
)

POLICY_ANOMALY_KEYWORDS: tuple[str, ...] = (
    "国务院常务会议",
    "国常会",
    "政治局会议",
    "中央政治局",
    "全会公报",
)

CSRC_NOISE_PATTERNS: tuple[str, ...] = (
    "期货和期权注册",
    "期货注册",
    "期权注册",
    "编造传播证券市场误导性信息",
    "行政处罚决定书",
    "市场禁入决定书",
)

CSRC_HIGH_IMPACT_KEYWORDS: tuple[str, ...] = (
    "国务院常务会议",
    "国常会",
    "政治局",
    "吴清",
    "增量政策",
    "平准基金",
    "国家队",
    "中长期资金",
    "资本市场",
    "稳市",
    "并购重组",
    "市值管理",
    "分红",
    "回购",
    "融券",
    "量化",
    "印花税",
    "答记者问",
    "新闻发布会",
    "重大改革",
)

FED_NOISE_PATTERNS: tuple[str, ...] = (
    "enforcement action",
    "cease and desist",
    "prohibition",
    "dollar thresholds",
    "applicability of",
    "approval of application",
    "community reinvestment",
    "announces approval",
    "appoints",
    "names new",
)

FED_HIGH_IMPACT_KEYWORDS: tuple[str, ...] = (
    "fomc",
    "federal open market committee",
    "monetary policy",
    "interest rate",
    "federal funds",
    "powell",
    "balance sheet",
    "liquidity",
    "emergency",
    "discount rate",
    "stress test",
    "financial stability",
    "beige book",
    "minutes",
    "statement",
)

OVERSEAS_NOISE_RE = re.compile(
    r"\b(podcast|video|opinion|quiz|live\s+updates|morning\s+briefing|"
    r"evening\s+briefing|daybreak|what\s+to\s+watch|5\s+things|"
    r"soccer|football|nba|nfl|nhl|mlb|ncaa|ufc|playoff|shootout|rugby|"
    r"tennis|golf|cricket|baseball|hockey|lakers|doncic|movie|box\s+office|"
    r"hotel|restaurant|travel|jailed|murder|wedding|celebrity|undo\s+refresh)\b",
    re.IGNORECASE,
)

OVERSEAS_HIGH_IMPACT_RE = re.compile(
    r"\b(fed|fomc|powell|pboc|csrc|china|beijing|xi\s+jinping|tariff|tariffs|"
    r"sanction|sanctions|export\s+control|semiconductor|nvidia|blackwell|"
    r"treasury|yields?|inflation|cpi|pce|payrolls?|recession|rate\s+cut|"
    r"rate\s+hike|stimulus|central\s+bank|ecb|boj|opec|crude\s+oil|"
    r"ceasefire|taiwan|antitrust|bailout|bankruptcy|crisis|downgrade)\b",
    re.IGNORECASE,
)

ALL_SOURCES: tuple[str, ...] = (
    "wscn",
    "csrc",
    "fed",
    "bloomberg",
    "reuters",
    "polymarket",
    "kalshi",
    "telegram",
    "semianalysis",
    "huggingface",
    "finmind",
)
OVERSEAS_SOURCES: frozenset[str] = frozenset({"bloomberg", "reuters"})

DEFAULT_POLYMARKET_URL = (
    "https://gamma-api.polymarket.com/markets"
    "?active=true&closed=false&limit=60&order=volume24hr&ascending=false"
)
DEFAULT_KALSHI_URL = (
    "https://api.elections.kalshi.com/trade-api/v2/markets"
    "?status=open&mve_filter=exclude&limit=60"
)
DEFAULT_SEMIANALYSIS_RSS_URL = "https://newsletter.semianalysis.com/feed"
DEFAULT_HUGGINGFACE_URL = (
    "https://huggingface.co/api/models?sort=likes7d&direction=-1&limit=15"
)
DEFAULT_FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
DEFAULT_FINMIND_WATCHLIST: tuple[tuple[str, str], ...] = (
    ("2330", "台积电"),
    ("6669", "纬颖"),
    ("2382", "广达"),
    ("2317", "鸿海"),
)
DEFAULT_TELEGRAM_CHANNELS: tuple[str, ...] = (
    "FinancialJuice",
    "WatcherGuru",
    "zaihuapd",
    "Middle_East_Spectator",
)
DEFAULT_HN_URL = (
    "https://hn.algolia.com/api/v1/search_by_date"
    "?tags=story&numericFilters=points>150&hitsPerPage=30"
)

POLYMARKET_SPORTS_RE = re.compile(
    r"(\bvs\.?\b|\bnba\b|\bnfl\b|\bnhl\b|\bufc\b|\bmlb\b|\bncaa\b|"
    r"\bpremier\s+league\b|\bchampions\s+league\b|\bla\s+liga\b|\bserie\s+a\b|"
    r"\bsuper\s+bowl\b|\bworld\s+cup\b|\bspread:\b|\bo/u\b|\bmoneyline\b|"
    r"\blakers\b|\bspurs\b|\bpelicans\b|\bclippers\b|\bceltics\b|\bwarriors\b|"
    r"\bknicks\b|\byankees\b|\bdodgers\b|\bchiefs\b|\beagles\b|\bstanley\s+cup\b)",
    re.IGNORECASE,
)

TELEGRAM_HIGH_IMPACT_RE = re.compile(
    r"(just\s+in|breaking|urgent|fed|fomc|powell|china|beijing|tariff|sanction|"
    r"nvidia|apple|openai|anthropic|samsung|tsmc|asml|oil|opec|missile|strike|"
    r"ceasefire|rate\s+cut|rate\s+hike|inflation|cpi|gdp|"
    r"禁令|制裁|裁定|央行|降息|加息|国常会|证监会|关税|芯片|英伟达|苹果|三星|华为|平准基金)",
    re.IGNORECASE,
)

HN_HIGH_IMPACT_RE = re.compile(
    r"\b(ai|llm|openai|anthropic|claude|deepseek|nvidia|gpu|chip|semiconductor|"
    r"apple|google|meta|microsoft|amazon|tesla|spacex|asml|tsmc|outage|"
    r"vulnerability|breach|antitrust|china|tariff|cloud|cuda|blackwell)\b",
    re.IGNORECASE,
)

# Per-connection IPv4 connect timeout cap (seconds) so multi-IP hosts fail fast.
IPV4_CONNECT_TIMEOUT_CAP = 3.0

# ``--for-agent`` thresholds: drop only pure format junk (score=1 from our
# heuristic prefilters). WallstreetCN's native score is the site's own rating
# where 1 means ordinary news, so keep its native >= 2 items for the Agent.
FOR_AGENT_MIN_SCORE: dict[str, int] = {
    "wscn": 2,
    "csrc": 2,
    "fed": 2,
    "bloomberg": 2,
    "reuters": 2,
    "polymarket": 2,
    "kalshi": 2,
    "telegram": 2,
    "hn": 2,
    "semianalysis": 2,
    "huggingface": 2,
    "finmind": 2,
}
FOR_AGENT_MAX_OVERSEAS_ITEMS = 20

# Hard cap on one HTTP response body (guards against unbounded ``read()``).
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
FETCH_WORKERS = 4
# Polymarket re-trigger threshold: |Yes prob - last snapshot| (or |1d change| first time).
POLYMARKET_TRIGGER_DELTA = 0.08
MAX_SEEN_KEYS = 2000
MAX_POLYMARKET_SNAPSHOTS = 500
DAY_SECONDS = 86400

# Exceptions that mean "this source/channel failed" (network, parse, bad data).
SOURCE_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    urllib.error.URLError,
    ET.ParseError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


@dataclass(frozen=True)
class FlashItem:
    source: str
    item_id: str
    display_time: int
    published_bjt: str
    score: int
    title: str
    content: str
    uri: str
    intraday_policy_anomaly: bool
    # True when the source only gives a date (CSRC ``YYYY-MM-DD``): the item
    # covers that whole BJT day and ``display_time`` is the day start.
    date_only: bool = False


def in_window(item: FlashItem, since_ts: int | None, until_ts: int | None) -> bool:
    """Half-open ``[since_ts, until_ts)``; a date-only item matches by day overlap."""
    start = item.display_time
    end = start + DAY_SECONDS if item.date_only else start + 1
    if since_ts is not None and end <= since_ts:
        return False
    if until_ts is not None and start >= until_ts:
        return False
    return True


def item_key(item: FlashItem) -> str:
    return f"{item.source}:{item.item_id}"


def _is_seen(item: FlashItem, seen_keys: set[str] | dict[str, int] | None) -> bool:
    # Polymarket is deduped by probability snapshots, never by a permanent key.
    return bool(seen_keys) and item.source != "polymarket" and item_key(item) in seen_keys


def is_routine_digest(title: str, content: str) -> bool:
    """Return True when an item is a scheduled daily news roundup template."""
    head = f"{title} {content[:80]}"
    return any(marker in head for marker in ROUTINE_DIGEST_MARKERS)


def is_intraday_policy_anomaly(title: str, content: str, dt_bjt: datetime) -> bool:
    """Flag top-level policy communiques released during A-share trading/lunch hours."""
    if dt_bjt.weekday() >= 5:
        return False
    minute_of_day = dt_bjt.hour * 60 + dt_bjt.minute
    if not (9 * 60 <= minute_of_day <= 15 * 60):
        return False
    text = f"{title} {content}"
    return any(kw in text for kw in POLICY_ANOMALY_KEYWORDS)


def score_csrc_item(title: str, content: str) -> int:
    """Assign 1-3 importance score to a CSRC announcement."""
    if any(p in title for p in CSRC_NOISE_PATTERNS):
        return 1
    if any(m in title for m in CSRC_CEREMONY_TITLE_MARKERS):
        return 1
    text = f"{title} {content[:200]}"
    if any(kw in text for kw in CSRC_HIGH_IMPACT_KEYWORDS):
        return 3
    return 2


def is_fed_discount_rate_minutes(title: str, content: str) -> bool:
    """Discount-rate meeting minutes are published weeks after the decision."""
    low = f"{title} {content[:240]}".lower()
    return "minutes" in low and "discount rate" in low


def is_overseas_noise_url(uri: str) -> bool:
    """Return True for Bloomberg/Reuters video, newsletter, podcast or opinion URLs."""
    path = urllib.parse.urlsplit(uri).path.lower()
    if not path.endswith("/"):
        path = f"{path}/"
    return any(seg in path for seg in OVERSEAS_NOISE_URL_PATHS)


def score_fed_item(title: str, content: str) -> int:
    """Assign 1-3 importance score to a Federal Reserve press release."""
    low = f"{title} {content[:240]}".lower()
    if any(p in low for p in FED_NOISE_PATTERNS):
        return 1
    if is_fed_discount_rate_minutes(title, content):
        return 1
    if any(kw in low for kw in FED_HIGH_IMPACT_KEYWORDS):
        return 3
    return 2


def score_overseas_item(title: str, content: str, *, rank: int = 1, max_rank: int = 20) -> int:
    """Assign 1-3 importance score to Bloomberg / Reuters headlines."""
    text = f"{title} {content[:200]}"
    if OVERSEAS_NOISE_RE.search(title):
        return 1
    if rank > max_rank:
        return 1
    if OVERSEAS_HIGH_IMPACT_RE.search(text):
        return 3
    return 2


def normalize_item(raw: dict[str, Any]) -> FlashItem | None:
    """Parse one raw WallstreetCN live item; return None if malformed."""
    if not isinstance(raw, dict):
        return None
    try:
        score = int(raw["score"])
        display_time = int(raw["display_time"])
    except (KeyError, TypeError, ValueError):
        return None
    item_id = str(raw.get("id", "")).strip()
    if not item_id:
        return None
    title = str(raw.get("title") or "").strip()
    content = str(raw.get("content_text") or "").strip()
    uri = str(raw.get("uri") or "").strip()
    dt_bjt = datetime.fromtimestamp(display_time, tz=BJT)
    return FlashItem(
        source="wscn",
        item_id=item_id,
        display_time=display_time,
        published_bjt=dt_bjt.strftime("%Y-%m-%d %H:%M:%S"),
        score=score,
        title=title,
        content=content,
        uri=uri,
        intraday_policy_anomaly=is_intraday_policy_anomaly(title, content, dt_bjt),
    )


def normalize_csrc_item(raw: dict[str, Any]) -> FlashItem | None:
    """Parse one raw CSRC searchList JSON item; return None if malformed.

    Date-only ``YYYY-MM-DD`` records keep ``date_only=True`` and a date-only
    ``published_bjt`` so they are not mistaken for a 00:00:00 release.
    """
    if not isinstance(raw, dict):
        return None
    item_id = str(raw.get("manuscriptId") or raw.get("id") or "").strip()
    pub_str = str(raw.get("publishedTimeStr") or "").strip()
    if not item_id or not pub_str:
        return None
    dt_bjt: datetime | None = None
    date_only = False
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt_bjt = datetime.strptime(pub_str, fmt).replace(tzinfo=BJT)
            date_only = fmt == "%Y-%m-%d"
            break
        except ValueError:
            continue
    if dt_bjt is None:
        return None
    title = str(raw.get("title") or "").strip()
    content = str(raw.get("content") or "").strip()
    uri = str(raw.get("url") or "").strip()
    if uri.startswith("//"):
        uri = f"https:{uri}"
    return FlashItem(
        source="csrc",
        item_id=item_id,
        display_time=int(dt_bjt.timestamp()),
        published_bjt=dt_bjt.strftime("%Y-%m-%d" if date_only else "%Y-%m-%d %H:%M:%S"),
        score=score_csrc_item(title, content),
        title=title,
        content=content,
        uri=uri,
        intraday_policy_anomaly=False if date_only else is_intraday_policy_anomaly(title, content, dt_bjt),
        date_only=date_only,
    )


def parse_rss_xml(xml_bytes: bytes) -> list[dict[str, str]]:
    """Parse standard RSS 2.0 XML into raw item dicts."""
    root = ET.fromstring(xml_bytes)
    out: list[dict[str, str]] = []
    for idx, node in enumerate(root.findall(".//item"), start=1):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        guid = (node.findtext("guid") or link or title).strip()
        pub_date = (node.findtext("pubDate") or "").strip()
        desc = re.sub(r"<[^>]+>", " ", node.findtext("description") or "").strip()
        desc = " ".join(desc.split())
        out.append(
            {
                "id": guid,
                "title": title,
                "content": desc,
                "uri": link,
                "pubDate": pub_date,
                "rank": str(idx),
            }
        )
    return out


def normalize_rss_item(
    raw: dict[str, Any],
    *,
    source: str,
    scorer: Callable[[str, str, int], int],
) -> FlashItem | None:
    """Normalize an RSS item with unified BJT timestamp and 1-3 score."""
    pub_str = str(raw.get("pubDate") or "").strip()
    title = str(raw.get("title") or "").strip()
    item_id = str(raw.get("id") or "").strip()
    if not pub_str or not title or not item_id:
        return None
    try:
        dt = parsedate_to_datetime(pub_str)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_bjt = dt.astimezone(BJT)
    content = str(raw.get("content") or "").strip()
    uri = str(raw.get("uri") or "").strip()
    rank = _safe_int(raw.get("rank")) or 1
    if source in OVERSEAS_SOURCES and is_overseas_noise_url(uri):
        score = 1
    else:
        score = scorer(title, content, rank)
    return FlashItem(
        source=source,
        item_id=item_id,
        display_time=int(dt_bjt.timestamp()),
        published_bjt=dt_bjt.strftime("%Y-%m-%d %H:%M:%S"),
        score=score,
        title=title,
        content=content,
        uri=uri,
        intraday_policy_anomaly=False,
    )


def filter_flash_items(
    raw_items: Iterable[dict[str, Any]],
    *,
    include_digests: bool = False,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
) -> list[FlashItem]:
    """Filter raw WallstreetCN items to deduplicated score >= min_score alerts."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    for raw in raw_items:
        item = normalize_item(raw)
        if item is None or item.score < min_score:
            continue
        if item.item_id in seen:
            continue
        if not in_window(item, since_ts, until_ts) or _is_seen(item, seen_keys):
            continue
        if not include_digests and is_routine_digest(item.title, item.content):
            continue
        seen.add(item.item_id)
        kept.append(item)
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    return kept


def filter_csrc_items(
    raw_items: Iterable[dict[str, Any]],
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
) -> list[FlashItem]:
    """Filter raw CSRC JSON items by score and time window, newest first."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    for raw in raw_items:
        item = normalize_csrc_item(raw)
        if item is None or item.score < min_score or item.item_id in seen:
            continue
        if not in_window(item, since_ts, until_ts) or _is_seen(item, seen_keys):
            continue
        seen.add(item.item_id)
        kept.append(item)
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    return kept


def filter_rss_items(
    raw_items: Iterable[dict[str, Any]],
    *,
    source: str,
    scorer: Callable[[str, str, int], int],
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
    max_items: int | None = None,
) -> list[FlashItem]:
    """Filter raw RSS items by unified score, time window, and deduplicated title.

    Window and ``seen_keys`` are applied before ``max_items`` truncation.
    """
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    kept: list[FlashItem] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item = normalize_rss_item(raw, source=source, scorer=scorer)
        if item is None or item.score < min_score:
            continue
        norm_title = re.sub(r"\s+", " ", item.title).lower()
        if item.item_id in seen_ids or norm_title in seen_titles:
            continue
        if not in_window(item, since_ts, until_ts) or _is_seen(item, seen_keys):
            continue
        seen_ids.add(item.item_id)
        seen_titles.add(norm_title)
        kept.append(item)
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    if max_items is not None:
        kept = kept[:max_items]
    return kept


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """Prefer IPv4 to avoid broken IPv6 routes on some domestic gov hosts.

    Each per-address TCP connect is capped at ``IPV4_CONNECT_TIMEOUT_CAP`` so a
    host resolving to several dead IPs cannot stall for N x full timeout; the
    caller's timeout is restored for the TLS handshake and reads.
    """

    def _connect_timeout(self) -> float:
        timeout = self.timeout
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            return IPV4_CONNECT_TIMEOUT_CAP
        return min(float(timeout), IPV4_CONNECT_TIMEOUT_CAP)

    def _read_timeout(self) -> float | None:
        timeout = self.timeout
        if isinstance(timeout, (int, float)) and timeout > 0:
            return float(timeout)
        return socket.getdefaulttimeout()

    def connect(self) -> None:
        infos = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)
        last_err: OSError | None = None
        for af, socktype, proto, _, sa in infos:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(self._connect_timeout())
                sock.connect(sa)
                sock.settimeout(self._read_timeout())
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as exc:
                last_err = exc
                if sock is not None:
                    sock.close()
        if last_err is not None:
            raise last_err
        super().connect()


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(
            _IPv4HTTPSConnection,
            req,
            context=self._context,
        )


def _safe_int(value: Any) -> int | None:
    """``int(value)`` or None for null / non-numeric values (never raises)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def read_capped(resp: Any, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    """Read at most ``limit`` bytes; raise ``ValueError`` if the body is larger."""
    body = resp.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f"response body exceeds {limit} bytes")
    return body


def _default_fetch_bytes(url: str, timeout: float) -> bytes:
    opener = urllib.request.build_opener(
        _IPv4HTTPSHandler(context=ssl.create_default_context())
    )
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with opener.open(req, timeout=timeout) as resp:
        return read_capped(resp)


def _default_fetch_json(url: str, timeout: float) -> Any:
    return json.loads(_default_fetch_bytes(url, timeout).decode("utf-8"))


def _require_dict(payload: Any, what: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"{what}: expected JSON object, got {type(payload).__name__}")
    return payload


def fetch_wscn_lives(
    *,
    pages: int = 5,
    limit: int = 100,
    channel: str = DEFAULT_WSCN_CHANNEL,
    timeout: float = 10.0,
    since_ts: int | None = None,
    fetch_json: Callable[[str, float], dict[str, Any]] = _default_fetch_json,
) -> list[dict[str, Any]]:
    """Fetch up to ``pages`` pages of raw WallstreetCN live items."""
    raw_items: list[dict[str, Any]] = []
    cursor = ""
    for _ in range(max(1, pages)):
        params = {"channel": channel, "client": "pc", "limit": str(limit)}
        if cursor:
            params["cursor"] = cursor
        url = f"{DEFAULT_WSCN_URL}?{urllib.parse.urlencode(params)}"
        payload = _require_dict(fetch_json(url, timeout), "wscn")
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError("wscn: 'data' is not an object")
        items = data.get("items") or []
        if not isinstance(items, list):
            raise ValueError("wscn: 'data.items' is not a list")
        if not items:
            break
        raw_items.extend(items)
        if since_ts is not None:
            times = [
                t for t in (_safe_int(x.get("display_time")) for x in items if isinstance(x, dict))
                if t is not None
            ]
            if times and min(times) < since_ts:
                break
        cursor = str(data.get("next_cursor") or "")
        if not cursor:
            break
    return raw_items


def fetch_csrc_news(
    *,
    page_size: int = 20,
    timeout: float = 12.0,
    fetch_json: Callable[[str, float], dict[str, Any]] = _default_fetch_json,
) -> list[dict[str, Any]]:
    """Fetch latest CSRC official announcements from public searchList JSON."""
    params = {
        "_isAgg": "true",
        "_isJson": "true",
        "_pageSize": str(page_size),
        "_template": "index",
        "_rangeTimeGte": "",
        "_channelName": "",
        "page": "1",
    }
    url = f"{DEFAULT_CSRC_URL}?{urllib.parse.urlencode(params)}"
    payload = _require_dict(fetch_json(url, timeout), "csrc")
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise ValueError("csrc: 'data' is not an object")
    results = data.get("results") or []
    if not isinstance(results, list):
        raise ValueError("csrc: 'data.results' is not a list")
    return list(results)


def fetch_rss_feed(
    url: str,
    *,
    timeout: float = 10.0,
    fetch_bytes: Callable[[str, float], bytes] = _default_fetch_bytes,
) -> list[dict[str, str]]:
    """Fetch and parse one RSS feed."""
    return parse_rss_xml(fetch_bytes(url, timeout))


def format_markdown(
    items: list[FlashItem],
    *,
    scanned_by_source: dict[str, int],
    errors: dict[str, str],
    hours: float,
    min_score: int = 3,
) -> str:
    scan_desc = "、".join(f"{k}:{v}条" for k, v in scanned_by_source.items()) or "0条"
    header = (
        f"## 官方/宏观重磅快讯（近 {hours:g} 小时，门槛 score>={min_score}，"
        f"扫描 {scan_desc}，命中 {len(items)} 条）"
    )
    lines = [header]
    for src, err in errors.items():
        lines.append(f"> [警告] {src} 拉取失败：{err}")
    if not items:
        lines.extend(["", "（当前窗口内无命中条目）"])
        return "\n".join(lines)
    lines.append("")
    for item in items:
        tag = " [盘中政策异常]" if item.intraday_policy_anomaly else ""
        label = f"{SOURCE_LABELS.get(item.source, item.source)} score={item.score}"
        first_line = next((ln for ln in item.content.splitlines() if ln.strip()), "")
        headline = item.title or first_line[:80] or "（无标题）"
        when = f"{item.published_bjt}（仅日期）" if item.date_only else f"{item.published_bjt} BJT"
        lines.append(f"- **{when}** [{label}]{tag} | {headline}")
        if item.content and item.content != headline:
            snippet = " ".join(item.content.split())
            if len(snippet) > 180:
                snippet = snippet[:177] + "..."
            lines.append(f"  - {snippet}")
        if item.uri:
            lines.append(f"  - 来源：{item.uri}")
    return "\n".join(lines)


SOURCE_LABELS: dict[str, str] = {
    "wscn": "华尔街见闻",
    "csrc": "证监会官网",
    "fed": "美联储官网",
    "bloomberg": "Bloomberg",
    "reuters": "Reuters",
    "polymarket": "Polymarket",
    "kalshi": "Kalshi",
    "telegram": "Telegram",
    "hn": "HackerNews",
    "semianalysis": "SemiAnalysis",
    "huggingface": "HuggingFace",
    "finmind": "FinMind台股链",
}


def _json_list(value: Any) -> list[Any] | None:
    """Polymarket encodes ``outcomes`` / ``outcomePrices`` as JSON strings or lists."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return list(value) if isinstance(value, (list, tuple)) else None


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def polymarket_yes_prob(market: dict[str, Any]) -> float | None:
    """Price of the ``Yes`` outcome matched via ``outcomes``; None unless a finite 0..1 value."""
    outcomes = _json_list(market.get("outcomes"))
    prices = _json_list(market.get("outcomePrices"))
    if not outcomes or not prices or len(outcomes) != len(prices):
        return None
    for name, price in zip(outcomes, prices):
        if str(name).strip().lower() == "yes":
            prob = _finite_float(price)
            return prob if prob is not None and 0.0 <= prob <= 1.0 else None
    return None


def filter_polymarket_items(
    raw_markets: Iterable[dict[str, Any]],
    *,
    now_ts: int,
    min_score: int = 3,
    max_items: int = 10,
    snapshots: dict[str, dict[str, Any]] | None = None,
) -> list[FlashItem]:
    """Filter Polymarket non-sports markets with significant 24h volume & odds moves.

    With a previous snapshot for the slug the move is ``|Yes prob - snapshot|``
    (re-triggers only at >= ``POLYMARKET_TRIGGER_DELTA``); first sight uses
    ``|oneDayPriceChange|``. When ``snapshots`` is given it is updated in place:
    first sight and every score-3 trigger store the current Yes probability as
    the new baseline, so a market is never blacklisted by slug.
    """
    seen: set[str] = set()
    kept: list[FlashItem] = []
    first_seen: dict[str, float] = {}
    triggered: dict[str, float] = {}
    dt_bjt = datetime.fromtimestamp(now_ts, tz=BJT).strftime("%Y-%m-%d %H:%M:%S")
    for m in raw_markets:
        if not isinstance(m, dict):
            continue
        question = str(m.get("question") or "").strip()
        if not question or POLYMARKET_SPORTS_RE.search(question):
            continue
        vol24 = _finite_float(m.get("volume24hr")) or 0.0
        chg1d = _finite_float(m.get("oneDayPriceChange")) or 0.0
        if vol24 < 200_000:
            continue
        slug = str(m.get("slug") or m.get("id") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        prob = polymarket_yes_prob(m)
        if prob is None:
            # No exact, valid Yes price: cannot snapshot-diff, so it would repeat every run.
            continue
        prev = (snapshots or {}).get(slug)
        prev_prob = _finite_float(prev.get("yes_prob")) if isinstance(prev, dict) else None
        if prev_prob is not None:
            # Rounded so whole-cent moves (0.62 -> 0.70) are not lost to float error.
            move = round(abs(prob - prev_prob), 6)
            if move < POLYMARKET_TRIGGER_DELTA:
                continue  # below re-trigger threshold at any min_score (incl. --for-agent)
            score = 3
            move_desc = f"较上次快照 {prev_prob * 100:.1f}% 变化 {(prob - prev_prob) * 100:+.1f}%"
        else:
            move = round(abs(chg1d), 6)
            if move >= POLYMARKET_TRIGGER_DELTA:
                score = 3
            elif move >= 0.04 or vol24 >= 1_000_000:
                score = 2
            else:
                score = 1
            move_desc = f"单日赔率变化 {chg1d * 100:+.1f}%"
        if prev_prob is None:
            first_seen[slug] = prob
        if score < min_score:
            continue
        if score >= 3:
            triggered[slug] = prob
        content = f"Yes={prob * 100:.1f}% | 24h成交 ${vol24:,.0f} | {move_desc}"
        kept.append(
            FlashItem(
                source="polymarket",
                item_id=slug,
                display_time=now_ts,
                published_bjt=dt_bjt,
                score=score,
                title=question,
                content=content,
                uri=f"https://polymarket.com/event/{slug}",
                intraday_policy_anomaly=False,
            )
        )
    kept.sort(key=lambda x: (x.score, x.item_id), reverse=True)
    kept = kept[:max_items]
    if snapshots is not None:
        # Baseline moves only for triggers actually emitted (not cut by max_items).
        emitted = {x.item_id for x in kept}
        for slug, prob in first_seen.items():
            if slug in triggered and slug not in emitted:
                continue
            snapshots[slug] = {"yes_prob": prob, "ts": now_ts}
        for slug, prob in triggered.items():
            if slug in emitted:
                snapshots[slug] = {"yes_prob": prob, "ts": now_ts}
    return kept


def filter_kalshi_items(
    raw_markets: Iterable[dict[str, Any]],
    *,
    now_ts: int,
    min_score: int = 3,
    max_items: int = 10,
    seen_keys: set[str] | dict[str, int] | None = None,
) -> list[FlashItem]:
    """Filter Kalshi non-sports open markets with high 24h volume & odds moves."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    dt_bjt = datetime.fromtimestamp(now_ts, tz=BJT).strftime("%Y-%m-%d %H:%M:%S")
    for m in raw_markets:
        if not isinstance(m, dict):
            continue
        ticker = str(m.get("ticker") or "").strip()
        title = str(m.get("title") or "").strip()
        if not ticker or not title or ticker in seen:
            continue
        if m.get("mve_collection_ticker") or ticker.startswith("KXMVE"):
            continue
        if POLYMARKET_SPORTS_RE.search(title) or OVERSEAS_NOISE_RE.search(title):
            continue
        if seen_keys and f"kalshi:{ticker}" in seen_keys:
            continue
        vol24 = _finite_float(m.get("volume_24h_fp")) or _finite_float(m.get("volume_24h")) or 0.0
        last_p = _finite_float(m.get("last_price_dollars"))
        prev_p = _finite_float(m.get("previous_price_dollars"))
        if last_p is None or prev_p is None or vol24 < 50_000:
            continue
        move = round(abs(last_p - prev_p), 6)
        if move >= 0.08:
            score = 3
        elif move >= 0.04 or vol24 >= 250_000:
            score = 2
        else:
            score = 1
        if score < min_score:
            continue
        seen.add(ticker)
        content = f"Yes={last_p * 100:.1f}% | 24h成交 {vol24:,.0f} 张 | 变动 {(last_p - prev_p) * 100:+.1f}%"
        kept.append(
            FlashItem(
                source="kalshi",
                item_id=ticker,
                display_time=now_ts,
                published_bjt=dt_bjt,
                score=score,
                title=title,
                content=content,
                uri=f"https://kalshi.com/markets/{ticker}",
                intraday_policy_anomaly=False,
            )
        )
    kept.sort(key=lambda x: (x.score, x.item_id), reverse=True)
    return kept[:max_items]


def filter_huggingface_items(
    raw_models: Iterable[dict[str, Any]],
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
    max_items: int = 10,
) -> list[FlashItem]:
    """Filter rapidly trending HuggingFace open-source AI models."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or m.get("modelId") or "").strip()
        created = str(m.get("createdAt") or "").strip()
        if not mid or not created or mid in seen:
            continue
        if seen_keys and f"huggingface:{mid}" in seen_keys:
            continue
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_bjt = dt.astimezone(BJT)
        ts = int(dt_bjt.timestamp())
        likes = _safe_int(m.get("likes")) or 0
        trend = _finite_float(m.get("trendingScore")) or 0.0
        if likes >= 300 or trend >= 200:
            score = 3
        elif likes >= 100 or trend >= 80:
            score = 2
        else:
            score = 1
        if score < min_score:
            continue
        item = FlashItem(
            source="huggingface",
            item_id=mid,
            display_time=ts,
            published_bjt=dt_bjt.strftime("%Y-%m-%d %H:%M:%S"),
            score=score,
            title=f"HuggingFace 爆款模型：{mid}",
            content=f"likes={likes:,} | trendingScore={trend:.1f}",
            uri=f"https://huggingface.co/{mid}",
            intraday_policy_anomaly=False,
        )
        if not in_window(item, since_ts, until_ts):
            continue
        seen.add(mid)
        kept.append(item)
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    return kept[:max_items]


def filter_finmind_items(
    raw_rows: Iterable[dict[str, Any]],
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
    max_items: int = 10,
) -> list[FlashItem]:
    """Filter Taiwan AI hardware supply-chain monthly revenue releases by create_time."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("stock_id") or "").strip()
        sname = str(row.get("_stock_name") or sid).strip()
        ctime = str(row.get("create_time") or "").strip()
        rev = _finite_float(row.get("revenue"))
        ryear = _safe_int(row.get("revenue_year"))
        rmonth = _safe_int(row.get("revenue_month"))
        if not sid or not ctime or rev is None or not ryear or not rmonth:
            continue
        item_id = f"{sid}_{ryear}_{rmonth:02d}"
        if item_id in seen or (seen_keys and f"finmind:{item_id}" in seen_keys):
            continue
        try:
            dt_bjt = datetime.strptime(ctime[:10], "%Y-%m-%d").replace(tzinfo=BJT)
        except ValueError:
            continue
        ts = int(dt_bjt.timestamp())
        score = 3
        if score < min_score:
            continue
        item = FlashItem(
            source="finmind",
            item_id=item_id,
            display_time=ts,
            published_bjt=dt_bjt.strftime("%Y-%m-%d"),
            score=score,
            title=f"台股供应链月营收：{sname}({sid}) {ryear}年{rmonth}月营收 {rev / 1e8:.2f} 亿新台币",
            content=f"公告日期 {ctime[:10]} | 月营收 {rev:,.0f} TWD",
            uri=f"https://finmindtrade.com/analysis/#/Finance/income?stock_id={sid}",
            intraday_policy_anomaly=False,
            date_only=True,
        )
        if not in_window(item, since_ts, until_ts):
            continue
        seen.add(item_id)
        kept.append(item)
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    return kept[:max_items]


def prune_polymarket_snapshots(
    snapshots: dict[str, dict[str, Any]], max_keep: int = MAX_POLYMARKET_SNAPSHOTS
) -> dict[str, dict[str, Any]]:
    """Keep the newest ``max_keep`` valid snapshots by ``ts``."""
    valid = {
        k: v for k, v in snapshots.items()
        if isinstance(v, dict) and _finite_float(v.get("yes_prob")) is not None
    }
    order = sorted(valid, key=lambda k: (-(_safe_int(valid[k].get("ts")) or 0), k))
    return {k: valid[k] for k in order[:max_keep]}


def parse_telegram_channel_html(html_text: str, *, channel: str) -> list[dict[str, Any]]:
    """Parse public Telegram web preview (https://t.me/s/<channel>) messages."""
    blocks = html_text.split('data-post="')
    out: list[dict[str, Any]] = []
    for blk in blocks[1:]:
        post_id = blk.split('"', 1)[0].strip()
        dt_m = re.search(r'datetime="([^"]+)"', blk)
        txt_m = re.search(
            r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', blk, re.S
        )
        if not post_id or not dt_m or not txt_m:
            continue
        raw_txt = re.sub(r"<br\s*/?>", " ", txt_m.group(1), flags=re.I)
        raw_txt = re.sub(r"<[^>]+>", " ", raw_txt)
        clean_txt = " ".join(_html.unescape(raw_txt).split()).strip()
        if not clean_txt:
            continue
        out.append(
            {
                "id": post_id,
                "channel": channel,
                "datetime": dt_m.group(1),
                "text": clean_txt,
                "uri": f"https://t.me/{post_id}",
            }
        )
    return out


def filter_telegram_items(
    raw_msgs: Iterable[dict[str, Any]],
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
    max_items: int = 20,
) -> list[FlashItem]:
    """Filter public Telegram channel messages by time window and impact score."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    for raw in raw_msgs:
        if not isinstance(raw, dict):
            continue
        post_id = str(raw.get("id") or "").strip()
        dt_str = str(raw.get("datetime") or "").strip()
        text = str(raw.get("text") or "").strip()
        channel = str(raw.get("channel") or "").strip()
        if not post_id or not dt_str or not text or post_id in seen:
            continue
        try:
            dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_bjt = dt.astimezone(BJT)
        ts = int(dt_bjt.timestamp())
        if (since_ts is not None and ts < since_ts) or (until_ts is not None and ts >= until_ts):
            continue
        if seen_keys and f"telegram:{post_id}" in seen_keys:
            continue
        if OVERSEAS_NOISE_RE.search(text[:120]):
            score = 1
        elif TELEGRAM_HIGH_IMPACT_RE.search(text[:240]):
            score = 3
        else:
            score = 2
        if score < min_score:
            continue
        seen.add(post_id)
        headline = f"[{channel}] {text[:110]}" if channel else text[:110]
        kept.append(
            FlashItem(
                source="telegram",
                item_id=post_id,
                display_time=ts,
                published_bjt=dt_bjt.strftime("%Y-%m-%d %H:%M:%S"),
                score=score,
                title=headline,
                content=text,
                uri=str(raw.get("uri") or ""),
                intraday_policy_anomaly=is_intraday_policy_anomaly(headline, text, dt_bjt),
            )
        )
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    return kept[:max_items]


def filter_hn_items(
    raw_hits: Iterable[dict[str, Any]],
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    min_score: int = 3,
    max_items: int = 10,
) -> list[FlashItem]:
    """Filter high-point Hacker News stories for early tech/AI signals."""
    seen: set[str] = set()
    kept: list[FlashItem] = []
    for hit in raw_hits:
        if not isinstance(hit, dict):
            continue
        oid = str(hit.get("objectID") or "").strip()
        title = str(hit.get("title") or "").strip()
        ts = _safe_int(hit.get("created_at_i")) or 0
        points = _safe_int(hit.get("points")) or 0
        if not oid or not title or not ts or oid in seen:
            continue
        if (since_ts is not None and ts < since_ts) or (until_ts is not None and ts >= until_ts):
            continue
        if seen_keys and f"hn:{oid}" in seen_keys:
            continue
        if points >= 300 or HN_HIGH_IMPACT_RE.search(title):
            score = 3
        elif points >= 150:
            score = 2
        else:
            score = 1
        if score < min_score:
            continue
        seen.add(oid)
        dt_bjt = datetime.fromtimestamp(ts, tz=BJT)
        comments = _safe_int(hit.get("num_comments")) or 0
        uri = str(hit.get("url") or f"https://news.ycombinator.com/item?id={oid}")
        kept.append(
            FlashItem(
                source="hn",
                item_id=oid,
                display_time=ts,
                published_bjt=dt_bjt.strftime("%Y-%m-%d %H:%M:%S"),
                score=score,
                title=title,
                content=f"HN {points} points | {comments} comments",
                uri=uri,
                intraday_policy_anomaly=False,
            )
        )
    kept.sort(key=lambda x: (x.display_time, x.item_id), reverse=True)
    return kept[:max_items]


def _source_min_score(source: str, min_score: int | None, for_agent: bool) -> int:
    if min_score is not None:
        return min_score
    if for_agent:
        return FOR_AGENT_MIN_SCORE[source]
    return 3


def normalize_url(uri: str) -> str:
    """Host+path(+identity query) key for mechanical dedupe; '' when not a usable URL.

    Drops scheme, ``www.``, fragment, trailing slash and ``utm_*`` params, but
    keeps other query params (HN ``item?id=`` is the item identity).
    """
    text = (uri or "").strip()
    if not text:
        return ""
    parts = urllib.parse.urlsplit(text)
    host = parts.netloc.lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/")
    query = "&".join(
        sorted(p for p in parts.query.split("&") if p and not p.lower().startswith("utm_"))
    )
    return f"{host}{path}" + (f"?{query}" if query else "")


def normalize_title(title: str) -> str:
    return " ".join((title or "").lower().split())


def dedupe_items(items: Iterable[FlashItem]) -> list[FlashItem]:
    """Mechanical cross-source dedupe by normalised URL or identical normalised title.

    Keeps the higher-score, then earlier, then higher-priority source (order of
    ``ALL_SOURCES``). Empty URL / title never act as keys. Semantic merging of
    the same event under different headlines is left to the Agent.
    """
    priority = {src: i for i, src in enumerate(ALL_SOURCES)}
    ordered = sorted(
        items,
        key=lambda x: (-x.score, x.display_time, priority.get(x.source, len(priority)), x.item_id),
    )
    taken: set[str] = set()
    kept: list[FlashItem] = []
    for item in ordered:
        keys = []
        url_key = normalize_url(item.uri)
        if url_key:
            keys.append(f"u:{url_key}")
        title_key = normalize_title(item.title)
        if title_key:
            keys.append(f"t:{title_key}")
        if any(k in taken for k in keys):
            continue
        taken.update(keys)
        kept.append(item)
    return kept


def _channel_name(url: str) -> str:
    segs = [s for s in urllib.parse.urlsplit(url).path.split("/") if s]
    return segs[-2] if len(segs) >= 2 else (segs[-1] if segs else url)


def source_succeeded(source: str, scanned: dict[str, int], errors: dict[str, str]) -> bool:
    """True only if the source was scanned and neither it nor any of its channels errored."""
    if source not in scanned:
        return False
    return not any(k == source or k.startswith(f"{source}:") for k in errors)


# One task result: (scanned count or None if nothing was fetched, items, per-channel errors).
_TaskResult = Tuple[Optional[int], List[FlashItem], Dict[str, str]]


def collect_items(
    selected: Iterable[str],
    *,
    since_ts: int | None,
    until_ts: int | None = None,
    since_by_source: dict[str, int | None] | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    pages: int = 5,
    include_digests: bool = False,
    min_score: int | None = None,
    for_agent: bool = False,
    now_ts: int | None = None,
    polymarket_snapshots: dict[str, dict[str, Any]] | None = None,
    fetch_json: Callable[[str, float], Any] = _default_fetch_json,
    fetch_bytes: Callable[[str, float], bytes] = _default_fetch_bytes,
    max_workers: int = FETCH_WORKERS,
) -> tuple[list[FlashItem], dict[str, int], dict[str, str]]:
    """Fetch (concurrently) and filter the selected sources; return (items, scanned, errors).

    Each source filters by its own ``[since, until_ts)`` window and
    ``seen_keys`` before sorting/truncating. Bloomberg / Telegram failures are
    isolated per channel (``errors["bloomberg:markets"]``); a source counts as
    scanned if at least one channel returned. ``polymarket_snapshots`` is
    updated in place only when the Polymarket fetch succeeds.

    Default mode keeps ``score >= 3`` with prominence caps. ``for_agent`` keeps
    everything except heuristic format junk (score=1), lifts the overseas
    prominence-rank cut and widens the per-feed item cap, so the Agent sees the
    raw material and does its own 1-5 scoring and semantic dedupe.
    """
    selected = tuple(dict.fromkeys(selected))
    now = int(datetime.now(tz=timezone.utc).timestamp()) if now_ts is None else now_ts
    overseas_cap = FOR_AGENT_MAX_OVERSEAS_ITEMS if for_agent else 8
    bbg_rank = 10**6 if for_agent else 20
    rtrs_rank = 10**6 if for_agent else 15
    pm_snap_work = dict(polymarket_snapshots or {})

    def since(src: str) -> int | None:
        if since_by_source is not None and src in since_by_source:
            return since_by_source[src]
        return since_ts

    def ms(src: str) -> int:
        return _source_min_score(src, min_score, for_agent)

    def window(src: str) -> dict[str, Any]:
        return {"since_ts": since(src), "until_ts": until_ts, "seen_keys": seen_keys}

    def run_wscn() -> _TaskResult:
        raw = fetch_wscn_lives(pages=pages, since_ts=since("wscn"), fetch_json=fetch_json)
        got = filter_flash_items(raw, include_digests=include_digests, min_score=ms("wscn"), **window("wscn"))
        return len(raw), got, {}

    def run_csrc() -> _TaskResult:
        raw = fetch_csrc_news(fetch_json=fetch_json)
        return len(raw), filter_csrc_items(raw, min_score=ms("csrc"), **window("csrc")), {}

    def run_fed() -> _TaskResult:
        raw = fetch_rss_feed(DEFAULT_FED_RSS_URL, fetch_bytes=fetch_bytes)
        got = filter_rss_items(
            raw, source="fed", scorer=lambda t, c, _r: score_fed_item(t, c), min_score=ms("fed"), **window("fed")
        )
        return len(raw), got, {}

    def run_bloomberg() -> _TaskResult:
        raw: list[dict[str, str]] = []
        errs: dict[str, str] = {}
        ok = 0
        for url in DEFAULT_BLOOMBERG_RSS_URLS:
            try:
                raw.extend(fetch_rss_feed(url, fetch_bytes=fetch_bytes))
                ok += 1
            except SOURCE_ERRORS as exc:
                errs[f"bloomberg:{_channel_name(url)}"] = f"{type(exc).__name__}: {exc}"
        got = filter_rss_items(
            raw,
            source="bloomberg",
            scorer=lambda t, c, r: score_overseas_item(t, c, rank=r, max_rank=bbg_rank),
            min_score=ms("bloomberg"),
            max_items=overseas_cap,
            **window("bloomberg"),
        )
        return (len(raw) if ok else None), got, errs

    def run_reuters() -> _TaskResult:
        raw = fetch_rss_feed(DEFAULT_REUTERS_GNEWS_URL, fetch_bytes=fetch_bytes)
        got = filter_rss_items(
            raw,
            source="reuters",
            scorer=lambda t, c, r: score_overseas_item(t, c, rank=r, max_rank=rtrs_rank),
            min_score=ms("reuters"),
            max_items=overseas_cap,
            **window("reuters"),
        )
        return len(raw), got, {}

    def run_polymarket() -> _TaskResult:
        raw = fetch_json(DEFAULT_POLYMARKET_URL, 10.0)
        if not isinstance(raw, list):
            raise ValueError(f"polymarket: expected JSON list, got {type(raw).__name__}")
        got = filter_polymarket_items(
            raw,
            now_ts=now,
            min_score=ms("polymarket"),
            max_items=12 if for_agent else 6,
            snapshots=pm_snap_work,
        )
        # Snapshot-time items: only the upper bound applies (a replay drops them).
        got = [x for x in got if until_ts is None or x.display_time < until_ts]
        return len(raw), got, {}

    def run_telegram() -> _TaskResult:
        raw: list[dict[str, Any]] = []
        errs: dict[str, str] = {}
        ok = 0
        for ch in DEFAULT_TELEGRAM_CHANNELS:
            try:
                html_bytes = fetch_bytes(f"https://t.me/s/{ch}", 10.0)
                raw.extend(parse_telegram_channel_html(html_bytes.decode("utf-8", errors="replace"), channel=ch))
                ok += 1
            except SOURCE_ERRORS as exc:
                errs[f"telegram:{ch}"] = f"{type(exc).__name__}: {exc}"
        got = filter_telegram_items(
            raw, min_score=ms("telegram"), max_items=25 if for_agent else 10, **window("telegram")
        )
        return (len(raw) if ok else None), got, errs

    def run_hn() -> _TaskResult:
        payload = _require_dict(fetch_json(DEFAULT_HN_URL, 10.0), "hn")
        hits = payload.get("hits") or []
        if not isinstance(hits, list):
            raise ValueError("hn: 'hits' is not a list")
        got = filter_hn_items(hits, min_score=ms("hn"), max_items=12 if for_agent else 6, **window("hn"))
        return len(hits), got, {}

    def run_semianalysis() -> _TaskResult:
        raw = fetch_rss_feed(DEFAULT_SEMIANALYSIS_RSS_URL, fetch_bytes=fetch_bytes)
        got = filter_rss_items(
            raw,
            source="semianalysis",
            scorer=lambda _t, _c, _r: 3,
            min_score=ms("semianalysis"),
            max_items=8,
            **window("semianalysis"),
        )
        return len(raw), got, {}

    def run_huggingface() -> _TaskResult:
        raw = fetch_json(DEFAULT_HUGGINGFACE_URL, 10.0)
        if not isinstance(raw, list):
            raise ValueError("huggingface: expected JSON list")
        got = filter_huggingface_items(
            raw,
            min_score=ms("huggingface"),
            max_items=10 if for_agent else 5,
            **window("huggingface"),
        )
        return len(raw), got, {}

    def run_kalshi() -> _TaskResult:
        payload = _require_dict(fetch_json(DEFAULT_KALSHI_URL, 10.0), "kalshi")
        markets = payload.get("markets") or []
        if not isinstance(markets, list):
            raise ValueError("kalshi: 'markets' is not a list")
        got = filter_kalshi_items(
            markets,
            now_ts=now_ts,
            min_score=ms("kalshi"),
            max_items=10 if for_agent else 5,
            seen_keys=seen_keys,
        )
        return len(markets), got, {}

    def run_finmind() -> _TaskResult:
        since_dt = datetime.fromtimestamp(
            (since_by_source.get("finmind") if since_by_source else since_ts) or (now_ts - 45 * 86400),
            tz=BJT,
        ) - timedelta(days=45)
        start_date = since_dt.strftime("%Y-%m-%d")
        raw_rows: list[dict[str, Any]] = []
        errs: dict[str, str] = {}
        ok = 0
        for sid, sname in DEFAULT_FINMIND_WATCHLIST:
            url = (
                f"{DEFAULT_FINMIND_URL}?dataset=TaiwanStockMonthRevenue"
                f"&data_id={sid}&start_date={start_date}"
            )
            try:
                payload = _require_dict(fetch_json(url, 10.0), f"finmind:{sid}")
                rows = payload.get("data") or []
                if isinstance(rows, list):
                    for r in rows:
                        if isinstance(r, dict):
                            r = dict(r)
                            r["_stock_name"] = sname
                            raw_rows.append(r)
                ok += 1
            except SOURCE_ERRORS as exc:
                errs[f"finmind:{sid}"] = f"{type(exc).__name__}: {exc}"
        got = filter_finmind_items(
            raw_rows,
            min_score=ms("finmind"),
            **window("finmind"),
        )
        return (len(raw_rows) if ok else None), got, errs

    runners: dict[str, Callable[[], _TaskResult]] = {
        "wscn": run_wscn,
        "csrc": run_csrc,
        "fed": run_fed,
        "bloomberg": run_bloomberg,
        "reuters": run_reuters,
        "polymarket": run_polymarket,
        "kalshi": run_kalshi,
        "telegram": run_telegram,
        "hn": run_hn,
        "semianalysis": run_semianalysis,
        "huggingface": run_huggingface,
        "finmind": run_finmind,
    }
    tasks = [src for src in selected if src in runners]
    items: list[FlashItem] = []
    scanned: dict[str, int] = {}
    errors: dict[str, str] = {}
    if tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(tasks)))) as pool:
            futures = {src: pool.submit(runners[src]) for src in tasks}
            for src in tasks:
                try:
                    count, got, errs = futures[src].result()
                except Exception as exc:  # one broken source never sinks the others
                    errors[src] = f"{type(exc).__name__}: {exc}"
                    continue
                errors.update(errs)
                if count is None:
                    continue
                scanned[src] = count
                items.extend(got)
                if src == "polymarket" and polymarket_snapshots is not None:
                    polymarket_snapshots.clear()
                    polymarket_snapshots.update(pm_snap_work)

    items = dedupe_items(items)
    items.sort(key=lambda x: (x.display_time, x.source, x.item_id), reverse=True)
    return items, scanned, errors


def build_agent_payload(
    items: list[FlashItem],
    *,
    source_mode: str,
    hours: float,
    scanned_by_source: dict[str, int],
    errors: dict[str, str],
    min_score: int | None,
    generated_ts: int,
    max_content_chars: int = 400,
    window: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the ``--for-agent`` raw-material JSON.

    ``prefilter_score`` is this module's heuristic (or WallstreetCN's native)
    rating, not the Agent's 1-5 judgement; the Agent must re-score, dedupe
    across sources and verify primary sources before drafting cards.
    """
    candidates: list[dict[str, Any]] = []
    for item in items:
        content = " ".join(item.content.split())
        if len(content) > max_content_chars:
            content = content[: max_content_chars - 3] + "..."
        candidates.append(
            {
                "source": item.source,
                "source_label": SOURCE_LABELS.get(item.source, item.source),
                "item_id": item.item_id,
                "published_bjt": item.published_bjt,
                "display_time": item.display_time,
                "prefilter_score": item.score,
                "intraday_policy_anomaly": item.intraday_policy_anomaly,
                "date_only": item.date_only,
                "title": item.title,
                "content": content,
                "uri": item.uri,
            }
        )
    thresholds = (
        {src: min_score for src in FOR_AGENT_MIN_SCORE}
        if min_score is not None
        else dict(FOR_AGENT_MIN_SCORE)
    )
    return {
        "mode": "for-agent",
        "generated_bjt": datetime.fromtimestamp(generated_ts, tz=BJT).strftime("%Y-%m-%d %H:%M:%S"),
        "source_mode": source_mode,
        "hours": hours,
        "window": window or {},
        "prefilter_min_score": thresholds,
        "scanned_by_source": scanned_by_source,
        "errors": errors,
        "candidate_count": len(candidates),
        "agent_instructions": (
            "prefilter_score 只是脚本启发式/华尔街见闻原生评级，不是最终分。"
            "请 Agent 自行按 1-5 分打标（5=罕见级政策/宏观拐点，4=需当日核查，3=值得观察，"
            "2/1=常规或噪音），跨源合并同一事件，核对原始出处与衍生品反证后再生成机会卡。"
        ),
        "candidates": candidates,
    }


def _parse_bjt_timestamp(value: str) -> int:
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=BJT)
            return int(dt.timestamp())
        except ValueError:
            continue
    raise ValueError(f"Unsupported BJT timestamp: {value!r} (use 'YYYY-MM-DD HH:MM')")


def _fmt_bjt(ts: int | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=BJT).strftime("%Y-%m-%d %H:%M:%S")


def apply_window_and_state(
    items: list[FlashItem],
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    seen_keys: set[str] | dict[str, int] | None = None,
    since_by_source: dict[str, int | None] | None = None,
) -> list[FlashItem]:
    """Final guard: half-open ``[since, until_ts)`` (per-source since if given) and drop seen items.

    Polymarket is never dropped by ``seen_keys`` (snapshot diff handles repeats).
    """
    out: list[FlashItem] = []
    for item in items:
        since = since_ts
        if since_by_source is not None and item.source in since_by_source:
            since = since_by_source[item.source]
        if not in_window(item, since, until_ts) or _is_seen(item, seen_keys):
            continue
        out.append(item)
    return out


@dataclass
class FlashState:
    """``--state-file`` content: per-source cursors, seen keys -> last_seen_ts, Polymarket snapshots."""

    cursors: dict[str, int] = field(default_factory=dict)
    seen: dict[str, int] = field(default_factory=dict)
    polymarket_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)


def load_state(path: str | Path) -> FlashState:
    """Load structured state; also reads the legacy ``last_run_ts`` / ``seen_keys`` format.

    Legacy ``last_run_ts`` becomes every source's cursor and each legacy key's
    last-seen time. Legacy ``polymarket:*`` keys are dropped (that old slug
    blacklist is replaced by snapshot diffing). Missing file -> empty state;
    unreadable JSON raises ``ValueError``.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return FlashState()
    if not isinstance(data, dict):
        raise ValueError(f"state file {path} is not a JSON object")
    state = FlashState()
    raw_cursors = data.get("cursors")
    if isinstance(raw_cursors, dict):
        for src, ts in raw_cursors.items():
            val = _safe_int(ts)
            if val is not None:
                state.cursors[str(src)] = val
    raw_seen = data.get("seen")
    if isinstance(raw_seen, dict):
        for key, ts in raw_seen.items():
            state.seen[str(key)] = _safe_int(ts) or 0
    raw_snaps = data.get("polymarket_snapshots")
    if isinstance(raw_snaps, dict):
        state.polymarket_snapshots = prune_polymarket_snapshots(
            {str(k): v for k, v in raw_snaps.items()}, max_keep=10**9
        )
    legacy_ts = _safe_int(data.get("last_run_ts"))
    if legacy_ts is not None:
        for src in ALL_SOURCES:
            state.cursors.setdefault(src, legacy_ts)
    legacy_keys = data.get("seen_keys")
    if isinstance(legacy_keys, list):
        for key in legacy_keys:
            state.seen.setdefault(str(key), legacy_ts or 0)
    state.seen = {k: v for k, v in state.seen.items() if not k.startswith("polymarket:")}
    return state


def trim_seen(seen: dict[str, int], max_keys: int = MAX_SEEN_KEYS) -> dict[str, int]:
    """Keep the ``max_keys`` most recently seen keys (by ``last_seen_ts``, never by key order)."""
    newest = sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))[:max_keys]
    return dict(newest)


def save_state(path: str | Path, state: FlashState, *, max_seen: int = MAX_SEEN_KEYS) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 2,
        "cursors": dict(sorted(state.cursors.items())),
        "seen": trim_seen(state.seen, max_seen),
        "polymarket_snapshots": prune_polymarket_snapshots(state.polymarket_snapshots),
    }
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def advance_state(
    state: FlashState,
    *,
    selected: Iterable[str],
    scanned: dict[str, int],
    errors: dict[str, str],
    emitted: Iterable[FlashItem],
    window_end: int,
    now_ts: int,
) -> list[str]:
    """Advance cursors of cleanly fetched sources only; record emitted items as seen.

    Cursors never move backwards. Returns the sources whose cursor advanced.
    """
    advanced: list[str] = []
    for src in selected:
        if source_succeeded(src, scanned, errors):
            state.cursors[src] = max(state.cursors.get(src, window_end), window_end)
            advanced.append(src)
    for item in emitted:
        if item.source != "polymarket":
            state.seen[item_key(item)] = now_ts
    return advanced


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "On-demand unified score>=3 macro flash check (WallstreetCN + CSRC + Fed + "
            "Bloomberg + Reuters + Polymarket + Telegram + Hacker News)."
        ),
    )
    parser.add_argument(
        "--source",
        choices=("all", *ALL_SOURCES),
        default="all",
        help="Which source(s) to query (default: all).",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=None,
        help=(
            "Minimum unified importance score to keep (default: 3; with "
            "--for-agent defaults to per-source raw-material thresholds)."
        ),
    )
    parser.add_argument(
        "--for-agent",
        action="store_true",
        help=(
            "Emit raw-material candidate JSON for an Agent to score 1-5, "
            "dedupe across sources and draft opportunity cards. Only pure "
            "format junk (digest templates, video/podcast/opinion URLs, "
            "ceremonial notices, lagging minutes) is dropped."
        ),
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=24.0,
        help=(
            "Lookback hours from the window end, used for sources without a cursor "
            "(default: 24; <=0 disables the lower bound)."
        ),
    )
    parser.add_argument(
        "--since-bjt",
        default=None,
        help="Explicit window start in BJT ('YYYY-MM-DD HH:MM'), inclusive; overrides cursors and --hours.",
    )
    parser.add_argument(
        "--until-bjt",
        default=None,
        help=(
            "Explicit window end in BJT ('YYYY-MM-DD HH:MM'), exclusive: window is [since, until). "
            "Means a historical replay: Polymarket (live odds) is skipped and --state-file is "
            "neither read nor written unless --commit-state."
        ),
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help=(
            "JSON state: per-source cursors (advance only on clean fetch), seen keys with "
            "last-seen time (newest 2000 kept) and Polymarket snapshots."
        ),
    )
    parser.add_argument(
        "--commit-state",
        action="store_true",
        help="With --until-bjt, still read and write --state-file (cursors never move backwards).",
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=5,
        help="Maximum WallstreetCN API pages to scan (100 items/page, default: 5).",
    )
    parser.add_argument(
        "--include-digests",
        action="store_true",
        help="Include WallstreetCN routine daily roundup posts (e.g. 要闻汇总).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON instead of Markdown.",
    )
    return parser


def _err(msg: str) -> None:
    print(f"[wscn_flash] {msg}", file=sys.stderr)


def main(
    argv: list[str] | None = None,
    *,
    fetch_json: Callable[[str, float], Any] = _default_fetch_json,
    fetch_bytes: Callable[[str, float], bytes] = _default_fetch_bytes,
    now_ts: int | None = None,
) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    now_ts = int(datetime.now(tz=timezone.utc).timestamp()) if now_ts is None else now_ts

    replay = args.until_bjt is not None
    try:
        until_ts: int | None = _parse_bjt_timestamp(args.until_bjt) if replay else None
        since_explicit = _parse_bjt_timestamp(args.since_bjt) if args.since_bjt else None
    except ValueError as exc:
        _err(f"error: {exc}")
        return 2
    window_end = until_ts if until_ts is not None else now_ts

    use_state = bool(args.state_file) and (not replay or args.commit_state)
    if args.commit_state and not args.state_file:
        _err("note: --commit-state has no effect without --state-file")
    if replay and args.state_file and not args.commit_state:
        _err("note: --until-bjt replay: state file is neither read nor written (add --commit-state to override)")
    state = FlashState()
    if use_state:
        try:
            state = load_state(args.state_file)
        except (OSError, ValueError) as exc:
            _err(f"error: cannot read state file: {exc}")
            return 2

    selected = ALL_SOURCES if args.source == "all" else (args.source,)
    if replay and "polymarket" in selected:
        selected = tuple(s for s in selected if s != "polymarket")
        _err("note: Polymarket is a live odds snapshot and is skipped in --until-bjt replay")
    if not selected:
        _err("error: no source left to query")
        return 2

    since_by_source: dict[str, int | None] = {}
    for src in selected:
        if since_explicit is not None:
            since: int | None = since_explicit
        elif use_state and src in state.cursors:
            since = state.cursors[src]
        else:
            since = int(window_end - args.hours * 3600) if args.hours > 0 else None
        if since is not None and (replay or since_explicit is not None) and since >= window_end:
            _err(
                f"error: empty window for {src}: since {_fmt_bjt(since)} >= until {_fmt_bjt(window_end)} BJT "
                "(window is [since, until))"
            )
            return 2
        since_by_source[src] = since

    items, scanned_by_source, errors = collect_items(
        selected,
        since_ts=None,
        until_ts=until_ts,
        since_by_source=since_by_source,
        seen_keys=state.seen if use_state else None,
        pages=args.pages,
        include_digests=args.include_digests,
        min_score=args.min_score,
        for_agent=args.for_agent,
        now_ts=now_ts,
        polymarket_snapshots=state.polymarket_snapshots if use_state else None,
        fetch_json=fetch_json,
        fetch_bytes=fetch_bytes,
    )
    items = apply_window_and_state(
        items,
        until_ts=until_ts,
        since_by_source=since_by_source,
        seen_keys=state.seen if use_state else None,
    )
    if use_state:
        advance_state(
            state,
            selected=selected,
            scanned=scanned_by_source,
            errors=errors,
            emitted=items,
            window_end=window_end,
            now_ts=now_ts,
        )
        try:
            save_state(args.state_file, state)
        except OSError as exc:
            _err(f"error: cannot write state file: {exc}")
            return 1

    exit_code = 0 if not errors or scanned_by_source else 1
    window_info = {
        "since_bjt_by_source": {k: _fmt_bjt(v) for k, v in since_by_source.items()},
        "until_bjt": _fmt_bjt(until_ts) if until_ts is not None else None,
        "half_open": True,
        "replay": replay,
        "state_written": use_state,
    }

    if args.for_agent:
        print(
            json.dumps(
                build_agent_payload(
                    items,
                    source_mode=args.source,
                    hours=args.hours,
                    scanned_by_source=scanned_by_source,
                    errors=errors,
                    min_score=args.min_score,
                    generated_ts=now_ts,
                    window=window_info,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return exit_code

    min_score = 3 if args.min_score is None else args.min_score
    if args.as_json:
        out = {
            "source_mode": args.source,
            "min_score": min_score,
            "include_digests": args.include_digests,
            "hours": args.hours,
            "window": window_info,
            "scanned_by_source": scanned_by_source,
            "errors": errors,
            "matched": len(items),
            "items": [asdict(x) for x in items],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            format_markdown(
                items,
                scanned_by_source=scanned_by_source,
                errors=errors,
                hours=args.hours,
                min_score=min_score,
            )
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
