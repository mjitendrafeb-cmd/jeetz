#!/usr/bin/env python3
"""
fetch_news.py — News fetching module for Daily Credit Intelligence Report.
Pulls headlines from RBI, SEBI, Google News, BSE, rating agencies, Telegram, and company watchlist.
Each item includes a URL where available so Claude can render clickable links.
"""

import os
import re
import json
import time
import datetime
import requests
import feedparser
from bs4 import BeautifulSoup

from fetch_telegram import fetch_telegram_channels
from fetch_web import fetch_all_web


# ---------------------------------------------------------------------------
# Source quality tiers — used to tag items for Claude
# T1 = Primary/Regulatory, T2 = Quality press, T3 = Aggregated/social
# ---------------------------------------------------------------------------
_TIER1 = {"rbi", "sebi", "bse", "nhb", "rbi-enforcement", "careedge", "crisil", "icra",
           "care ratings", "india ratings", "care", "fimmda", "ccil"}
_TIER2 = {"economic times", "et", "mint", "livemint", "business standard", "financial express",
           "bloomberg", "reuters", "hindu business line", "moneycontrol", "cnbctv18"}


def _source_tier(source: str) -> str:
    s = source.lower()
    if any(t in s for t in _TIER1):
        return "[T1]"
    if any(t in s for t in _TIER2):
        return "[T2]"
    return ""


def load_config() -> dict:
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(base, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_watchlist() -> list[str]:
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(base, "watchlist.txt")
    if not os.path.exists(path):
        return []
    companies = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                companies.append(line)
    return companies


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return " ".join(text.split())


# Patterns to drop at fetch time — live market tickers, intraday moves, stock tips
_SKIP_PATTERNS = re.compile(
    r'\b(sensex|nifty|bse sensex|nse nifty)\b.{0,40}(\+|-)\d+|'
    r'\b(open higher|open lower|opens (flat|green|red)|market open|benchmarks open)\b|'
    r'\bstock(s)? to (buy|sell|watch)\b|'
    r'\b(top (gainers|losers)|multibagger|target price|buy call|sell call)\b|'
    r'\bintraday\b|'
    r'\battend(s)? (investor|analyst) (meet|conference|day)\b|'
    r'\binvestor meet\b|'
    r'\bsets? record date\b|'
    r'\brecord date for (dividend|commercial paper|cp maturity|interest)\b|'
    r'\bcommercial paper maturit\b|'
    r'\bsets? (ex-date|ex date)\b',
    re.IGNORECASE
)


# ---------------------------------------------------------------------------
# Language filter — English-only desk
# ---------------------------------------------------------------------------
# Script blocks for the Indian languages that actually show up in these feeds,
# plus Arabic (Urdu). Matching on script is far more reliable than word lists:
# a headline in Devanagari is unambiguous, whereas transliterated Hindi in
# Latin script is rare in these sources.
_INDIC_SCRIPT_RE = re.compile(
    "["
    "\u0900-\u097F"   # Devanagari  — Hindi, Marathi, Nepali
    "\u0980-\u09FF"   # Bengali / Assamese
    "\u0A00-\u0A7F"   # Gurmukhi    — Punjabi
    "\u0A80-\u0AFF"   # Gujarati
    "\u0B00-\u0B7F"   # Odia
    "\u0B80-\u0BFF"   # Tamil
    "\u0C00-\u0C7F"   # Telugu
    "\u0C80-\u0CFF"   # Kannada
    "\u0D00-\u0D7F"   # Malayalam
    "\u0D80-\u0DFF"   # Sinhala
    "\u0600-\u06FF"   # Arabic      — Urdu
    "]"
)

# Regional-language mastheads. Their copy is occasionally syndicated in Latin
# script, so the script test alone would miss them.
_REGIONAL_DOMAIN_RE = re.compile(
    r"(navbharattimes|maharashtratimes|amarujala|jagran|bhaskar|livehindustan|"
    r"patrika|lokmat|loksatta|abplive\.com/hindi|aajtak|zeenews\.india\.com/hindi|"
    r"hindi\.|/hindi/|marathi\.|/marathi/|tamil\.|/tamil/|telugu\.|/telugu/|"
    r"kannada\.|/kannada/|malayalam\.|/malayalam/|bangla\.|/bangla/|gujarati\.|"
    r"/gujarati/|eenadu|sakshi\.com|dinamalar|dinakaran|mathrubhumi|manoramaonline|"
    r"anandabazar|prabhatkhabar|divyabhaskar|sandesh\.com|gujaratsamachar)",
    re.IGNORECASE,
)


def _is_non_english(item: str) -> bool:
    """True when a fetched line is regional-language content."""
    if _REGIONAL_DOMAIN_RE.search(item):
        return True
    # Ignore the URL when script-testing: percent-encoding never carries
    # Indic characters, but a slug might, and that is not the headline.
    text = re.sub(r"\|\s*URL:\S+", " ", item)
    hits = len(_INDIC_SCRIPT_RE.findall(text))
    if not hits:
        return False
    letters = sum(1 for c in text if c.isalpha()) or 1
    # A stray glyph in an otherwise English headline (a rupee-adjacent
    # transliteration, a quoted name) should not condemn the item.
    return hits / letters > 0.15


# Individual-company share-price moves. S2-S5 are the industry / sector /
# economy sections — an entity's intraday move belongs in none of them, and
# the 7:30 prompt already lists this under SKIP ("intraday moves, top
# gainers/losers"). The existing _SKIP_PATTERNS only caught index-level moves
# (Sensex/Nifty), so company-level ones walked straight through:
#   "Godfrey Phillips shares jump 7% as Samir Modi seeks peace with mother"
#   "Zydus Wellness Share Price Falls Over 3% After Q1 Net Profit Declines"
# Deliberately requires a shares/stock token NEAR a move verb, so "raises Rs
# 500 crore via share sale" and "RBI allows banks to issue shares" survive.
_STOCK_MOVE_RE = re.compile(
    r"\b(shares?|stock|share price|scrip|m-?cap)\b[^.|]{0,40}?\b"
    r"(jump|rall(y|ies|ied)|surg|soar|zoom|spike|climb|gain|rise|rises|risen|"
    r"advanc|drop|fall|fell|slip|slid|declin|tank|plunge|crash|slump|tumbl|"
    r"sink|sank|dip)\w*"
    r"|\b(jump|rall(y|ies)|surg|soar|zoom|spike|climb|gain|drop|fall|slip|"
    r"declin|tank|plunge|crash|slump|tumbl)\w*\b[^.|]{0,25}\b(shares?|stock|share price)\b"
    r"|\bsell[- ]?off\b"
    r"|\bshares?\s+(up|down)\s+\d"
    r"|\b(hits?|touch\w*|scal\w*)\s+(52[- ]week|record|all[- ]time|lifetime)\s+(high|low)\b",
    re.IGNORECASE,
)


def _is_market_ticker(title: str, summary: str = "") -> bool:
    # Stock-move framing is tested on the HEADLINE only — a summary that
    # mentions a share move in passing should not condemn a real story.
    return bool(_SKIP_PATTERNS.search(title) or _SKIP_PATTERNS.search(summary)
                or _STOCK_MOVE_RE.search(title))


def _fmt(source: str, title: str, summary: str, url: str = "", body: str = "", pub_date: str = "") -> str:
    tier = _source_tier(source)
    body_part = f" [BODY: {body[:400]}]" if body else ""
    date_part = f" | PUB:{pub_date}" if pub_date else ""
    link = f" | URL:{url}" if url else ""
    return f"{tier}{source}: {title} — {summary[:200]}{body_part}{date_part}{link}"


def _fetch_article_body(url: str) -> str:
    """Fetch first 400 chars of article body text. Returns empty string on failure."""
    if not url or not url.startswith("http"):
        return ""
    try:
        r = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        text = " ".join(soup.get_text().split())
        return text[:400]
    except Exception:
        return ""


def _fetch_pdf_text(url: str) -> str:
    """Extract text from first 2 pages of a PDF URL. Returns first 600 chars."""
    if not url or not url.lower().endswith(".pdf"):
        return ""
    try:
        import pdfplumber
        import io
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        with pdfplumber.open(io.BytesIO(r.content)) as pdf:
            text = ""
            for page in pdf.pages[:2]:
                text += (page.extract_text() or "") + " "
        return text.strip()[:600]
    except Exception:
        return ""


_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# RBI migrated to website.rbi.org.in — old scripts/rss.aspx serves nothing.
_RBI_FEEDS = [
    "https://website.rbi.org.in/web/rbi/press-releases/rss",
    "https://website.rbi.org.in/web/rbi/notifications/rss",
    "https://www.rbi.org.in/pressreleases_rss.xml",
    "https://www.rbi.org.in/notifications_rss.xml",
]


def fetch_rbi_news() -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    body_fetches = 0
    for feed_url in _RBI_FEEDS:
        try:
            feed = feedparser.parse(feed_url, agent=_UA)
            for entry in feed.entries[:20]:
                if not _is_recent(entry, 48):
                    continue
                title = _clean(entry.get("title", "")).strip()
                if not title or title.lower() in seen:
                    continue
                summary = _clean(entry.get("summary", entry.get("description", ""))).strip()
                url = entry.get("link", "")
                pub_date = ""
                pub = entry.get("published_parsed")
                if pub:
                    import time as _time
                    try:
                        pub_date = _time.strftime("%d %b", pub)
                    except Exception:
                        pass
                if _is_market_ticker(title, summary):
                    continue
                body = ""
                if body_fetches < 8:
                    body = _fetch_pdf_text(url) if url.lower().endswith(".pdf") else _fetch_article_body(url)
                    body_fetches += 1
                seen.add(title.lower())
                items.append(_fmt("RBI", title, summary, url, body, pub_date))
        except Exception as exc:
            print(f"[fetch_news] RBI feed error ({feed_url}): {exc}")
        if len(items) >= 15:
            break

    # RSS endpoints are flaky — always guarantee RBI coverage via Google News.
    if not items:
        try:
            query = "RBI press release OR notification OR circular OR master direction when:2d"
            url = (
                f"https://news.google.com/rss/search"
                f"?q={requests.utils.quote(query)}&hl=en-IN&gl=IN&ceid=IN:en"
            )
            feed = feedparser.parse(url, agent=_UA)
            for entry in feed.entries[:10]:
                raw_title = _clean(entry.get("title", "")).strip()
                if not raw_title or raw_title.lower() in seen:
                    continue
                summary = _clean(entry.get("summary", "")).strip()
                if _is_market_ticker(raw_title, summary):
                    continue
                title = raw_title.rsplit(" - ", 1)[0].strip() if " - " in raw_title else raw_title
                seen.add(raw_title.lower())
                items.append(_fmt("RBI", title, summary, entry.get("link", "")))
        except Exception as exc:
            print(f"[fetch_news] RBI Google fallback error: {exc}")

    print(f"[fetch_news] RBI RSS: {len(items)} items (last 48h)")
    return items


def fetch_rbi_enforcement() -> list[str]:
    """Scrape RBI enforcement actions page for recent monetary penalties."""
    try:
        url = "https://www.rbi.org.in/Scripts/EnforcementAction.aspx"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        soup = BeautifulSoup(r.text, "html.parser")
        items = []
        cutoff = datetime.date.today() - datetime.timedelta(days=7)
        watchlist = load_watchlist()
        for row in soup.find_all("tr")[1:15]:
            cols = row.find_all("td")
            if len(cols) < 3:
                continue
            entity = _clean(cols[0].get_text())
            penalty = _clean(cols[1].get_text()) if len(cols) > 1 else ""
            date_str = _clean(cols[-1].get_text())
            if not entity:
                continue
            # Try to parse date
            try:
                row_date = datetime.datetime.strptime(date_str, "%d-%b-%Y").date()
                if row_date < cutoff:
                    continue
            except Exception:
                pass
            text = f"RBI monetary penalty on {entity}"
            if penalty:
                text += f" — {penalty}"
            item = f"[T1]RBI-Enforcement: {text} | URL:{url}"
            # Watchlist cross-check: if first word of any watchlist company appears in entity name
            entity_lower = entity.lower()
            for company in watchlist:
                first_word = company.split()[0].lower()
                if len(first_word) > 2 and first_word in entity_lower:
                    item = f"[WATCHLIST — {company}] {item}"
                    break
            items.append(item)
        print(f"[fetch_news] RBI enforcement: {len(items)} items")
        return items
    except Exception as exc:
        print(f"[fetch_news] RBI enforcement error: {exc}")
        return []


def fetch_sebi_news() -> list[str]:
    try:
        feed = feedparser.parse("https://www.sebi.gov.in/sebirss.xml")
        items = []
        for entry in feed.entries[:20]:
            if not _is_recent(entry, 48):
                continue
            title = _clean(entry.get("title", "")).strip()
            summary = _clean(entry.get("summary", entry.get("description", ""))).strip()
            url = entry.get("link", "")
            pub_date = ""
            pub = entry.get("published_parsed")
            if pub:
                import time as _time
                try:
                    pub_date = _time.strftime("%d %b", pub)
                except Exception:
                    pass
            if title and not _is_market_ticker(title, summary):
                if url.lower().endswith(".pdf"):
                    body = _fetch_pdf_text(url)
                else:
                    body = _fetch_article_body(url)
                items.append(_fmt("SEBI", title, summary, url, body, pub_date))
        print(f"[fetch_news] SEBI RSS: {len(items)} items (last 48h)")
        return items
    except Exception as exc:
        print(f"[fetch_news] SEBI RSS error: {exc}")
        return []


# Targeted queries covering all report sections
_GOOGLE_QUERIES = [
    ("RBI", "RBI India monetary policy repo rate liquidity"),
    ("RBI", "RBI circular regulation banking India"),
    ("SEBI", "SEBI India capital market regulation bond"),
    ("Banking", "Indian bank NPA stressed assets credit"),
    ("Banking", "SBI HDFC ICICI Axis bank results earnings"),
    ("NBFC", "NBFC India loan disbursement stress liquidity"),
    ("NBFC", "microfinance MFI India NPA collections"),
    ("HFC", "housing finance India HFC mortgage home loan"),
    ("HFC", "LIC Housing HDFC housing affordable housing"),
    ("Broking", "India broking fintech SEBI regulation stock broker"),
    ("Bonds", "India bond market yield G-sec government securities"),
    ("Bonds", "India corporate bond credit spread debenture"),
    ("CP", "commercial paper India money market CP issuance"),
    # Dedicated higher-recall queries for the Structured Finance topic row
    # (team.json "Structured Finance (Topic)") -- that row has no company
    # name to anchor a per-entity query, so it depends entirely on this
    # bulk feed plus alias re-matching in send_team_news.py's
    # _match_companies. The original single plain-word-list line here
    # ("India securitisation ABS RMBS PTC pool") returned 0 hits in
    # production -- Google News RSS treats an unquoted word list as an
    # implicit AND of every word, and no real headline in a 48h window
    # contains all five of those specific terms together. _company_query
    # already proves the fix: quoted phrases OR'd together, exactly like
    # a real per-entity query, not a keyword soup.
    ("Securitisation", '"securitisation" OR "pass through certificate" OR '
                        '"PTC pool" OR "PTC transaction" India'),
    ("Securitisation", '"asset-backed securities" OR "mortgage-backed securities" OR '
                        '"RMBS" OR "structured obligation rating" OR "SO rating" India'),
    ("Ratings", "credit rating upgrade downgrade India CRISIL ICRA CareEdge India Ratings"),
    ("Ratings", "rating watch negative outlook India bond issuer"),
]


def _is_recent(entry, hours: int = 48, assume: bool = True) -> bool:
    """Return True if entry was published within the last N hours.

    assume controls undated entries: True for primary feeds (RBI RSS
    sometimes omits dates), False for Google News (always dated, so a
    missing date means something is off — drop it).
    """
    pub = entry.get("published_parsed")
    if not pub:
        return assume
    import calendar
    pub_ts = calendar.timegm(pub)
    return (time.time() - pub_ts) <= hours * 3600


def _parse_gnews(url: str, label: str):
    """Fetch a Google News RSS URL with a browser UA and timeout, then parse.

    feedparser.parse(url) fetches with its own default user-agent and no
    timeout — Google silently serves empty results to that UA, which made
    Google News return 0 items with no error. Fetch explicitly instead.
    """
    resp = requests.get(url, headers={"User-Agent": _UA}, timeout=15)
    feed = feedparser.parse(resp.content)
    if resp.status_code != 200 or not feed.entries:
        print(f"[fetch_news] Google News empty for '{label}' "
              f"(HTTP {resp.status_code}, {len(feed.entries)} entries)")
    return feed


def _bing_news_feed(query: str, label: str):
    """Fallback for a per-company query Google answered with an empty feed
    (HTTP 200 / 0 entries -- about half the watchlist on a typical run,
    including entities with same-day coverage). Bing News RSS is a separate
    index with its own throttling, so it can fill gaps Google leaves.
    Returns an object shaped like a Google feed (.entries of dicts with
    title "headline - Source", summary, link, published_parsed) so the
    caller's loop needs no second code path. Never raises."""
    import urllib.parse as _up
    from types import SimpleNamespace
    empty = SimpleNamespace(entries=[])
    try:
        url = ("https://www.bing.com/news/search?q=" + _up.quote(query)
               + "&format=rss&setmkt=en-IN&cc=IN")
        resp = requests.get(url, headers={"User-Agent": _UA}, timeout=15)
        if resp.status_code != 200:
            return empty
        feed = feedparser.parse(resp.content)
        out = []
        for e in feed.entries:
            title = _clean(e.get("title", "")).strip()
            if not title:
                continue
            link = e.get("link", "") or ""
            # Bing wraps the publisher URL: .../apiclick.aspx?...&url=<real>
            q = _up.parse_qs(_up.urlparse(link).query)
            if q.get("url"):
                link = q["url"][0]
            source = (e.get("news_source") or "").strip()
            if not source and link:
                source = _up.urlparse(link).netloc.replace("www.", "")
            out.append({
                "title": f"{title} - {source}" if source else title,
                "summary": e.get("summary", e.get("description", "")),
                "link": link,
                "published_parsed": e.get("published_parsed"),
            })
        return SimpleNamespace(entries=out)
    except Exception as exc:
        print(f"[fetch_news] Bing fallback error for '{label}': {str(exc)[:100]}")
        return empty


def fetch_google_news(days_back: int = 2) -> list[str]:
    items = []
    seen_titles: set[str] = set()
    alias_map = _load_aliases()

    for (tag, query) in _GOOGLE_QUERIES:
        try:
            url = (
                f"https://news.google.com/rss/search"
                f"?q={requests.utils.quote(query + f' when:{days_back}d')}&hl=en-IN&gl=IN&ceid=IN:en"
            )
            feed = _parse_gnews(url, query)
            count = 0
            for entry in feed.entries:
                if count >= 3:
                    break
                if not _is_recent(entry, 24 * max(1, days_back), assume=False):
                    continue
                raw_title = _clean(entry.get("title", "")).strip()
                if not raw_title or raw_title in seen_titles:
                    continue
                summary = _clean(entry.get("summary", entry.get("description", ""))).strip()
                if _is_market_ticker(raw_title, summary):
                    continue
                seen_titles.add(raw_title)
                source = tag
                title = raw_title
                if " - " in raw_title:
                    parts = raw_title.rsplit(" - ", 1)
                    title = parts[0].strip()
                    source = parts[1].strip()
                link = entry.get("link", "")
                pub_date = ""
                pub = entry.get("published_parsed")
                if pub:
                    import time as _time
                    try:
                        pub_date = _time.strftime("%d %b", pub)
                    except Exception:
                        pass
                items.append(_fmt(source, title, summary, link, pub_date=pub_date))
                count += 1
        except Exception as exc:
            print(f"[fetch_news] Google News error for '{query}': {exc}")

    return items


def fetch_newsapi_news(api_key: str) -> list[str]:
    if not api_key:
        return []
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=48)
    from_date = (datetime.date.today() - datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    try:
        resp = requests.get(
            "https://newsapi.org/v2/everything",
            params={
                "q": (
                    "RBI OR SEBI OR NBFC OR HFC OR securitisation OR "
                    "'commercial paper' OR 'credit rating' OR 'bond market' India"
                ),
                "language": "en",
                "sortBy": "publishedAt",
                "from": from_date,
                "pageSize": 30,
                "domains": (
                    "economictimes.indiatimes.com,livemint.com,"
                    "business-standard.com,reuters.com,financialexpress.com"
                ),
            },
            headers={"X-Api-Key": api_key},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        items = []
        for article in data.get("articles", []):
            pub_str = article.get("publishedAt", "")
            if pub_str:
                try:
                    pub = datetime.datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
                    if pub < cutoff:
                        continue
                except Exception:
                    pass
            source = article.get("source", {}).get("name", "NewsAPI")
            title = _clean(article.get("title", "")).strip()
            description = _clean(article.get("description", "")).strip()
            url = article.get("url", "")
            if title:
                items.append(_fmt(source, title, description, url))
        print(f"[fetch_news] NewsAPI: {len(items)} articles within 48h")
        return items
    except Exception as exc:
        print(f"[fetch_news] NewsAPI error: {exc}")
        return []


# ---------------------------------------------------------------------------
# Entity naming — query construction and verification
# ---------------------------------------------------------------------------
# The old query was the first TWO words of the company name, unquoted:
#   "Small Industries Development Bank of India" -> "Small Industries"
#   "Micro Units Development and Refinance Agency" -> "Micro Units"
#   "Bank of India" / "Bank of Baroda" / "Bank of Maharashtra" -> "Bank of"
# Measured on the live 370-entity list: 30 entities shared a query with at
# least one other entity, and ~9 queried a common English phrase. That is the
# root cause of the recurring mis-attribution warnings — SIDBI collecting
# "small business" stories, MUDRA collecting "micro-businesses". The guard in
# the team mailer then discarded them, so the entity burned a request and got
# NO coverage at all.
#
# Now: quote the full core name (so "Bank of India" cannot match Baroda) and
# OR in an auto-derived acronym, which handles exactly the worst cases —
# SIDBI and MUDRA fall out of the initials with no manual data entry.

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(limited|ltd|private|pvt|public|company|co|corporation|corp|"
    r"incorporated|inc|llp|plc)\b\.?", re.IGNORECASE)
_PAREN_CODE_RE = re.compile(r"\([^)]*\)")          # "(BLR)", "(CQR)"
_TRAILING_CODE_RE = re.compile(r"\s*[-–]\s*[A-Za-z]{1,4}\s*$")   # "- MA"
_NAME_STOP = {"of", "and", "the", "for", "&", "in"}
# Words too common in BFSI names to identify a firm on their own — a lone
# hit on one of these is not evidence the story is about that entity.
_GENERIC_NAME_WORD = {
    "finance", "financial", "services", "capital", "housing", "credit",
    "investment", "investments", "securities", "insurance", "banking",
    "national", "india", "indian", "industries", "development", "holdings",
    "enterprises", "solutions", "resources", "ventures", "partners",
    "management", "asset", "assets", "microfin", "microfinance", "general",
    "tourism", "travel", "leisure", "hospitality",
    # "central" alone identifies nothing -- "Generali Central Insurance
    # names Prem Sivadas chief commercial officer" reached S1 tagged to
    # Central Bank of India purely because "central" is 7+ characters and
    # otherwise ungated by the lone-word length floor below. Reported live.
    "central",
}

# For entities whose first two significant words are BOTH themselves
# generic banking vocabulary ("central" + "bank"), the two-sig-word rule
# below fires on any story that calls RBI "the central bank" -- a routine
# generic phrase in financial journalism, not a mention of this entity.
# Reported live: an RBI FCNR(B)-surplus story reached S1 tagged to Central
# Bank of India for exactly this reason. Requiring the acronym or the full
# "central bank of india" phrase closes it without touching any other
# entity's matching.
_AMBIGUOUS_CORE_CONTEXT = {
    "central bank of india": re.compile(
        r"\bcbi\b|\bcentral bank of india\b", re.IGNORECASE),
    # Same trap as Central Bank of India: "Au" is too short to be a
    # significant word and "Bank"/"Limited" are filler, leaving only
    # "small"+"finance" -- generic SFB-category vocabulary shared by every
    # other small finance bank. Reported live: Ujjivan/Equitas/Jana/
    # Utkarsh SFB stories (none naming "AU" at all) all reached S1 tagged
    # to Au SFB purely on "small finance bank" appearing in the text.
    "au small finance bank": re.compile(
        r"\bau\b|\basfb\b|\bau sfb\b|\bau bank\b", re.IGNORECASE),
}


def _core_name(company: str) -> str:
    """Strip legal suffixes and branch codes: the searchable core."""
    s = _PAREN_CODE_RE.sub(" ", company or "")
    s = _TRAILING_CODE_RE.sub("", s)
    s = _LEGAL_SUFFIX_RE.sub(" ", s)
    s = " ".join(s.split()).strip(" ,.-")
    # Never strip a name down to nothing ("India Limited" -> "India").
    return s or " ".join((company or "").split()[:3])


def _name_acronym(core: str) -> str:
    """SIDBI / MUDRA / NABARD style initialism. Only for names long enough
    that the acronym is meaningful — a 2-word name's initials are noise."""
    words = [w for w in core.split() if w.lower() not in _NAME_STOP and w[:1].isalpha()]
    return "".join(w[0].upper() for w in words) if len(words) >= 4 else ""


def _load_aliases() -> dict:
    """Optional manual overrides: aliases.json maps company -> [alias, ...].
    Auto-acronyms cover most cases; this is for names the rules cannot
    derive (Pinelabs -> "Pine Labs", tickers, former names)."""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(base, "aliases.json"), encoding="utf-8") as f:
            data = json.load(f)
        return {k.strip().lower(): [str(a) for a in v if str(a).strip()]
                for k, v in data.items()}
    except Exception:
        return {}


# Business-descriptor words that trail an Indian financial entity's
# REGISTERED name but are routinely dropped in press coverage. "Alpha
# Alternatives Financial Services Private Limited" is reported as "Alpha
# Alternatives"; "Bharti Axa Life Insurance" as "Bharti Axa". Because the
# query is a QUOTED exact phrase, the registered form matches neither, and
# the story is never fetched at all — measured on the live list, 87 of 370
# entities (~24%) carry a 4+ word core name with no alias to rescue them.
_NAME_TAIL_DESCRIPTOR = {
    "financial", "finance", "services", "service", "capital", "housing",
    "home", "mutual", "fund", "funds", "asset", "assets", "management",
    "managers", "life", "general", "insurance", "assurance", "bank",
    "banking", "india", "broking", "brokers", "broker", "securities",
    "investment", "investments", "credit", "advisors", "advisory",
    "holdings", "enterprises", "corporation", "trust", "trustee",
    "stock", "stocks", "share", "shares", "company", "co", "private",
    "solutions", "ventures", "partners", "fincorp", "finserve",
    "and", "&",
}


# A shortened name starting with one of these is a description of an
# institution rather than a name for one. "Central Bank of India" would
# shorten to "Central Bank" — and the RBI is called "India's central bank"
# in practically every monetary-policy story ever written, so that query
# would hand the whole of S3's RBI coverage to one watchlist row. Same
# family as _ENTITY_PREFIX_BLOCK_RE below, which catches this at
# verification time; blocking it here stops it being SEARCHED for at all.
_SHORT_NAME_BLOCK_HEAD = {
    "bank", "state", "central", "union", "federal", "reserve", "exim",
    "world", "punjab", "small", "new", "first", "the",
}

# Full short-form phrases blocked outright, checked after descriptor
# stripping. _SHORT_NAME_BLOCK_HEAD catches an over-broad FIRST word; this
# catches an over-broad WHOLE phrase that survives because neither word is
# individually generic. Reported case: "Red Fort Capital Finance Company
# Private Limited" -> "Red Fort" after stripping "Capital"/"Finance" as
# descriptors — a real short form, but one that collides with the Delhi
# monument (constant news volume, especially every Independence Day).
# Named Indian landmarks are exactly this trap: two ordinary words that
# are individually fine but name something world-famous together.
_SHORT_NAME_BLOCK_PHRASE = {
    "red fort", "india gate", "gateway of india", "taj mahal",
    "golden temple", "lotus temple", "charminar", "hawa mahal",
    "victoria memorial", "howrah bridge",
}


def _short_name(core: str) -> str:
    """The distinctive head of a long registered name, or "" when it cannot
    be shortened safely.

    Trailing business descriptors are stripped one at a time and the result
    is never taken below two words, so "Alpha Alternatives Financial
    Services" -> "Alpha Alternatives" while "Alpha" alone (far too broad)
    is never produced. A short form whose first word is itself tiny or
    generic is rejected outright: "Au Small Finance Bank" would reduce to
    "Au Small", which would pull in every story containing those words.
    """
    words = core.split()
    if len(words) < 3:
        return ""                       # already short; nothing to gain

    # Phase 1 — drop trailing business descriptors, never below two words,
    # so "HDFC Life Insurance" keeps the press form "HDFC Life" instead of
    # being stripped all the way down to "HDFC".
    while len(words) > 2 and words[-1].lower().strip(".,") in _NAME_TAIL_DESCRIPTOR:
        words = words[:-1]
    # Phase 2 — a trailing connective is never a name ending. This one MAY
    # take the result below two words, and that is the point: it is what
    # forces "Bank of India" to give up rather than become "Bank of".
    while words and words[-1].lower().strip(".,") in _NAME_STOP:
        words = words[:-1]
    if len(words) == len(core.split()):
        return ""                       # nothing was stripped
    # Two words minimum. Stripping a trailing connective is what stops
    # "Bank of India" collapsing to the catastrophic "Bank of" — that
    # phrase would match every Bank of Baroda/Maharashtra story ever
    # written, which is the exact failure _ENTITY_PREFIX_BLOCK_RE exists
    # to catch downstream. Better to give up on shortening than to widen
    # the net that far.
    if len(words) < 2:
        return ""
    head = words[0].lower().strip(".,")
    if len(head) < 3 or head in _GENERIC_NAME_WORD or head in _SHORT_NAME_BLOCK_HEAD:
        return ""                       # "Au Small", "Central Bank" — too broad
    phrase = " ".join(w.lower().strip(".,") for w in words)
    if phrase in _SHORT_NAME_BLOCK_PHRASE:
        return ""                       # "Red Fort" — a famous landmark, not a company name
    return " ".join(words)


_MIN_DERIVED_ACRONYM_LEN = 5


def _company_query(company: str, aliases: list[str], broad: bool = False) -> str:
    """Quoted phrase OR acronym OR aliases — precision over recall.

    broad=True additionally ORs in the shortened press form of a long
    registered name (see _short_name). Opt-in, and used only by the 7:40
    team mail: the 7:30 report's query construction is deliberately left
    byte-identical. Recall widens, but precision does not depend on the
    query — every fetched story is still put through
    _story_mentions_entity() before it is tagged to the entity.
    """
    core = _core_name(company)
    parts = [f'"{core}"']
    ac = _name_acronym(core)
    # 7:40 only (broad=True): a derived 4-letter initialism is noise, not a
    # name the press uses -- "Star Health and Allied Insurance" -> SHAI
    # pulled NBA and malware stories, "Bharti Axa Life Insurance" -> BALI
    # pulled Bali travel pieces. Five letters and up (SIDBI, MUDRA, IREDA)
    # are still real; a 4-letter one the desk wants (IL&FS, KSFC) is typed
    # as a console alias and reaches the query through the alias loop.
    if ac and (not broad or len(ac) >= _MIN_DERIVED_ACRONYM_LEN):
        parts.append(ac)
    if broad:
        short = _short_name(core)
        if short and short.lower() != core.lower():
            parts.append(f'"{short}"')
    for a in aliases:
        a = a.strip()
        # A "+"-joined alias ("Navi+Sachin") is an AND requirement checked
        # by _story_mentions_entity, not a literal search phrase -- Google
        # would either strip the "+" or search for it literally, neither
        # of which is the intent. The company's own core name is already
        # in the query above, so fetching isn't affected by skipping it
        # here.
        if a and "+" not in a:
            parts.append(f'"{a}"' if " " in a else a)
    # A console alias often IS the auto-derived short form ("Alpha
    # Alternatives"); repeating it in the query wastes characters and looks
    # broken in the logs. Case-insensitive, order preserved.
    seen, uniq = set(), []
    for pt in parts:
        k = pt.lower()
        if k not in seen:
            seen.add(k)
            uniq.append(pt)
    return " OR ".join(uniq)


# A short entity name is a substring of longer, unrelated names — "Bank of
# India" matches inside "Reserve Bank of India", "State Bank of India",
# "Central Bank of India". A plain `in` test let an RBI story get tagged
# [WATCHLIST — Bank of India] the moment such a short name is on the list
# (this exact class of bug reached production in the team mailer's own
# matcher before being fixed there). Neither watchlist.txt's 41 names nor
# team.json's 370 currently include a bare "Bank of India"-style short name,
# but the check is shared code and the list is edited over time, so the
# guard belongs here rather than depending on today's list staying safe.
_ENTITY_PREFIX_BLOCK_RE = re.compile(
    r"(?:\breserve|\bstate|\bcentral|\bunion|\bfederal|\bexim|"
    r"export[- ]import|\bworld|\bpunjab national|"
    # Same "Bank of India" substring-inside-"Small Industries Development
    # Bank of India (SIDBI)" collision fixed in send_team_news.py's own
    # copy of this block list -- kept in sync since both files match
    # the same class of short-name-inside-longer-name story.
    r"\bsmall industries development)\s+$",
    re.IGNORECASE,
)


def _text_contains_name(text: str, phrase: str) -> bool:
    """Word-boundary substring match that rejects a hit sitting inside a
    longer institution name."""
    if not phrase:
        return False
    for m in re.finditer(re.escape(phrase), text):
        if m.start() and text[m.start() - 1].isalnum():
            continue
        if m.end() < len(text) and text[m.end()].isalnum():
            continue
        if _ENTITY_PREFIX_BLOCK_RE.search(text[:m.start()]):
            continue
        return True
    return False


# Weekly people-moves / appointments round-ups (e.g. ET BFSI's "BFSI
# Leadership Round-up: Key appointments across banking, insurance and ...")
# name the entities only in the article body, so the headline/summary
# entity check below always rejects them -- reported live: Avendus
# Finance's new-CEO item was lost this way. For the 7:40 such headlines are
# passed on as candidates; send_team_news.py reads the article body and
# tags the round-up to whichever watchlist entities it actually names.
_ROUNDUP_HEADLINE_RE = re.compile(
    r"\b(round-?up|key appointments|appointments|people moves|leadership (moves|changes)|"
    r"management (moves|changes)|executive moves|job moves|who moved where|c-suite moves)\b",
    re.IGNORECASE)


def _story_mentions_entity(company: str, aliases: list[str], text: str,
                           min_derived_acronym: int = 0) -> bool:
    """Verify the story actually concerns this entity. Replaces the old
    first-word test, which passed anything starting with 'Small', 'Bank',
    'National'..."""
    t = (text or "").lower()
    core = _core_name(company)
    core_guard = _AMBIGUOUS_CORE_CONTEXT.get((core or "").lower())
    if core_guard:
        return bool(core_guard.search(text or ""))
    if core and _text_contains_name(t, core.lower()):
        return True
    # Per explicit instruction: a derived acronym or console alias is
    # trusted the moment its text is found -- no additional "connects
    # back to X" context required. _AMBIGUOUS_ACRONYM_CONTEXT is no
    # longer consulted for either path.
    ac = _name_acronym(core)
    if (ac and len(ac) >= min_derived_acronym
            and re.search(rf"\b{re.escape(ac)}\b", text or "", re.IGNORECASE)):
        return True
    for a in aliases:
        a = a.strip()
        if not a:
            continue
        # "+"-joined alias ("Navi+Sachin"): an AND requirement, every part
        # must appear somewhere in the text. Mirrors send_team_news.py's
        # _alias_matches -- see its docstring for why this exists.
        parts = [p.strip() for p in a.split("+") if p.strip()]
        if parts and all(_text_contains_name(t, p.lower()) for p in parts):
            return True
    # If the full core name literally appears in the text but only inside a
    # longer institution name (the prefix-block case above), that is strong
    # evidence the story is about the LONGER entity — the word-level fallback
    # below must not use the same words to reach the opposite conclusion.
    if core and core.lower() in t:
        return False
    # Requiring the first THREE significant words all be present rejected
    # genuine stories: "Anand Rathi seeks higher borrowing limits" failed
    # for 'Anand Rathi Share and Stock Brokers' because the headline has no
    # "share". Match on the first two significant words instead, which is
    # how the mailer's own _mentions_company already works.
    sig = [w.lower() for w in core.split()
           if len(w) > 3 and w.lower() not in _NAME_STOP]
    if not sig:
        return False
    matched = [w for w in sig[:2] if w in t]
    if len(matched) >= 2:
        return True
    # A lone word only counts when it is long enough to identify the firm on
    # its own — "indostar" or "profectus" do, "tata" does not (it would pull
    # in every other Tata company's news).
    return bool(matched and len(matched[0]) >= 7 and matched[0] not in _GENERIC_NAME_WORD)


def fetch_company_news(per_company_cap: int = 3, companies=None, days_back: int = 2,
                       broad_queries: bool = False, extra_aliases=None) -> list[str]:
    """per_company_cap: how many stories to keep from each company's
    Google News results. Default 3 = the 7:30 report's long-standing
    behaviour (do not change). The 7:40 team mail passes a wider value
    because it has its own mechanical junk filter to absorb the noise.

    companies: which entities to query. Defaults to watchlist.txt, which is
    the 7:30 report's own 41-name list. The 7:40 mail passes its 370
    team.json entities instead — those are managed in the web console and
    were NEVER being queried, so 332 of the desk's entities could not
    produce S1 news at all however much was published about them."""
    companies = companies or load_watchlist()
    if not companies:
        return []

    items = []
    seen_titles: set[str] = set()
    # Was read from a name that only exists inside fetch_google_news(), so
    # EVERY company's query died with a NameError before it was ever sent —
    # the whole per-entity watchlist fetch silently returned nothing.
    alias_map = _load_aliases()
    # Console-supplied aliases (team.json's per-row "Aliases / Short names"
    # column) are merged on top of aliases.json. The desk knows the market
    # name for its own entities — "BOI", "Alpha Alternatives", "HDFC Life" —
    # far better than any rule can derive it, and this lets them fix a
    # missed entity themselves instead of waiting on a code change. Merged
    # rather than replacing so the hand-maintained aliases.json still counts.
    if extra_aliases:
        for co, al in extra_aliases.items():
            key = str(co).strip().lower()
            if not key:
                continue
            merged = list(alias_map.get(key, []))
            for a in al or []:
                a = str(a).strip()
                if a and a.lower() not in {x.lower() for x in merged}:
                    merged.append(a)
            alias_map[key] = merged
    # Where watchlist results actually go. Without this the loop was a black
    # box: a company whose feed had entries logged nothing at all, so an
    # over-strict filter looked identical to Google returning no news.
    _stats = {"entries": 0, "cos_with_entries": 0, "drop_old": 0,
              "drop_dup": 0, "drop_ticker": 0, "drop_name": 0,
              "bing_tried": 0, "bing_recovered": 0}
    roundups: dict = {}

    # Query EVERY company (no global early-break) so a long watchlist isn't
    # starved — with 340 names the old `len(items) >= 60` cap stopped after
    # ~30 companies. Per-company output is capped at 2, and generate_report's
    # 100k-char input cap trims the tail if the total ever gets large.
    empty_streak = 0
    for company in companies:
        try:
            aliases = alias_map.get(company.strip().lower(), [])
            query = _company_query(company, aliases, broad=broad_queries)
            url = (
                f"https://news.google.com/rss/search"
                f"?q={requests.utils.quote(query + f' when:{days_back}d')}&hl=en-IN&gl=IN&ceid=IN:en"
            )
            feed = _parse_gnews(url, _core_name(company))
            if broad_queries and not feed.entries:
                _stats["bing_tried"] += 1
                feed = _bing_news_feed(query, _core_name(company))
                if feed.entries:
                    _stats["bing_recovered"] += 1
            # Google throttles rapid-fire requests by returning empty feeds.
            # If many queries come back empty in a row, back off harder.
            if not feed.entries:
                empty_streak += 1
                if empty_streak >= 15:
                    time.sleep(2.0)
                    empty_streak = 0
            else:
                empty_streak = 0
            count = 0
            _stats["entries"] += len(feed.entries)
            if feed.entries:
                _stats["cos_with_entries"] += 1
            for entry in feed.entries:
                # Google often ranks technical-chart noise above the real
                # story, so a tight cap can drop genuine results (this lost an
                # Indostar Q1 item). A wider cap costs no extra requests —
                # same one query per company, we just keep more of its results.
                if count >= per_company_cap:
                    break
                if not _is_recent(entry, 24 * max(1, days_back), assume=False):
                    _stats["drop_old"] += 1
                    continue
                raw_title = _clean(entry.get("title", "")).strip()
                if not raw_title or raw_title in seen_titles:
                    _stats["drop_dup"] += 1
                    continue
                summary = _clean(entry.get("summary", entry.get("description", ""))).strip()
                if _is_market_ticker(raw_title, summary):
                    _stats["drop_ticker"] += 1
                    continue
                if not _story_mentions_entity(
                        company, aliases, raw_title + " " + summary,
                        min_derived_acronym=(_MIN_DERIVED_ACRONYM_LEN
                                             if broad_queries else 0)):
                    if broad_queries and _ROUNDUP_HEADLINE_RE.search(raw_title):
                        if raw_title not in roundups:
                            r_title, r_source = raw_title, "Google News"
                            if " - " in raw_title:
                                r_title, r_source = (x.strip() for x in raw_title.rsplit(" - ", 1))
                            roundups[raw_title] = (
                                f"[ROUNDUP-CANDIDATE] "
                                f"{_fmt(r_source, r_title, summary, entry.get('link', ''))}")
                        continue
                    _stats["drop_name"] += 1
                    # A flat "first 12 rejections in the whole run" cap was
                    # exhausted by companies starting with '3' and 'A' alone
                    # (alphabetical iteration order) -- every rejection past
                    # that was invisible, so a real "why did my entity's news
                    # never show up" question (reported live for Earlysalary
                    # / Fibe) could not be answered from the log at all.
                    # One line per DISTINCT company instead spreads the
                    # budget across the whole list; still bounded overall so
                    # a universally bad day cannot flood the log.
                    seen_cos = _stats.setdefault("_name_reject_seen", set())
                    if company not in seen_cos and len(seen_cos) < 150:
                        seen_cos.add(company)
                        print(f"[watchlist] name-check rejected for '{company[:34]}': "
                              f"{raw_title[:76]}")
                    continue
                seen_titles.add(raw_title)
                source = "Google News"
                title = raw_title
                if " - " in raw_title:
                    parts = raw_title.rsplit(" - ", 1)
                    title = parts[0].strip()
                    source = parts[1].strip()
                link = entry.get("link", "")
                pub_date = ""
                pub = entry.get("published_parsed")
                if pub:
                    import time as _time
                    try:
                        pub_date = _time.strftime("%d %b", pub)
                    except Exception:
                        pass
                items.append(f"[WATCHLIST — {company}] {_fmt(source, title, summary, link, pub_date=pub_date)}")
                count += 1
            time.sleep(0.3)
        except Exception as exc:
            print(f"[fetch_news] Company news error for '{company}': {exc}")

    if roundups:
        items.extend(roundups.values())
        print(f"[watchlist] {len(roundups)} appointments/round-up headline(s) passed on "
              f"for an article-body check: "
              + "; ".join(t[:60] for t in list(roundups)[:5]))
    print(f"[watchlist] {len(companies)} companies queried, "
          f"{_stats['cos_with_entries']} returned results, "
          f"{_stats['entries']} raw entries -> {len(items)} kept | dropped: "
          f"old={_stats['drop_old']} dup={_stats['drop_dup']} "
          f"ticker={_stats['drop_ticker']} name-check={_stats['drop_name']}"
          + (f" | Bing fallback recovered {_stats['bing_recovered']}"
             f"/{_stats['bing_tried']} empty-Google entities"
             if _stats["bing_tried"] else ""))
    return items


def _normalise_key(item: str) -> str:
    text = re.sub(r"^\[[^\]]+\]\s*", "", item)  # strip [TAG — x] prefix
    text = re.sub(r"^\[T\d\]", "", text)         # strip tier tag
    return text.split(" — ")[0].lower().strip()[:120]


def fetch_all_news(newsapi_key: str = "", apply_seen: bool = True,
                   per_company_cap: int = 3, companies=None,
                   max_items: int = 200, days_back: int = 2,
                   telegram_days_back: int | None = None,
                   broad_company_queries: bool = False,
                   extra_aliases=None) -> tuple[str, dict]:
    """Returns (news_text, source_summary) where source_summary maps source name → item count."""
    cfg = load_config()
    sources = cfg.get("sources", {})

    def src_on(key: str) -> bool:
        return sources.get(key, True)

    # Load 5-day seen-headline filter
    seen_keys: set[str] = set()
    _seen_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "seen_headlines.json"
    )
    today_str = str(datetime.date.today())
    try:
        with open(_seen_path, encoding="utf-8") as f:
            data = json.load(f)
        if "days" in data:
            for d, keys in data["days"].items():
                if d < today_str:
                    # Re-normalise on load: legacy keys included the summary
                    # text after " — ", which _normalise_key strips — without
                    # this the filter never matched and old items recurred.
                    seen_keys.update(_normalise_key(k) for k in keys)
        elif data.get("date", "") < today_str:
            seen_keys = {_normalise_key(k) for k in data.get("keys", [])}
    except Exception:
        pass

    all_items: list[str] = []
    summary: dict[str, int] = {}

    def _add(key: str, items: list[str]) -> None:
        summary[key] = len(items)
        all_items.extend(items)

    if src_on("rbi_rss"):
        rbi = fetch_rbi_news()
        enf = fetch_rbi_enforcement()
        summary["RBI RSS"] = len(rbi)
        summary["RBI Enforcement"] = len(enf)
        all_items.extend(rbi)
        all_items.extend(enf)

    if src_on("sebi_rss"):
        _add("SEBI RSS", fetch_sebi_news())

    if src_on("rating_agencies"):
        try:
            from fetch_ratings import fetch_all_ratings
            _add("Rating Agencies", fetch_all_ratings())
        except Exception as exc:
            summary["Rating Agencies"] = 0
            print(f"[fetch_news] Rating agencies error: {exc}")

    if src_on("google_news"):
        _add("Google News", fetch_google_news(days_back))

    if src_on("newsapi"):
        _add("NewsAPI", fetch_newsapi_news(newsapi_key))

    if src_on("company_watchlist"):
        _add("Watchlist (Google)", fetch_company_news(per_company_cap, companies, days_back,
                                                      broad_queries=broad_company_queries,
                                                      extra_aliases=extra_aliases))
        try:
            # fetch_bse.fetch_bse_announcements (the JSON-API path) removed --
            # confirmed dead on every run ("JSON decode failed", 0 rows from
            # both endpoints), superseded by the working fetch_web.fetch_bse_rss
            # RSS path already folded into "Web Scraper" below.
            # fetch_bse_financials stays: Monday-only by design (returns []
            # every other day), not broken.
            from fetch_bse import fetch_bse_financials
            watchlist = load_watchlist()
            _add("BSE Financials", fetch_bse_financials(watchlist))
        except Exception as exc:
            summary["BSE"] = 0
            print(f"[fetch_news] BSE error: {exc}")

    if src_on("telegram"):
        channels = cfg.get("telegram_channels", [])
        if channels:
            # Defaults to 1 (24h) so the 7:30 report's Telegram intake is
            # exactly what it has always been; the team mail passes its own
            # window so Friday's posts survive to Monday's edition.
            _add("Telegram", fetch_telegram_channels(channels, telegram_days_back or 1))
        else:
            summary["Telegram"] = 0

    if src_on("web_scraper"):
        try:
            _add("Web Scraper", fetch_all_web(
                cfg.get("web_sources", {}),
                cfg.get("custom_scrape_urls", []),
                days_back=days_back,
                companies=companies,
            ))
        except Exception as exc:
            summary["Web Scraper"] = 0
            print(f"[fetch_news] Web scraper error: {exc}")

    # Drop non-English items before anything else looks at them. Google News
    # India and several aggregator feeds mix in Hindi/Marathi/Tamil/Bengali
    # copy, which this desk does not read. Applied here, at the one point
    # every fetcher converges, so both the 7:30 and 7:40 mails are covered.
    pre_lang = len(all_items)
    all_items = [i for i in all_items if not _is_non_english(i)]
    if pre_lang != len(all_items):
        print(f"[fetch_news] Dropped {pre_lang - len(all_items)} non-English/regional items")

    # Deduplicate within this batch
    dedup_seen: set[str] = set()
    unique: list[str] = []
    for item in all_items:
        key = _normalise_key(item)
        if not key:
            key = item[:120].lower()
        if key not in dedup_seen:
            dedup_seen.add(key)
            unique.append(item)
        # 200 is the 7:30 report's long-standing ceiling, sized for its AI
        # prompt. The 7:40 mail passes None: its volume is spread across
        # ~60 recipients who each see only their own entities, so a global
        # count limits nobody's inbox — it just deletes news. And because
        # the entity list is alphabetical, a binding cap would drop the
        # same alphabetically-last entities every day, silently. Recency
        # (48h) and relevance are the real filters.
        if max_items is not None and len(unique) >= max_items:
            print(f"[fetch_news] item cap {max_items} reached — "
                  f"{len(all_items) - len(unique)} later items not considered")
            break

    pre_dedup = len(unique)
    if not apply_seen:
        seen_keys = set()  # caller keeps its own memory (e.g. team mailer)
    if seen_keys:
        unique = [item for item in unique if _normalise_key(item) not in seen_keys]
        print(f"[fetch_news] After 30-day dedup filter: {len(unique)} items (was {pre_dedup})")

    summary["__total__"] = len(unique)
    summary["__pre_dedup__"] = pre_dedup

    if not unique:
        return "No news items were fetched today. Please check network connectivity and RSS feed availability.", summary

    lines = [f"{i + 1}. {item}" for i, item in enumerate(unique)]
    return "\n".join(lines), summary
