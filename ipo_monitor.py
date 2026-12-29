import datetime as dt
import email.utils
import json
import math
import os
import random
import re
import statistics
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

IST = ZoneInfo("Asia/Kolkata")
LISTED_RETENTION_DAYS = 7
CLOSED_STALE_DAYS = 25
GMP_STALE_HOURS = 48.0
MAX_HISTORY_POINTS_PER_IPO = 60

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
]

TARGET_GMP_DOMAINS = [
    "ipomaster.net",
    "alphave.in",
    "ipo360.in",
    "ipowiz.in",
    "ipo4u.in",
]

# Non-IPO words/tokens that appear in headlines and must never create IPO entries
INVALID_COMPANY_TOKENS = {
    "sebi", "restricts", "advisory", "circular", "gmp", "latest", "live", "upcoming",
    "mainboard", "sme", "india", "indian", "changing", "smaller", "issues", "top",
    "best", "how", "why", "what", "when", "check", "update", "updates", "news",
    "market", "grey", "premium", "listing", "allotment", "subscription", "status",
    "today", "week", "month", "year", "guide", "analysis", "review", "watch",
}

GENERIC_NAME_TOKENS = {
    "ipo", "limited", "ltd", "india", "indian", "private", "pvt", "industries",
    "industry", "technologies", "technology", "tech", "systems", "solutions",
    "services", "holdings", "holding", "group", "corp", "corporation", "company",
    "co", "enterprises", "enterprise", "trust", "invit", "nse", "bse", "sme",
    "emerge", "mainboard", "mb", "live", "open", "closed", "closing", "upcoming",
    "ongoing", "listed", "allotted", "new", "the", "and", "of", "for", "f", "b",
}

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _browser_headers(referer: str = "https://www.google.com/") -> Dict[str, str]:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
        "Accept-Language": "en-IN,en-GB;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Referer": referer,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


def _safe_get(
    url: str,
    timeout: int = 10,
    referer: str = "https://www.google.com/",
    session: Optional[requests.Session] = None,
) -> Optional[requests.Response]:
    """Best-effort HTTP GET with browser-like headers and one retry on soft errors."""
    client = session or requests
    for attempt in range(2):
        try:
            resp = client.get(url, timeout=timeout, headers=_browser_headers(referer), allow_redirects=True)
            if resp.status_code == 200 and resp.text:
                return resp
            if resp.status_code in (429, 502, 503, 504) and attempt == 0:
                continue
            return None
        except Exception:
            if attempt == 1:
                return None
    return None


def _make_soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


# Minimal verified cold-start seed (used ONLY if both saved state and live trackers fail)
SEED_LIFECYCLE_IPOS: List[Dict[str, Any]] = [
    {
        "slug": "transline-technologies",
        "company": "Transline Technologies Limited",
        "segment": "MAINBOARD",
        "status": "OPEN",
        "price_low": 252.0,
        "price_high": 265.0,
        "lot_size": 56,
        "issue_size_cr": 429.07,
        "open_date": "2026-12-28",
        "close_date": "2026-12-30",
        "allotment_date": "2026-12-31",
        "listing_date": "2027-01-04",
        "confirmed_dates": True,
        "sources_used": ["Cold-Start Seed"],
    },
    {
        "slug": "oswal-cables",
        "company": "Oswal Cables Limited",
        "segment": "MAINBOARD",
        "status": "OPEN",
        "price_low": 100.0,
        "price_high": 106.0,
        "lot_size": 141,
        "issue_size_cr": 435.0,
        "open_date": "2026-12-28",
        "close_date": "2026-12-30",
        "allotment_date": "2026-12-31",
        "listing_date": "2027-01-04",
        "confirmed_dates": True,
        "sources_used": ["Cold-Start Seed"],
    },
    {
        "slug": "shriram-food-industry",
        "company": "Shriram Food Industry Limited",
        "segment": "MAINBOARD",
        "status": "OPEN",
        "price_low": 52.0,
        "price_high": 57.0,
        "lot_size": 260,
        "issue_size_cr": 150.43,
        "open_date": "2026-12-28",
        "close_date": "2026-12-30",
        "allotment_date": "2026-12-31",
        "listing_date": "2027-01-04",
        "confirmed_dates": True,
        "sources_used": ["Cold-Start Seed"],
    },
]


@dataclass
class IpoRecord:
    slug: str
    company: str
    segment: str = "MAINBOARD"
    status: str = "UPCOMING"            # UPCOMING | OPEN | CLOSED | LISTED
    price_low: float = 0.0
    price_high: float = 0.0
    lot_size: int = 0
    issue_size_cr: float = 0.0
    fresh_issue_cr: float = 0.0
    ofs_cr: float = 0.0
    face_value: float = 10.0
    open_date: str = ""
    close_date: str = ""
    allotment_date: str = ""
    listing_date: str = ""
    confirmed_dates: bool = False
    awaiting_listing: bool = False
    days_since_listing: Optional[int] = None
    auto_remove_on_date: str = ""
    registrar: str = ""
    lead_managers: List[str] = field(default_factory=list)
    sector: str = "Indian Equity"

    eps_ttm: Optional[float] = None
    pe_pre_ipo: Optional[float] = None
    pe_post_ipo: Optional[float] = None
    peer_pe_median: Optional[float] = None
    roe_pct: Optional[float] = None
    roce_pct: Optional[float] = None
    debt_to_equity: Optional[float] = None
    revenue_latest_cr: Optional[float] = None
    ebitda_latest_cr: Optional[float] = None
    pat_latest_cr: Optional[float] = None
    pat_margin_pct: Optional[float] = None
    net_worth_cr: Optional[float] = None
    borrowings_cr: Optional[float] = None
    waca_inr: Optional[float] = None
    peers: List[Dict] = field(default_factory=list)

    lot_distribution: Dict = field(default_factory=dict)
    reservation_breakup: Dict = field(default_factory=dict)

    qib_x: float = 0.0
    hni_x: float = 0.0
    bhni_x: float = 0.0
    shni_x: float = 0.0
    retail_x: float = 0.0
    total_x: float = 0.0
    total_applications: int = 0
    subscription_updated_at_ist: str = ""
    subscription_source: str = ""
    qib_interest_cost_per_share: Dict[str, float] = field(default_factory=dict)

    # Verified multi-source Grey Market Premium (GMP) fields
    gmp_inr: Optional[float] = None
    gmp_pct: Optional[float] = None
    gmp_implied_price: Optional[float] = None
    gmp_source: str = ""
    gmp_updated_at_ist: str = ""
    gmp_source_count: int = 0
    gmp_fresh_source_count: int = 0
    gmp_min_inr: Optional[float] = None
    gmp_max_inr: Optional[float] = None
    gmp_spread_inr: float = 0.0
    gmp_trend_1d_inr: Optional[float] = None
    gmp_quotes: List[Dict[str, Any]] = field(default_factory=list)
    newest_gmp_inr: Optional[float] = None
    newest_gmp_pct: Optional[float] = None
    newest_gmp_implied_price: Optional[float] = None
    newest_gmp_source: str = ""
    newest_gmp_updated_at_ist: str = ""
    newest_gmp_timestamp_basis: str = ""
    newest_gmp_url: str = ""
    newest_gmp_vs_retail_pct: Optional[float] = None
    google_search_gmp_results: List[Dict[str, Any]] = field(default_factory=list)

    broker_apply: int = 0
    broker_neutral: int = 0
    broker_avoid: int = 0
    broker_reviews: List[Dict] = field(default_factory=list)
    strengths: List[str] = field(default_factory=list)
    risk_flags: List[str] = field(default_factory=list)
    headlines: List[str] = field(default_factory=list)
    sources_used: List[str] = field(default_factory=list)

    override_applied: bool = False
    override_revision: int = 0
    override_by: str = ""
    override_updated_at_ist: str = ""
    override_fields_used: List[str] = field(default_factory=list)

    day1_circuit_band_pct: float = 20.0
    macro_regime_adj_pct: float = 0.0
    quality_adj_pct: float = 0.0
    broker_adj_pct: float = 0.0
    demand_adj_pct: float = 0.0

    # Fundamental-only estimate (kept separate for transparency)
    fundamental_expected_listing_base: float = 0.0
    fundamental_gain_pct_base: float = 0.0
    gmp_weight_used: float = 0.0
    prediction_mode: str = "Fundamentals + Demand Only"

    # Best dynamic estimate (blends fundamentals + live demand + macro + verified live GMP)
    prediction_active: bool = True
    expected_listing_bear: float = 0.0
    expected_listing_base: float = 0.0
    expected_listing_bull: float = 0.0
    expected_gain_pct_base: float = 0.0
    expected_retail_lot_gain_inr: float = 0.0
    expected_shni_lot_gain_inr: float = 0.0

    # Change vs previous run
    prev_expected_listing_base: Optional[float] = None
    expected_listing_delta_inr: Optional[float] = None
    expected_listing_delta_pct: Optional[float] = None
    prediction_change_trend: str = "NEW"

    actual_listing_price: Optional[float] = None
    actual_listing_gain_pct: Optional[float] = None
    actual_listing_diff_inr: Optional[float] = None
    actual_listing_direction: str = ""
    actual_retail_lot_gain_inr: Optional[float] = None
    actual_shni_lot_gain_inr: Optional[float] = None
    actual_listing_summary: str = ""
    final_gmp_pct_before_listing: Optional[float] = None
    gmp_vs_actual_gap_pct: Optional[float] = None
    promoter_holding_pre_pct: Optional[float] = None
    data_last_updated_ist: str = ""
    detail_enriched: bool = False
    confidence_pct: float = 45.0
    pricing_basis: str = ""


def _clean_html(raw: str) -> str:
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", raw or "", flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = (
        txt.replace("&amp;", "&")
        .replace("&nbsp;", " ")
        .replace("\xa0", " ")
        .replace("&#8377;", "₹")
        .replace("&rsquo;", "'")
        .replace("&quot;", '"')
    )
    return re.sub(r"\s+", " ", txt).strip()


def _is_placeholder(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip().lower()
    if not s:
        return True
    return s in {"—", "–", "-", "n/a", "na", "nil", "none", "tba", "tbd", "unavailable", "not available", "coming soon"} or any(
        tok in s for tok in ("blank [", "not specified", "not explicitly", "not separately shown", "not in provided")
    )


def _parse_float(text: Any) -> Optional[float]:
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        v = float(text)
        return v if math.isfinite(v) else None
    s = str(text).replace("−", "-").replace("–", "-").strip()
    if _is_placeholder(s):
        return None
    m = re.search(r"[-+]?\s*\d[\d,]*(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", "").replace(" ", ""))
    except Exception:
        return None


def _parse_sub_x(text: Any) -> Optional[float]:
    """Parse subscription multiples like '29. 63 x Hot', '1.25x', '27.29 ×'."""
    if text is None:
        return None
    s = str(text).replace("\xa0", " ").replace("×", "x")
    if _is_placeholder(s):
        return None
    # Handle split decimal like '29. 63 x'
    s = re.sub(r"(\d+)\s*\.\s*(\d+)", r"\1.\2", s)
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*x?\b", s, flags=re.IGNORECASE)
    if not m:
        return None
    try:
        v = float(m.group(1).replace(",", ""))
        return round(v, 4) if 0.0 <= v <= 5000.0 else None
    except Exception:
        return None


def _parse_price_band(text: str) -> Tuple[float, float]:
    """Parse price band like '₹252–265', '₹77 - ₹81', '₹84', '142'."""
    if not text or _is_placeholder(text):
        return 0.0, 0.0
    s = str(text).replace("–", "-").replace("—", "-").replace(",", "")
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", s)]
    nums = [n for n in nums if 1.0 <= n <= 50000.0]
    if not nums:
        return 0.0, 0.0
    if len(nums) == 1:
        return nums[0], nums[0]
    lo, hi = min(nums[0], nums[1]), max(nums[0], nums[1])
    if hi > lo * 3.0:  # Guard against stray trailing numbers
        return lo, lo
    return lo, hi


def _parse_amount_cr(text: Any) -> Optional[float]:
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip()
    if _is_placeholder(s):
        return None
    m_cr = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore)\b", s, flags=re.IGNORECASE)
    if m_cr:
        return round(float(m_cr.group(1).replace(",", "")), 2)
    m_mn = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)\s*(?:mn|million)\b", s, flags=re.IGNORECASE)
    if m_mn:
        return round(float(m_mn.group(1).replace(",", "")) / 10.0, 2)
    return _parse_float(s)


def _parse_gmp_cell(text: str) -> Tuple[Optional[float], Optional[float]]:
    """Strictly parse a dedicated GMP table cell like '+₹14.25 +5.4%', '₹47.5 + 58.6 %', '+61.7% +₹50', '₹0 0.0%'."""
    if not text or _is_placeholder(text):
        return None, None
    s = str(text).replace("\xa0", " ").replace("−", "-").replace("–", "-").strip()
    if any(tok in s.lower() for tok in ("unavailable", "not available", "n/a", "tba", "tbd", "no gmp")):
        return None, None
    if s in {"-", "—", ""}:
        return None, None

    gmp_pct: Optional[float] = None
    gmp_inr: Optional[float] = None

    # Extract percentage first and strip it so we don't confuse it with INR
    m_pct = re.search(r"([+-]?\s*\d+(?:\.\d+)?)\s*%", s)
    s_no_pct = s
    if m_pct:
        pv = _parse_float(m_pct.group(1))
        if pv is not None and -90.0 <= pv <= 400.0:
            gmp_pct = round(pv, 2)
        s_no_pct = s[:m_pct.start()] + " " + s[m_pct.end():]

    # Prefer rupee-marked number in remainder
    m_rs = re.search(r"([+-]?)\s*(?:₹|rs\.?|inr)\s*([+-]?\s*\d[\d,]*(?:\.\d+)?)", s_no_pct, flags=re.IGNORECASE)
    if m_rs:
        sign = "-" if ("-" in m_rs.group(1) or "-" in m_rs.group(2)) else ""
        num = m_rs.group(2).replace(",", "").replace(" ", "").lstrip("+-")
        try:
            gmp_inr = round(float(f"{sign}{num}"), 2)
        except Exception:
            gmp_inr = None
    else:
        # Plain signed/unsigned number in a dedicated GMP cell
        m_plain = re.search(r"([+-]?\s*\d[\d,]*(?:\.\d+)?)", s_no_pct)
        if m_plain:
            val = _parse_float(m_plain.group(1))
            if val is not None and -3000.0 <= val <= 5000.0:
                gmp_inr = round(val, 2)

    if gmp_inr is None and gmp_pct is None:
        return None, None
    return gmp_inr, gmp_pct


def _is_iso_date(s: str) -> bool:
    return bool(s and re.match(r"^\d{4}-\d{2}-\d{2}$", s))


def _clean_company_display_name(raw: str) -> str:
    """Strip table badges, exchange suffixes, and duplicate 'Limited' from a scraped company cell."""
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", str(raw)).strip()
    # Remove anything after bullet / pipe / L@... / email protection
    s = re.split(r"\s*(?:\||•|·|\[email|\bL@\d)", s, maxsplit=1)[0].strip()
    # Remove trailing "28 - 30 Dec 2026" or "28 Dec" snippets embedded in card cells
    s = re.sub(r"\s+\d{1,2}\s*[-–]\s*\d{1,2}\s+[A-Za-z]{3,9}(?:\s+\d{4})?.*$", "", s)
    s = re.sub(r"\s+TBA\s*$", "", s, flags=re.IGNORECASE)
    # Remove trailing "Logo" repeated prefix like "Transline Technologies Logo Transline Technologies"
    m_dup = re.match(r"^(.+?)\s+Logo\s+(.+)$", s, flags=re.IGNORECASE)
    if m_dup:
        s = m_dup.group(2).strip()
    # Remove uppercase ticker suffix only when preceded by Mainboard/SME
    s = re.sub(r"\s+(?:Mainboard|SME|NSE\s+Emerge|BSE\s+SME|NSE\s+SME|BSE\s*&\s*NSE|NSE\s*&\s*BSE|NSE|BSE|InvIT)\s+[A-Z0-9]{2,15}\s*$", "", s)
    # Iteratively strip trailing status/board badges
    badge_pat = re.compile(
        r"\s+(?:IPO|Mainboard|SME|MB|NSE\s+Emerge|BSE\s+SME|NSE\s+SME|BSE\s*&\s*NSE|NSE\s*&\s*BSE|"
        r"NSE|BSE|InvIT|Live|Ongoing|Open|Closed|Closing\s+Today|Upcoming|Listed|Allotted|CT|O|C|U|L)\s*$",
        flags=re.IGNORECASE,
    )
    for _ in range(5):
        new_s = badge_pat.sub("", s).strip()
        # Handle glued single-letter status like "IPOO", "IPOC", "SMEO", "SMEC", "SMECAllotted"
        new_s = re.sub(r"\b(IPO|SME)(?:O|C|U|L|CT)(?:Allotted)?$", "", new_s).strip()
        new_s = re.sub(r"\b(?:Allotted|Ongoing|Live|Open|Closed|Upcoming)$", "", new_s, flags=re.IGNORECASE).strip()
        if new_s == s:
            break
        s = new_s
    # Remove stray "Ltd Limited" / duplicate "Limited"
    s = re.sub(r"\b(?:Ltd\.?|Limited)\s+(?:Ltd\.?|Limited)\b", "Limited", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" -·|,.")
    return s


def _slugify(name: str) -> str:
    cleaned = _clean_company_display_name(name).lower()
    cleaned = re.sub(r"\b(ipo|ltd\.?|limited|invit|trust)\b", " ", cleaned)
    return re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")


def _canonical_slug(slug: str, company: str = "") -> str:
    base = _slugify(company or slug)
    if not base:
        base = re.sub(r"[^a-z0-9]+", "-", (slug or "").lower()).strip("-")
    # Normalize well-known spacing variants so ecofuel == eco-fuel
    compact = re.sub(r"-+", "-", base).strip("-")
    if compact.endswith("-limited") and len(compact) > 12:
        compact = compact[:-8]
    return compact


def _norm_tokens(name: str) -> List[str]:
    s = _clean_company_display_name(name).lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    toks = [t for t in re.findall(r"[a-z0-9]+", s) if t not in GENERIC_NAME_TOKENS and len(t) >= 2]
    return toks


def _compact_match_key(name: str) -> str:
    """Space-stripped alphanumeric stem so 'Eco Fuel Systems' == 'Ecofuel Systems'."""
    toks = _norm_tokens(name)
    return "".join(toks)


def _names_match(name_a: str, name_b: str) -> bool:
    if not name_a or not name_b:
        return False
    ck_a = _compact_match_key(name_a)
    ck_b = _compact_match_key(name_b)
    if not ck_a or not ck_b:
        return False
    if ck_a == ck_b:
        return True
    # Allow prefix/substring match only when the shorter distinctive key is >= 7 chars
    shorter, longer = (ck_a, ck_b) if len(ck_a) <= len(ck_b) else (ck_b, ck_a)
    if len(shorter) >= 7 and longer.startswith(shorter):
        return True
    # Token overlap (all distinctive tokens of shorter name contained in longer)
    ta = set(_norm_tokens(name_a))
    tb = set(_norm_tokens(name_b))
    if not ta or not tb:
        return False
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(small) >= 2 and small.issubset(big):
        return True
    if len(small) == 1 and next(iter(small)) in big and len(next(iter(small))) >= 6:
        return True
    return False


def _is_valid_company_name(name: str) -> bool:
    s = _clean_company_display_name(name)
    if not s or len(s) < 3 or len(s) > 70:
        return False
    toks = _norm_tokens(s)
    if not toks:
        return False
    if len(toks) > 6:  # Likely a headline sentence, not a company name
        return False
    first_tok = toks[0]
    if first_tok in INVALID_COMPANY_TOKENS and len(toks) <= 2:
        return False
    bad_phrases = ("set to launch", "smaller issues", "changing indian", "sebi restricts", "maker ", "how to ")
    low = s.lower()
    if any(p in low for p in bad_phrases):
        return False
    return True


def _pct_delta(target: Optional[float], anchor: float) -> Optional[float]:
    if target is None or anchor <= 0:
        return None
    return round(((float(target) - anchor) / anchor) * 100.0, 2)


def _infer_year_for_month(month: int, ref_date: dt.date) -> int:
    """Handle Dec -> Jan and Jan -> Dec rollover cleanly."""
    if ref_date.month >= 11 and month <= 2:
        return ref_date.year + 1
    if ref_date.month <= 2 and month >= 11:
        return ref_date.year - 1
    return ref_date.year


def _parse_date_iso(text: str, ref_year: int, ref_date: Optional[dt.date] = None) -> str:
    if not text or _is_placeholder(text):
        return ""
    s = _clean_html(str(text))
    s = re.sub(r"^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s*", "", s, flags=re.IGNORECASE)
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%d %b, %Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except Exception:
            pass
    # Handle "28-Dec" or "4 Jan" or "28 Dec 2026"
    m = re.search(r"\b(\d{1,2})[-\s]+([A-Za-z]{3,9})(?:\s*,?\s*(20\d{2}))?\b", s)
    if m:
        day = int(m.group(1))
        mon_key = m.group(2)[:3].lower()
        mon = MONTH_MAP.get(mon_key)
        if mon:
            yr = int(m.group(3)) if m.group(3) else (_infer_year_for_month(mon, ref_date) if ref_date else ref_year)
            try:
                return dt.date(yr, mon, day).strftime("%Y-%m-%d")
            except Exception:
                pass
    # Handle "Dec 28" / "Jan 4"
    m2 = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2})(?:\s*,?\s*(20\d{2}))?\b", s)
    if m2:
        mon = MONTH_MAP.get(m2.group(1)[:3].lower())
        day = int(m2.group(2))
        if mon:
            yr = int(m2.group(3)) if m2.group(3) else (_infer_year_for_month(mon, ref_date) if ref_date else ref_year)
            try:
                return dt.date(yr, mon, day).strftime("%Y-%m-%d")
            except Exception:
                pass
    return ""


def _parse_date_range(text: str, ref_date: dt.date) -> Tuple[str, str]:
    """Parse '28 Dec → 30 Dec 2026', '28–30 Dec', '28 Dec - 30 Dec', '28 Dec – 02 Jan'."""
    if not text or _is_placeholder(text):
        return "", ""
    s = str(text).replace("→", " - ").replace("–", " - ").replace("—", " - ")
    s = re.split(r"\b(?:Lists|Bidding\s+closed|Allotment)\b", s, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    # Explicit year anywhere at end
    m_yr = re.search(r"\b(20\d{2})\b", s)
    explicit_yr = int(m_yr.group(1)) if m_yr else None

    # Pattern: "28 - 30 Dec 2026"
    m_same_mon = re.search(r"(\d{1,2})\s*-\s*(\d{1,2})\s+([A-Za-z]{3,9})(?:\s+(20\d{2}))?", s)
    if m_same_mon:
        d1, d2 = int(m_same_mon.group(1)), int(m_same_mon.group(2))
        mon = MONTH_MAP.get(m_same_mon.group(3)[:3].lower())
        if mon:
            yr = int(m_same_mon.group(4)) if m_same_mon.group(4) else (explicit_yr or _infer_year_for_month(mon, ref_date))
            try:
                return dt.date(yr, mon, d1).strftime("%Y-%m-%d"), dt.date(yr, mon, d2).strftime("%Y-%m-%d")
            except Exception:
                pass

    # Pattern: "28 Dec - 30 Dec [2026]" or "28 Dec - 2 Jan"
    parts = [p.strip() for p in re.split(r"\s*-\s*", s) if p.strip()]
    if len(parts) >= 2:
        d_start = _parse_date_iso(parts[0], explicit_yr or ref_date.year, ref_date=ref_date)
        d_end = _parse_date_iso(parts[1], explicit_yr or ref_date.year, ref_date=ref_date)
        return d_start, d_end
    d_one = _parse_date_iso(s, explicit_yr or ref_date.year, ref_date=ref_date)
    return d_one, ""


def _parse_source_timestamp_ist(text: str, now_ist: dt.datetime) -> Tuple[str, bool]:
    """Parse real IST timestamp from a tracker page. Returns (formatted_ist_str, is_real_source_ts)."""
    if not text:
        return "", False
    s = re.sub(r"\s+", " ", str(text)).strip()

    def _accept(dt_obj: dt.datetime) -> Optional[str]:
        aware = dt_obj.replace(tzinfo=IST) if dt_obj.tzinfo is None else dt_obj.astimezone(IST)
        # Reject timestamps clearly in the future (e.g., double-offset IST bugs like +11:00)
        if aware > now_ist + dt.timedelta(minutes=30):
            return None
        # Reject wildly stale years
        if aware.year < now_ist.year - 1:
            return None
        return aware.strftime("%Y-%m-%d %H:%M IST")

    # 1. "28 December 2026, 3:17 PM IST" or "28 Dec 2026, 02:51 PM IST"
    m1 = re.search(
        r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(20\d{2})[,|\s]+(\d{1,2}:\d{2})(?::\d{2})?\s*(AM|PM)?",
        s, flags=re.IGNORECASE,
    )
    if m1:
        mon = MONTH_MAP.get(m1.group(2)[:3].lower())
        if mon:
            ampm = (m1.group(5) or "").upper()
            t_str = f"{m1.group(4)} {ampm}".strip()
            for fmt in ("%H:%M", "%I:%M %p"):
                try:
                    tm = dt.datetime.strptime(t_str, fmt).time()
                    cand = _accept(dt.datetime(int(m1.group(3)), mon, int(m1.group(1)), tm.hour, tm.minute))
                    if cand:
                        return cand, True
                except Exception:
                    pass

    # 2. "3:28:02 pm Mon, 28 Dec 2026"
    m2 = re.search(
        r"(\d{1,2}:\d{2})(?::\d{2})?\s*(AM|PM)[^0-9]{0,12}(\d{1,2})\s+([A-Za-z]{3,9})\s+(20\d{2})",
        s, flags=re.IGNORECASE,
    )
    if m2:
        mon = MONTH_MAP.get(m2.group(4)[:3].lower())
        if mon:
            try:
                tm = dt.datetime.strptime(f"{m2.group(1)} {m2.group(2).upper()}", "%I:%M %p").time()
                cand = _accept(dt.datetime(int(m2.group(5)), mon, int(m2.group(3)), tm.hour, tm.minute))
                if cand:
                    return cand, True
            except Exception:
                pass

    # 3. "12/28/2026 3:28:01 PM" (MM/DD/YYYY from IPO360)
    m3 = re.search(r"(\d{1,2})/(\d{1,2})/(20\d{2})\s+(\d{1,2}:\d{2})(?::\d{2})?\s*(AM|PM)", s, flags=re.IGNORECASE)
    if m3:
        try:
            tm = dt.datetime.strptime(f"{m3.group(4)} {m3.group(5).upper()}", "%I:%M %p").time()
            cand = _accept(dt.datetime(int(m3.group(3)), int(m3.group(1)), int(m3.group(2)), tm.hour, tm.minute))
            if cand:
                return cand, True
        except Exception:
            pass

    # 4. "28-Dec 14:02" or "28 Dec, 1:25 pm"
    m4 = re.search(r"(\d{1,2})[-\s]+([A-Za-z]{3,9})[,|\s]+(\d{1,2}:\d{2})(?::\d{2})?\s*(AM|PM)?", s, flags=re.IGNORECASE)
    if m4:
        mon = MONTH_MAP.get(m4.group(2)[:3].lower())
        if mon:
            yr = _infer_year_for_month(mon, now_ist.date())
            t_str = f"{m4.group(3)} {(m4.group(4) or '').upper()}".strip()
            for fmt in ("%I:%M %p", "%H:%M"):
                try:
                    tm = dt.datetime.strptime(t_str, fmt).time()
                    cand = _accept(dt.datetime(yr, mon, int(m4.group(1)), tm.hour, tm.minute))
                    if cand:
                        return cand, True
                except Exception:
                    pass

    # 5. Same-day time like "03:29 PM IST" or "at 12:10 pm"
    m5 = re.search(r"\b(\d{1,2}:\d{2})\s*(AM|PM)\b", s, flags=re.IGNORECASE)
    if m5:
        try:
            tm = dt.datetime.strptime(f"{m5.group(1)} {m5.group(2).upper()}", "%I:%M %p").time()
            cand = _accept(dt.datetime.combine(now_ist.date(), tm))
            if cand:
                return cand, True
        except Exception:
            pass

    # 6. Date only like "28 Dec 2026"
    d_only = _parse_date_iso(s, now_ist.year, ref_date=now_ist.date())
    if d_only:
        return d_only, True
    return "", False


def _parse_ist_timestamp(ts_str: str) -> float:
    """Parse an IST/HTTP timestamp string to epoch seconds for newest-GMP selection."""
    if not ts_str:
        return 0.0
    s = str(ts_str).strip()
    s_clean = re.sub(r"\s+IST$", "", s, flags=re.IGNORECASE).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s_clean, fmt).replace(tzinfo=IST).timestamp()
        except Exception:
            pass
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except Exception:
        return 0.0


def _age_hours_ist(ts_str: str, now_ist: dt.datetime) -> Optional[float]:
    epoch = _parse_ist_timestamp(ts_str)
    if epoch <= 0:
        return None
    return round(max(0.0, (now_ist.timestamp() - epoch) / 3600.0), 2)


def _infer_status(
    open_iso: str,
    close_iso: str,
    listing_iso: str,
    today_iso: str,
    raw_status: str = "",
    has_listing_price: bool = False,
) -> str:
    rs = (raw_status or "").upper()
    if has_listing_price and (not _is_iso_date(listing_iso) or today_iso >= listing_iso):
        return "LISTED"
    if _is_iso_date(listing_iso) and today_iso >= listing_iso:
        return "LISTED"
    if "LISTED" in rs and (not _is_iso_date(listing_iso) or today_iso >= listing_iso):
        return "LISTED"
    if _is_iso_date(open_iso) and _is_iso_date(close_iso):
        if today_iso < open_iso:
            return "UPCOMING"
        if open_iso <= today_iso <= close_iso:
            return "OPEN"
        return "CLOSED"
    if _is_iso_date(close_iso) and today_iso > close_iso:
        return "CLOSED"
    if _is_iso_date(open_iso) and today_iso < open_iso:
        return "UPCOMING"
    if any(k in rs for k in ("OPEN", "LIVE", "ONGOING")):
        return "OPEN"
    if "CLOSE" in rs or "ALLOT" in rs:
        return "CLOSED"
    return "UPCOMING"


def _add_source(rec: IpoRecord, source: str) -> None:
    if source and source not in rec.sources_used:
        rec.sources_used.append(source)


def _find_matching_key(records: Dict[str, IpoRecord], company: str) -> Optional[str]:
    slug = _canonical_slug("", company)
    if slug in records:
        return slug
    for k, existing in records.items():
        if _names_match(existing.company, company) or _names_match(k.replace("-", " "), company):
            return k
    return None


def _upsert_record(records: Dict[str, IpoRecord], incoming: IpoRecord, seen_keys: Optional[set] = None) -> str:
    """Merge incoming structured IPO data into records using fuzzy/canonical matching."""
    match_key = _find_matching_key(records, incoming.company)
    if match_key is None:
        key = _canonical_slug(incoming.slug, incoming.company)
        incoming.slug = key
        records[key] = incoming
        if seen_keys is not None:
            seen_keys.add(key)
        return key

    target = records[match_key]
    status_rank = {"UPCOMING": 0, "OPEN": 1, "CLOSED": 2, "LISTED": 3}

    # Prefer cleaner/fuller company name (e.g., 'Conceptia Technologies Limited' over 'Conceptia')
    if len(incoming.company) > len(target.company) and "limited" in incoming.company.lower() and _is_valid_company_name(incoming.company):
        target.company = incoming.company

    if incoming.segment == "SME" and target.segment != "SME":
        target.segment = "SME"

    if status_rank.get(incoming.status, 0) > status_rank.get(target.status, 0):
        target.status = incoming.status

    target_is_seed = any("seed" in s.lower() for s in target.sources_used)
    incoming_is_live = any(
        k in s for s in incoming.sources_used
        for k in ("InvestorGain", "IPO Master", "Alphave", "IPOwiz", "NSE ")
    )
    if target_is_seed and incoming_is_live:
        target.sources_used = [s for s in target.sources_used if "seed" not in s.lower()]

    for f_name in ("open_date", "close_date", "allotment_date", "listing_date", "registrar"):
        inc_v = getattr(incoming, f_name)
        cur_v = getattr(target, f_name)
        if _is_iso_date(inc_v) if "date" in f_name else bool(inc_v):
            if not cur_v or (target_is_seed and incoming_is_live and "date" in f_name):
                setattr(target, f_name, inc_v)
            # Prefer future/valid listing_date over erroneous past-year seed date
            elif f_name == "listing_date" and _is_iso_date(target.close_date) and inc_v >= target.close_date and cur_v < target.close_date:
                setattr(target, f_name, inc_v)

    # Preserve full price band (e.g., 77-81) when an earlier source only reported cap price (81-81)
    if (
        incoming.price_low > 0
        and incoming.price_high > incoming.price_low
        and (target.price_high == 0 or abs(incoming.price_high - target.price_high) <= 1.0)
        and (target.price_low == 0 or target.price_low >= target.price_high)
    ):
        target.price_low = incoming.price_low
        target.price_high = incoming.price_high

    for num_f in ("price_low", "price_high", "lot_size", "issue_size_cr", "fresh_issue_cr", "ofs_cr"):
        inc_v = getattr(incoming, num_f)
        cur_v = getattr(target, num_f)
        if inc_v and cur_v == 0:
            setattr(target, num_f, inc_v)
        elif num_f == "issue_size_cr" and inc_v >= 5.0 and 0 < cur_v < 5.0:
            setattr(target, num_f, inc_v)

    # For subscription, prefer fresher timestamped category breakdown, else max valid value
    inc_sub_ts = _parse_ist_timestamp(incoming.subscription_updated_at_ist)
    cur_sub_ts = _parse_ist_timestamp(target.subscription_updated_at_ist)
    if incoming.total_x > 0 and incoming.total_x < 5000:
        if (inc_sub_ts > cur_sub_ts and inc_sub_ts > 0) or target.total_x == 0 or (incoming.qib_x > 0 and target.qib_x == 0):
            for sf in ("qib_x", "hni_x", "bhni_x", "shni_x", "retail_x", "total_x"):
                iv = getattr(incoming, sf)
                if iv and 0 < iv < 5000:
                    setattr(target, sf, max(getattr(target, sf), iv) if target.status == "CLOSED" else iv)
            if incoming.subscription_updated_at_ist:
                target.subscription_updated_at_ist = incoming.subscription_updated_at_ist
            if incoming.subscription_source:
                target.subscription_source = incoming.subscription_source
        else:
            for sf in ("qib_x", "hni_x", "bhni_x", "shni_x", "retail_x", "total_x"):
                iv = getattr(incoming, sf)
                if iv and 0 < iv < 5000:
                    setattr(target, sf, max(getattr(target, sf), iv))

    for opt_f in (
        "eps_ttm", "pe_pre_ipo", "pe_post_ipo", "peer_pe_median", "roe_pct", "roce_pct",
        "debt_to_equity", "revenue_latest_cr", "pat_latest_cr", "pat_margin_pct",
        "actual_listing_price", "final_gmp_pct_before_listing",
    ):
        inc_v = getattr(incoming, opt_f)
        if inc_v is not None and getattr(target, opt_f) is None:
            setattr(target, opt_f, inc_v)

    if incoming.confirmed_dates:
        target.confirmed_dates = True
    for s in incoming.sources_used:
        _add_source(target, s)
    if seen_keys is not None:
        seen_keys.add(match_key)
    return match_key


def _parse_table_with_headers(table_tag) -> Tuple[List[str], List[List[Tuple[str, str]]]]:
    """Return normalized header list and rows of (cell_text, first_href) tuples."""
    rows_out: List[List[Tuple[str, str]]] = []
    headers: List[str] = []
    thead = table_tag.find("thead")
    if thead:
        hdr_tr = thead.find("tr")
        if hdr_tr:
            headers = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)).lower() for c in hdr_tr.find_all(["th", "td"])]
    all_trs = table_tag.find_all("tr")
    start_idx = 0
    if not headers and all_trs:
        headers = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)).lower() for c in all_trs[0].find_all(["th", "td"])]
        start_idx = 1
    for tr in all_trs[start_idx:]:
        if thead and tr.find_parent("thead"):
            continue
        cells = tr.find_all(["td", "th"])
        if not cells:
            continue
        # Skip repeated header rows inside tbody
        row_texts = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in cells]
        if headers and row_texts[0].lower().startswith(("name", "company", "ipo")) and len(row_texts) >= 3:
            low_set = {t.lower() for t in row_texts}
            if len(low_set & {"price", "price (₹)", "gmp", "sub", "dates", "rating"}) >= 2:
                continue
        row_pairs: List[Tuple[str, str]] = []
        for c in cells:
            txt = re.sub(r"\s+", " ", c.get_text(" ", strip=True))
            a = c.find("a", href=True)
            href = str(a["href"]).strip() if a else ""
            row_pairs.append((txt, href))
        rows_out.append(row_pairs)
    return headers, rows_out


def _find_col(headers: List[str], keywords: Tuple[str, ...], exclude: Tuple[str, ...] = ()) -> Optional[int]:
    for idx, h in enumerate(headers):
        if any(ex in h for ex in exclude):
            continue
        if any(kw in h for kw in keywords):
            return idx
    return None


def _abs_url(base: str, href: str) -> str:
    if not href:
        return base
    if href.startswith("http"):
        return href
    return urllib.parse.urljoin(base, href)


def _health_entry(url: str, status: str = "ok", rows_parsed: int = 0, quotes_accepted: int = 0,
                  quotes_rejected: int = 0, source_ts: str = "", note: str = "") -> Dict[str, Any]:
    return {
        "url": url,
        "status": status,
        "rows_parsed": rows_parsed,
        "quotes_accepted": quotes_accepted,
        "quotes_rejected": quotes_rejected,
        "source_updated_at_ist": source_ts,
        "note": note,
    }


# ---------------------------------------------------------------------------
# Live structured collectors (metadata, subscription, recent listings, & GMP)
# ---------------------------------------------------------------------------

def _fetch_investorgain_live(today: dt.date, now_ist: dt.datetime) -> Tuple[List[IpoRecord], Dict[str, Any]]:
    """Authoritative IPO lifecycle/dates/size/lot/status from InvestorGain (NO GMP — discontinued per SEBI)."""
    url = "https://www.investorgain.com/report/ipo-live/331/"
    records: List[IpoRecord] = []
    resp = _safe_get(url, timeout=10, referer="https://www.investorgain.com/")
    if resp is None:
        return records, _health_entry(url, status="blocked_or_error", note="Metadata source unreachable")
    today_iso = today.strftime("%Y-%m-%d")
    try:
        soup = _make_soup(resp.text)
        table = soup.find("table")
        if not table:
            return records, _health_entry(url, status="schema_changed", note="No table found")
        headers, rows = _parse_table_with_headers(table)
        c_name = _find_col(headers, ("name", "company"))
        c_sub = _find_col(headers, ("sub",))
        c_px = _find_col(headers, ("price",))
        c_size = _find_col(headers, ("ipo size", "size"))
        c_lot = _find_col(headers, ("lot",))
        c_open = _find_col(headers, ("open",))
        c_close = _find_col(headers, ("close",))
        c_boa = _find_col(headers, ("boa", "allot"))
        c_list = _find_col(headers, ("listing",))
        c_upd = _find_col(headers, ("updated",))
        if c_name is None or c_open is None or c_close is None:
            return records, _health_entry(url, status="schema_changed", note=f"Unexpected headers: {headers[:8]}")

        for row in rows:
            if len(row) <= max(c_name, c_open, c_close):
                continue
            raw_name = row[c_name][0]
            if not raw_name:
                continue
            # Detect status badge directly from InvestorGain row text
            raw_status = ""
            if "email" in raw_name.lower() or "l@" in raw_name.lower() or re.search(r"\bL\s*\(", raw_name):
                raw_status = "LISTED"
            elif re.search(r"\bSME\s*C\b|\bIPO\s*C\b|Allotted", raw_name):
                raw_status = "CLOSED"
            elif re.search(r"\bSME\s*O\b|\bIPO\s*O\b", raw_name):
                raw_status = "OPEN"
            elif re.search(r"\bSME\s*U\b|\bIPO\s*U\b", raw_name):
                raw_status = "UPCOMING"
            seg = "SME" if "SME" in raw_name.upper() else "MAINBOARD"
            name = _clean_company_display_name(raw_name)
            if not _is_valid_company_name(name):
                continue
            open_dt = _parse_date_iso(row[c_open][0], today.year, ref_date=today)
            close_dt = _parse_date_iso(row[c_close][0], today.year, ref_date=today)
            boa_dt = _parse_date_iso(row[c_boa][0], today.year, ref_date=today) if c_boa is not None and len(row) > c_boa else ""
            list_dt = _parse_date_iso(row[c_list][0], today.year, ref_date=today) if c_list is not None and len(row) > c_list else ""
            p_lo, p_hi = _parse_price_band(row[c_px][0]) if c_px is not None and len(row) > c_px else (0.0, 0.0)
            size_cr = _parse_amount_cr(row[c_size][0]) if c_size is not None and len(row) > c_size else None
            lot_v = int(_parse_float(row[c_lot][0]) or 0) if c_lot is not None and len(row) > c_lot else 0
            sub_v = _parse_sub_x(row[c_sub][0]) if c_sub is not None and len(row) > c_sub else None
            upd_ts, _ = _parse_source_timestamp_ist(row[c_upd][0], now_ist) if c_upd is not None and len(row) > c_upd else ("", False)
            status = _infer_status(open_dt, close_dt, list_dt, today_iso, raw_status=raw_status)
            rec = IpoRecord(
                slug=_canonical_slug("", name),
                company=name,
                segment=seg,
                status=status,
                price_low=p_lo,
                price_high=p_hi,
                lot_size=lot_v if 1 <= lot_v <= 50000 else 0,
                issue_size_cr=size_cr if (size_cr and size_cr < 100000) else 0.0,
                open_date=open_dt,
                close_date=close_dt,
                allotment_date=boa_dt,
                listing_date=list_dt,
                confirmed_dates=_is_iso_date(open_dt),
                total_x=sub_v or 0.0,
                subscription_updated_at_ist=upd_ts,
                subscription_source="InvestorGain Live" if sub_v else "",
            )
            _add_source(rec, "InvestorGain IPO Live")
            records.append(rec)
        return records, _health_entry(url, status="ok", rows_parsed=len(records), note="Metadata/lifecycle only (GMP discontinued per SEBI)")
    except Exception as exc:
        return records, _health_entry(url, status="error", note=str(exc)[:120])


def _fetch_ipomaster(today: dt.date, now_ist: dt.datetime) -> Tuple[List[IpoRecord], List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch GMP, category-wise subscription, and recent actual listings from IPO Master."""
    base = "https://ipomaster.net/"
    gmp_url = "https://ipomaster.net/ipo-gmp"
    sub_url = "https://ipomaster.net/ipo-subscription"
    records: List[IpoRecord] = []
    gmp_quotes: List[Dict[str, Any]] = []
    today_iso = today.strftime("%Y-%m-%d")
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M IST")
    home_ts = ""
    home_is_real = False

    sess = requests.Session()
    home_resp = _safe_get(base, timeout=10, referer=base, session=sess)
    if home_resp is not None:
        soup_h = _make_soup(home_resp.text)
        txt_h = soup_h.get_text(" ", strip=True)
        m_ts = re.search(r"Updated\s+(\d{1,2}:\d{2}\s*(?:AM|PM)\s*IST)", txt_h, flags=re.IGNORECASE)
        if m_ts:
            home_ts, home_is_real = _parse_source_timestamp_ist(m_ts.group(1), now_ist)
        # Recent actual listings table (IPO | Listed | Issue → listing | Final GMP | Listing gain | vs GMP)
        for tbl in soup_h.find_all("table"):
            hdrs, rows = _parse_table_with_headers(tbl)
            c_ipo = _find_col(hdrs, ("ipo", "company"))
            c_listed = _find_col(hdrs, ("listed",))
            c_flow = _find_col(hdrs, ("issue", "→"))
            c_fgmp = _find_col(hdrs, ("final gmp",))
            c_dates = _find_col(hdrs, ("dates",))
            c_band = _find_col(hdrs, ("price band",))
            c_lot = _find_col(hdrs, ("lot",))
            c_status = _find_col(hdrs, ("status",))

            if c_ipo is not None and c_listed is not None and c_flow is not None:
                for row in rows:
                    if len(row) <= max(c_ipo, c_listed, c_flow):
                        continue
                    raw_nm = row[c_ipo][0]
                    seg = "SME" if re.search(r"\bSME\b", raw_nm) else "MAINBOARD"
                    nm = _clean_company_display_name(raw_nm)
                    if not _is_valid_company_name(nm):
                        continue
                    list_dt = _parse_date_iso(row[c_listed][0], today.year, ref_date=today)
                    nums = [float(x.replace(",", "")) for x in re.findall(r"₹\s*([\d,]+(?:\.\d+)?)", row[c_flow][0])]
                    issue_px = nums[0] if len(nums) >= 1 else 0.0
                    act_px = nums[1] if len(nums) >= 2 else None
                    fgmp_pct = _parse_float(row[c_fgmp][0]) if c_fgmp is not None and len(row) > c_fgmp else None
                    rec = IpoRecord(
                        slug=_canonical_slug("", nm),
                        company=nm,
                        segment=seg,
                        status="LISTED",
                        price_low=issue_px,
                        price_high=issue_px,
                        listing_date=list_dt,
                        confirmed_dates=_is_iso_date(list_dt),
                        actual_listing_price=act_px,
                        final_gmp_pct_before_listing=fgmp_pct,
                    )
                    _add_source(rec, "IPO Master Listed")
                    records.append(rec)
            elif c_ipo is not None and c_dates is not None and c_band is not None and c_status is not None:
                for row in rows:
                    if len(row) <= max(c_ipo, c_dates, c_band, c_status):
                        continue
                    raw_nm = row[c_ipo][0]
                    nm = _clean_company_display_name(raw_nm)
                    if not _is_valid_company_name(nm):
                        continue
                    seg = "SME" if ("NSE" in raw_nm and "BSE" not in raw_nm) or ("BSE" in raw_nm and "NSE" not in raw_nm) else "MAINBOARD"
                    o_dt, c_dt = _parse_date_range(row[c_dates][0], today)
                    p_lo, p_hi = _parse_price_band(row[c_band][0])
                    lot_v = int(_parse_float(row[c_lot][0]) or 0) if c_lot is not None and len(row) > c_lot else 0
                    st = _infer_status(o_dt, c_dt, "", today_iso, raw_status=row[c_status][0])
                    rec = IpoRecord(
                        slug=_canonical_slug("", nm),
                        company=nm,
                        segment=seg,
                        status=st,
                        price_low=p_lo,
                        price_high=p_hi,
                        lot_size=lot_v if 1 <= lot_v <= 50000 else 0,
                        open_date=o_dt,
                        close_date=c_dt,
                        confirmed_dates=_is_iso_date(o_dt),
                    )
                    _add_source(rec, "IPO Master")
                    records.append(rec)

    # Dedicated GMP table
    gmp_resp = _safe_get(gmp_url, timeout=10, referer=base, session=sess)
    if gmp_resp is None:
        return records, gmp_quotes, _health_entry(gmp_url, status="blocked_or_error", note="GMP page unreachable")

    soup_g = _make_soup(gmp_resp.text)
    tbl_g = soup_g.find("table")
    if not tbl_g:
        return records, gmp_quotes, _health_entry(gmp_url, status="schema_changed", note="No GMP table found")
    hdrs, rows = _parse_table_with_headers(tbl_g)
    c_ipo = _find_col(hdrs, ("ipo", "company"))
    c_gmp = _find_col(hdrs, ("gmp",), exclude=("%", "est"))
    c_gmpp = _find_col(hdrs, ("gmp %",))
    c_sub = _find_col(hdrs, ("sub",))
    c_px = _find_col(hdrs, ("price",))
    c_sz = _find_col(hdrs, ("issue size", "offer size", "ipo size", "size"), exclude=("lot",))
    c_dt = _find_col(hdrs, ("date",))
    if c_ipo is None or c_gmp is None:
        return records, gmp_quotes, _health_entry(gmp_url, status="schema_changed", note=f"Unexpected headers: {hdrs}")

    for row in rows:
        if len(row) <= max(c_ipo, c_gmp):
            continue
        raw_nm, detail_href = row[c_ipo]
        seg = "SME" if "SME" in raw_nm.upper() else "MAINBOARD"
        nm = _clean_company_display_name(raw_nm)
        if not _is_valid_company_name(nm):
            continue
        g_inr, g_pct_inline = _parse_gmp_cell(row[c_gmp][0])
        g_pct = _parse_float(row[c_gmpp][0]) if (c_gmpp is not None and len(row) > c_gmpp) else g_pct_inline
        if g_pct is None:
            g_pct = g_pct_inline
        p_lo, p_hi = _parse_price_band(row[c_px][0]) if (c_px is not None and len(row) > c_px) else (0.0, 0.0)
        sz_cr = _parse_amount_cr(row[c_sz][0]) if (c_sz is not None and len(row) > c_sz) else None
        sub_v = _parse_sub_x(row[c_sub][0]) if (c_sub is not None and len(row) > c_sub) else None
        o_dt, close_iso = _parse_date_range(row[c_dt][0], today) if (c_dt is not None and len(row) > c_dt) else ("", "")
        if o_dt or close_iso:
            records.append(IpoRecord(
                slug=_canonical_slug("", nm),
                company=nm,
                segment=seg,
                status=_infer_status(o_dt, close_iso, "", today_iso),
                price_low=p_lo,
                price_high=p_hi,
                issue_size_cr=sz_cr if (sz_cr and sz_cr < 100000) else 0.0,
                open_date=o_dt,
                close_date=close_iso,
                confirmed_dates=_is_iso_date(o_dt),
                total_x=sub_v or 0.0,
            ))
        if g_inr is not None or g_pct is not None:
            detail_url = _abs_url(base, detail_href) if detail_href else gmp_url
            gmp_quotes.append({
                "company": nm,
                "source_domain": "ipomaster.net",
                "source": "IPO Master",
                "tier": "unofficial_tracker",
                "gmp_inr": g_inr,
                "gmp_pct": g_pct,
                "source_price": p_hi if p_hi > 0 else None,
                "url": detail_url,
                "detail_url": detail_url if "/ipo/" in detail_url else "",
                "as_of_ist": home_ts if home_is_real else now_ist_str,
                "timestamp_basis": "source_page" if home_is_real else "fetch_time",
            })

    # Category-wise live subscription table
    sub_resp = _safe_get(sub_url, timeout=10, referer=base, session=sess)
    if sub_resp is not None:
        soup_s = _make_soup(sub_resp.text)
        txt_s = soup_s.get_text(" ", strip=True)
        m_sts = re.search(r"Updated\s+(\d{1,2}:\d{2}\s*(?:AM|PM)\s*IST)", txt_s, flags=re.IGNORECASE)
        sub_ts, sub_real = _parse_source_timestamp_ist(m_sts.group(1), now_ist) if m_sts else ("", False)
        tbl_s = soup_s.find("table")
        if tbl_s:
            shdrs, srows = _parse_table_with_headers(tbl_s)
            sc_ipo = _find_col(shdrs, ("ipo", "company"))
            sc_px = _find_col(shdrs, ("price",))
            sc_qib = _find_col(shdrs, ("qib",))
            sc_bnii = _find_col(shdrs, ("bnii", "bhni"))
            sc_snii = _find_col(shdrs, ("snii", "shni"))
            sc_ret = _find_col(shdrs, ("retail",))
            sc_tot = _find_col(shdrs, ("total",))
            sc_sz = _find_col(shdrs, ("issue size", "offer size", "ipo size", "size"), exclude=("lot",))
            if sc_ipo is not None and sc_tot is not None:
                for row in srows:
                    if len(row) <= max(sc_ipo, sc_tot):
                        continue
                    raw_nm = row[sc_ipo][0]
                    nm = _clean_company_display_name(raw_nm)
                    if not _is_valid_company_name(nm):
                        continue
                    seg = "SME" if "SME" in raw_nm.upper() else "MAINBOARD"
                    qib = _parse_sub_x(row[sc_qib][0]) if sc_qib is not None and len(row) > sc_qib else 0.0
                    bnii = _parse_sub_x(row[sc_bnii][0]) if sc_bnii is not None and len(row) > sc_bnii else 0.0
                    snii = _parse_sub_x(row[sc_snii][0]) if sc_snii is not None and len(row) > sc_snii else 0.0
                    ret = _parse_sub_x(row[sc_ret][0]) if sc_ret is not None and len(row) > sc_ret else 0.0
                    tot = _parse_sub_x(row[sc_tot][0]) or 0.0
                    hni = round((bnii * 2.0 + snii) / 3.0, 2) if (bnii or snii) else 0.0
                    _, p_hi = _parse_price_band(row[sc_px][0]) if sc_px is not None and len(row) > sc_px else (0.0, 0.0)
                    sz_cr = _parse_amount_cr(row[sc_sz][0]) if sc_sz is not None and len(row) > sc_sz else None
                    rec = IpoRecord(
                        slug=_canonical_slug("", nm),
                        company=nm,
                        segment=seg,
                        price_low=p_hi,
                        price_high=p_hi,
                        issue_size_cr=sz_cr if (sz_cr and sz_cr < 100000) else 0.0,
                        qib_x=qib or 0.0,
                        bhni_x=bnii or 0.0,
                        shni_x=snii or 0.0,
                        hni_x=hni,
                        retail_x=ret or 0.0,
                        total_x=tot,
                        subscription_updated_at_ist=sub_ts if sub_real else (home_ts if home_is_real else now_ist_str),
                        subscription_source="IPO Master",
                    )
                    _add_source(rec, "IPO Master Subscription")
                    records.append(rec)

    return records, gmp_quotes, _health_entry(
        gmp_url, status="ok" if gmp_quotes else "empty", rows_parsed=len(gmp_quotes), source_ts=home_ts
    )


def _fetch_alphave(today: dt.date, now_ist: dt.datetime) -> Tuple[List[IpoRecord], List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch GMP (with timestamps), dates, subscription, and recent actual listings from Alphave."""
    url = "https://www.alphave.in/ipo"
    records: List[IpoRecord] = []
    gmp_quotes: List[Dict[str, Any]] = []
    today_iso = today.strftime("%Y-%m-%d")
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M IST")

    resp = _safe_get(url, timeout=12, referer="https://www.alphave.in/")
    if resp is None:
        return records, gmp_quotes, _health_entry(url, status="blocked_or_error", note="Page unreachable")

    try:
        soup = _make_soup(resp.text)
        txt = soup.get_text(" ", strip=True)
        m_page_ts = re.search(r"updated\s+(\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)[^.]{0,25}20\d{2})", txt, flags=re.IGNORECASE)
        page_ts, page_real = _parse_source_timestamp_ist(m_page_ts.group(1), now_ist) if m_page_ts else ("", False)

        # Extract per-IPO GMP timestamps from Alphave summary bullets ("Name (mainboard) ₹10.5 (+4.0% ...), at 12:10 pm")
        per_ipo_ts: Dict[str, str] = {}
        for m in re.finditer(
            r"([A-Za-z][A-Za-z0-9\s&().,-]{2,45}?)\s*\((?:mainboard|SME)\)\s*₹\s*[\d.]+\s*\([^)]{0,45}\),\s*at\s+(\d{1,2}:\d{2}\s*(?:am|pm))",
            txt, flags=re.IGNORECASE,
        ):
            nm_k = _compact_match_key(m.group(1))
            ts_v, ok = _parse_source_timestamp_ist(m.group(2), now_ist)
            if nm_k and ok:
                per_ipo_ts[nm_k] = ts_v

        # Also extract "Name IPO GMP today · ₹10.5 at 12:10 pm"
        for m in re.finditer(
            r"([A-Za-z][A-Za-z0-9\s&().,-]{2,45}?)\s+IPO\s+GMP\s+today\s*·\s*₹\s*[\d.]+\s+at\s+(\d{1,2}:\d{2}\s*(?:am|pm))",
            txt, flags=re.IGNORECASE,
        ):
            nm_k = _compact_match_key(m.group(1))
            ts_v, ok = _parse_source_timestamp_ist(m.group(2), now_ist)
            if nm_k and ok and nm_k not in per_ipo_ts:
                per_ipo_ts[nm_k] = ts_v

        # Recently listed IPOs with exact actual listing prices
        for m in re.finditer(
            r"([A-Za-z][A-Za-z0-9\s&().,'-]{2,48}?)\s+IPO\s+listing\s+price\s*·\s*₹\s*([\d,]+(?:\.\d+)?)\s+on\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+(\d{1,2}\s+[A-Za-z]{3})",
            txt, flags=re.IGNORECASE,
        ):
            nm = _clean_company_display_name(m.group(1))
            if not _is_valid_company_name(nm):
                continue
            act_px = float(m.group(2).replace(",", ""))
            l_dt = _parse_date_iso(m.group(3), today.year, ref_date=today)
            rec = IpoRecord(
                slug=_canonical_slug("", nm),
                company=nm,
                status="LISTED",
                listing_date=l_dt,
                confirmed_dates=_is_iso_date(l_dt),
                actual_listing_price=act_px,
            )
            _add_source(rec, "Alphave Listed")
            records.append(rec)

        tbl = soup.find("table")
        if not tbl:
            return records, gmp_quotes, _health_entry(url, status="schema_changed", note="No table found")
        hdrs, rows = _parse_table_with_headers(tbl)
        c_co = _find_col(hdrs, ("company", "ipo"))
        c_dt = _find_col(hdrs, ("bidding", "date"))
        c_px = _find_col(hdrs, ("price",))
        c_min = _find_col(hdrs, ("min invest", "lot"))
        c_sz = _find_col(hdrs, ("issue size", "offer size", "ipo size", "size"), exclude=("lot",))
        c_gmp = _find_col(hdrs, ("gmp",))
        c_sub = _find_col(hdrs, ("subscription", "sub"))
        if c_co is None or c_gmp is None:
            return records, gmp_quotes, _health_entry(url, status="schema_changed", note=f"Unexpected headers: {hdrs}")

        for row in rows:
            if len(row) <= max(c_co, c_gmp):
                continue
            raw_co, href = row[c_co]
            seg = "SME" if "SME" in raw_co.upper() else "MAINBOARD"
            nm = _clean_company_display_name(raw_co)
            if not _is_valid_company_name(nm):
                continue
            dt_cell = row[c_dt][0] if (c_dt is not None and len(row) > c_dt) else ""
            o_dt, c_dt_iso = _parse_date_range(dt_cell, today)
            m_list = re.search(r"Lists\s+(\d{1,2}\s+[A-Za-z]{3}(?:\s+20\d{2})?)", dt_cell, flags=re.IGNORECASE)
            l_dt = _parse_date_iso(m_list.group(1), today.year, ref_date=today) if m_list else ""
            p_lo, p_hi = _parse_price_band(row[c_px][0]) if (c_px is not None and len(row) > c_px) else (0.0, 0.0)
            sz_cr = _parse_amount_cr(row[c_sz][0]) if (c_sz is not None and len(row) > c_sz) else None
            sub_v = _parse_sub_x(row[c_sub][0]) if (c_sub is not None and len(row) > c_sub) else None
            lot_v = 0
            if c_min is not None and len(row) > c_min:
                m_sh = re.search(r"(\d[\d,]*)\s*sh", row[c_min][0], flags=re.IGNORECASE)
                if m_sh:
                    raw_sh = int(m_sh.group(1).replace(",", ""))
                    if "2 lots" in row[c_min][0].lower() and raw_sh % 2 == 0:
                        lot_v = raw_sh // 2
                    else:
                        lot_v = raw_sh
            raw_st = "CLOSED" if "bidding closed" in dt_cell.lower() else ""
            records.append(IpoRecord(
                slug=_canonical_slug("", nm),
                company=nm,
                segment=seg,
                status=_infer_status(o_dt, c_dt_iso, l_dt, today_iso, raw_status=raw_st),
                price_low=p_lo,
                price_high=p_hi,
                lot_size=lot_v if 1 <= lot_v <= 50000 else 0,
                issue_size_cr=sz_cr if (sz_cr and sz_cr < 100000) else 0.0,
                open_date=o_dt,
                close_date=c_dt_iso,
                listing_date=l_dt,
                confirmed_dates=_is_iso_date(o_dt),
                total_x=sub_v or 0.0,
                subscription_updated_at_ist=page_ts if (sub_v and page_real) else "",
                subscription_source="Alphave" if sub_v else "",
            ))
            g_inr, g_pct = _parse_gmp_cell(row[c_gmp][0])
            if g_inr is not None or g_pct is not None:
                nm_k = _compact_match_key(nm)
                ipo_ts = per_ipo_ts.get(nm_k) or (page_ts if page_real else now_ist_str)
                ts_basis = "source_page" if (nm_k in per_ipo_ts or page_real) else "fetch_time"
                detail_url = _abs_url("https://www.alphave.in", href) + "/gmp" if href and href.startswith("/ipo/") else url
                gmp_quotes.append({
                    "company": nm,
                    "source_domain": "alphave.in",
                    "source": "Alphave",
                    "tier": "unofficial_tracker",
                    "gmp_inr": g_inr,
                    "gmp_pct": g_pct,
                    "source_price": p_hi if p_hi > 0 else None,
                    "url": detail_url,
                    "detail_url": "" if nm_k in per_ipo_ts else (detail_url if "/ipo/" in detail_url else ""),
                    "as_of_ist": ipo_ts,
                    "timestamp_basis": ts_basis,
                })
        return records, gmp_quotes, _health_entry(
            url, status="ok" if gmp_quotes else "empty", rows_parsed=len(gmp_quotes), source_ts=page_ts
        )
    except Exception as exc:
        return records, gmp_quotes, _health_entry(url, status="error", note=str(exc)[:120])


def _fetch_ipo360(today: dt.date, now_ist: dt.datetime) -> Tuple[List[IpoRecord], List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch GMP table and live category-wise subscription (with exact timestamps) from IPO360."""
    gmp_url = "https://www.ipo360.in/gmp"
    sub_url = "https://www.ipo360.in/subscription-status"
    records: List[IpoRecord] = []
    gmp_quotes: List[Dict[str, Any]] = []
    today_iso = today.strftime("%Y-%m-%d")
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M IST")
    latest_sub_ts = ""

    sess = requests.Session()
    sub_resp = _safe_get(sub_url, timeout=10, referer="https://www.ipo360.in/", session=sess)
    if sub_resp is not None:
        soup_s = _make_soup(sub_resp.text)
        tbl_s = soup_s.find("table")
        if tbl_s:
            shdrs, srows = _parse_table_with_headers(tbl_s)
            c_co = _find_col(shdrs, ("company",))
            c_tot = _find_col(shdrs, ("total",))
            c_qib = _find_col(shdrs, ("qib",))
            c_nii = _find_col(shdrs, ("nii",), exclude=("bnii", "bhni", "snii", "shni"))
            c_bhni = _find_col(shdrs, ("bhni", "bnii"))
            c_shni = _find_col(shdrs, ("shni", "snii"))
            c_ret = _find_col(shdrs, ("retail",))
            c_upd = _find_col(shdrs, ("updated",))
            c_close = _find_col(shdrs, ("closes",))
            if c_co is not None and c_tot is not None:
                for row in srows:
                    if len(row) <= max(c_co, c_tot):
                        continue
                    raw_co = row[c_co][0]
                    nm = _clean_company_display_name(raw_co)
                    if not _is_valid_company_name(nm):
                        continue
                    seg = "SME" if "SME" in raw_co.upper() else "MAINBOARD"
                    tot = _parse_sub_x(row[c_tot][0]) or 0.0
                    qib = _parse_sub_x(row[c_qib][0]) if c_qib is not None and len(row) > c_qib else 0.0
                    nii = _parse_sub_x(row[c_nii][0]) if c_nii is not None and len(row) > c_nii else 0.0
                    bhni = _parse_sub_x(row[c_bhni][0]) if c_bhni is not None and len(row) > c_bhni else 0.0
                    shni = _parse_sub_x(row[c_shni][0]) if c_shni is not None and len(row) > c_shni else 0.0
                    ret = _parse_sub_x(row[c_ret][0]) if c_ret is not None and len(row) > c_ret else 0.0
                    cl_dt = _parse_date_iso(row[c_close][0], today.year, ref_date=today) if c_close is not None and len(row) > c_close else ""
                    upd_ts, upd_real = _parse_source_timestamp_ist(row[c_upd][0], now_ist) if c_upd is not None and len(row) > c_upd else ("", False)
                    if upd_real and _parse_ist_timestamp(upd_ts) > _parse_ist_timestamp(latest_sub_ts):
                        latest_sub_ts = upd_ts
                    rec = IpoRecord(
                        slug=_canonical_slug("", nm),
                        company=nm,
                        segment=seg,
                        close_date=cl_dt,
                        qib_x=qib or 0.0,
                        hni_x=nii or 0.0,
                        bhni_x=bhni or 0.0,
                        shni_x=shni or 0.0,
                        retail_x=ret or 0.0,
                        total_x=tot,
                        subscription_updated_at_ist=upd_ts if upd_real else now_ist_str,
                        subscription_source="IPO360",
                    )
                    _add_source(rec, "IPO360 Subscription")
                    records.append(rec)

    gmp_resp = _safe_get(gmp_url, timeout=10, referer="https://www.ipo360.in/", session=sess)
    if gmp_resp is None:
        return records, gmp_quotes, _health_entry(gmp_url, status="blocked_or_error", note="GMP page unreachable")

    try:
        soup_g = _make_soup(gmp_resp.text)
        tbl_g = soup_g.find("table")
        if not tbl_g:
            return records, gmp_quotes, _health_entry(gmp_url, status="schema_changed", note="No GMP table found")
        hdrs, rows = _parse_table_with_headers(tbl_g)
        c_co = _find_col(hdrs, ("company", "ipo"))
        c_gmp = _find_col(hdrs, ("gmp",), exclude=("est",))
        c_px = _find_col(hdrs, ("price",))
        c_dt = _find_col(hdrs, ("dates",))
        c_list = _find_col(hdrs, ("listing",), exclude=("est",))
        if c_co is None or c_gmp is None:
            return records, gmp_quotes, _health_entry(gmp_url, status="schema_changed", note=f"Unexpected headers: {hdrs}")

        for row in rows:
            if len(row) <= max(c_co, c_gmp):
                continue
            raw_co, href = row[c_co]
            seg = "SME" if "SME" in raw_co.upper() else "MAINBOARD"
            nm = _clean_company_display_name(raw_co)
            if not _is_valid_company_name(nm):
                continue
            raw_st = "OPEN" if "| O |" in raw_co else ("CLOSED" if "| C |" in raw_co else ("UPCOMING" if "| U |" in raw_co else ""))
            g_inr, g_pct = _parse_gmp_cell(row[c_gmp][0])
            p_lo, p_hi = _parse_price_band(row[c_px][0]) if (c_px is not None and len(row) > c_px) else (0.0, 0.0)
            o_dt, c_dt_iso = _parse_date_range(row[c_dt][0], today) if (c_dt is not None and len(row) > c_dt) else ("", "")
            l_dt = _parse_date_iso(row[c_list][0], today.year, ref_date=today) if (c_list is not None and len(row) > c_list) else ""
            if o_dt or c_dt_iso:
                records.append(IpoRecord(
                    slug=_canonical_slug("", nm),
                    company=nm,
                    segment=seg,
                    status=_infer_status(o_dt, c_dt_iso, l_dt, today_iso, raw_status=raw_st),
                    price_low=p_lo,
                    price_high=p_hi,
                    open_date=o_dt,
                    close_date=c_dt_iso,
                    listing_date=l_dt,
                    confirmed_dates=_is_iso_date(o_dt),
                ))
            if g_inr is not None or g_pct is not None:
                detail_url = _abs_url("https://www.ipo360.in", href) if href else gmp_url
                gmp_quotes.append({
                    "company": nm,
                    "source_domain": "ipo360.in",
                    "source": "IPO360",
                    "tier": "unofficial_tracker",
                    "gmp_inr": g_inr,
                    "gmp_pct": g_pct,
                    "source_price": p_hi if p_hi > 0 else None,
                    "url": detail_url,
                    "detail_url": "",
                    "as_of_ist": latest_sub_ts or now_ist_str,
                    "timestamp_basis": "source_page" if latest_sub_ts else "fetch_time",
                })
        return records, gmp_quotes, _health_entry(
            gmp_url, status="ok" if gmp_quotes else "empty", rows_parsed=len(gmp_quotes), source_ts=latest_sub_ts
        )
    except Exception as exc:
        return records, gmp_quotes, _health_entry(gmp_url, status="error", note=str(exc)[:120])


def _fetch_ipowiz(today: dt.date, now_ist: dt.datetime) -> Tuple[List[IpoRecord], List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch live GMP table (with exact IST timestamp) and schedule from IPOwiz."""
    url = "https://www.ipowiz.in/ipo-grey-market-premium-live-ipo-gmp"
    records: List[IpoRecord] = []
    gmp_quotes: List[Dict[str, Any]] = []
    today_iso = today.strftime("%Y-%m-%d")
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M IST")

    resp = _safe_get(url, timeout=10, referer="https://www.ipowiz.in/")
    if resp is None:
        return records, gmp_quotes, _health_entry(url, status="blocked_or_error", note="Page unreachable")

    try:
        soup = _make_soup(resp.text)
        txt = soup.get_text(" ", strip=True)
        m_ts = re.search(r"Updated\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2}[,\s]+\d{1,2}:\d{2}\s*(?:AM|PM)\s*IST)", txt, flags=re.IGNORECASE)
        page_ts, page_real = _parse_source_timestamp_ist(m_ts.group(1), now_ist) if m_ts else ("", False)

        tbl = soup.find("table")
        if not tbl:
            return records, gmp_quotes, _health_entry(url, status="schema_changed", note="No GMP table found")
        hdrs, rows = _parse_table_with_headers(tbl)
        c_ipo = _find_col(hdrs, ("ipo", "company"))
        c_gmp = _find_col(hdrs, ("gmp",), exclude=("est", "said"))
        c_px = _find_col(hdrs, ("issue price", "price"))
        c_sub = _find_col(hdrs, ("sub",))
        c_lot = _find_col(hdrs, ("lot",), exclude=("profit",))
        c_bid = _find_col(hdrs, ("bidding", "dates"))
        c_allot = _find_col(hdrs, ("allot",))
        c_list = _find_col(hdrs, ("listing",))
        if c_ipo is None or c_gmp is None:
            return records, gmp_quotes, _health_entry(url, status="schema_changed", note=f"Unexpected headers: {hdrs}")

        for row in rows:
            if len(row) <= max(c_ipo, c_gmp):
                continue
            raw_nm, href = row[c_ipo]
            seg = "SME" if "SME" in raw_nm.upper() else "MAINBOARD"
            nm = _clean_company_display_name(raw_nm)
            if not _is_valid_company_name(nm):
                continue
            raw_st = "OPEN" if "ongoing" in raw_nm.lower() else ("CLOSED" if "closed" in raw_nm.lower() else "")
            g_inr, g_pct = _parse_gmp_cell(row[c_gmp][0])
            p_lo, p_hi = _parse_price_band(row[c_px][0]) if (c_px is not None and len(row) > c_px) else (0.0, 0.0)
            lot_v = int(_parse_float(row[c_lot][0]) or 0) if (c_lot is not None and len(row) > c_lot) else 0
            sub_v = _parse_sub_x(row[c_sub][0]) if (c_sub is not None and len(row) > c_sub) else None
            o_dt, c_dt = _parse_date_range(row[c_bid][0], today) if (c_bid is not None and len(row) > c_bid) else ("", "")
            a_dt = _parse_date_iso(row[c_allot][0], today.year, ref_date=today) if (c_allot is not None and len(row) > c_allot) else ""
            l_dt = _parse_date_iso(row[c_list][0], today.year, ref_date=today) if (c_list is not None and len(row) > c_list) else ""
            if o_dt or c_dt:
                records.append(IpoRecord(
                    slug=_canonical_slug("", nm),
                    company=nm,
                    segment=seg,
                    status=_infer_status(o_dt, c_dt, l_dt, today_iso, raw_status=raw_st),
                    price_low=p_lo,
                    price_high=p_hi,
                    lot_size=lot_v if 1 <= lot_v <= 50000 else 0,
                    open_date=o_dt,
                    close_date=c_dt,
                    allotment_date=a_dt,
                    listing_date=l_dt,
                    confirmed_dates=_is_iso_date(o_dt),
                    total_x=sub_v or 0.0,
                    subscription_updated_at_ist=page_ts if (sub_v and page_real) else "",
                    subscription_source="IPOwiz" if sub_v else "",
                ))
            if g_inr is not None or g_pct is not None:
                detail_url = _abs_url("https://www.ipowiz.in", href) if href else url
                gmp_quotes.append({
                    "company": nm,
                    "source_domain": "ipowiz.in",
                    "source": "IPOwiz",
                    "tier": "unofficial_tracker",
                    "gmp_inr": g_inr,
                    "gmp_pct": g_pct,
                    "source_price": p_hi if p_hi > 0 else None,
                    "url": detail_url,
                    "detail_url": "",
                    "as_of_ist": page_ts if page_real else now_ist_str,
                    "timestamp_basis": "source_page" if page_real else "fetch_time",
                })
        return records, gmp_quotes, _health_entry(
            url, status="ok" if gmp_quotes else "empty", rows_parsed=len(gmp_quotes), source_ts=page_ts
        )
    except Exception as exc:
        return records, gmp_quotes, _health_entry(url, status="error", note=str(exc)[:120])


def _fetch_ipo4u(today: dt.date, now_ist: dt.datetime) -> Tuple[List[IpoRecord], List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch live GMP table from IPO4U (header-aware; skips 'Unavailable' and TBA undated rows)."""
    url = "https://www.ipo4u.in/"
    records: List[IpoRecord] = []
    gmp_quotes: List[Dict[str, Any]] = []
    today_iso = today.strftime("%Y-%m-%d")
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M IST")

    resp = _safe_get(url, timeout=10, referer=url)
    if resp is None:
        return records, gmp_quotes, _health_entry(url, status="blocked_or_error", note="Page unreachable")

    try:
        soup = _make_soup(resp.text)
        tbl = soup.find("table")
        if not tbl:
            return records, gmp_quotes, _health_entry(url, status="schema_changed", note="No table found")
        hdrs, rows = _parse_table_with_headers(tbl)
        c_co = _find_col(hdrs, ("company", "ipo"))
        c_dt = _find_col(hdrs, ("date",))
        c_px = _find_col(hdrs, ("price",))
        c_lot = _find_col(hdrs, ("lot",))
        c_sz = _find_col(hdrs, ("issue size", "offer size", "ipo size", "size"), exclude=("lot",))
        c_gmp = _find_col(hdrs, ("gmp",))
        c_st = _find_col(hdrs, ("status",))
        if c_co is None or c_gmp is None:
            return records, gmp_quotes, _health_entry(url, status="schema_changed", note=f"Unexpected headers: {hdrs}")

        for row in rows:
            if len(row) <= max(c_co, c_gmp):
                continue
            raw_co = row[c_co][0]
            seg = "SME" if "SME" in raw_co.upper() else "MAINBOARD"
            nm = _clean_company_display_name(raw_co)
            if not _is_valid_company_name(nm):
                continue
            dt_txt = row[c_dt][0] if (c_dt is not None and len(row) > c_dt) else ""
            if _is_placeholder(dt_txt):
                continue
            o_dt, c_dt_iso = _parse_date_range(dt_txt, today)
            if o_dt and (today - dt.date.fromisoformat(o_dt)).days > 60:
                continue  # Ignore stale archive rows mislabeled Upcoming (e.g., Sept 2026)
            p_lo, p_hi = _parse_price_band(row[c_px][0]) if (c_px is not None and len(row) > c_px) else (0.0, 0.0)
            lot_v = int(_parse_float(row[c_lot][0]) or 0) if (c_lot is not None and len(row) > c_lot) else 0
            sz_cr = _parse_amount_cr(row[c_sz][0]) if (c_sz is not None and len(row) > c_sz) else None
            st_txt = row[c_st][0] if (c_st is not None and len(row) > c_st) else ""
            if o_dt or c_dt_iso:
                records.append(IpoRecord(
                    slug=_canonical_slug("", nm),
                    company=nm,
                    segment=seg,
                    status=_infer_status(o_dt, c_dt_iso, "", today_iso, raw_status=st_txt),
                    price_low=p_lo,
                    price_high=p_hi,
                    lot_size=lot_v if 5 <= lot_v <= 50000 else 0,
                    issue_size_cr=sz_cr if (sz_cr and sz_cr < 100000) else 0.0,
                    open_date=o_dt,
                    close_date=c_dt_iso,
                    confirmed_dates=_is_iso_date(o_dt),
                ))
            gmp_cell = row[c_gmp][0]
            g_inr, g_pct = _parse_gmp_cell(gmp_cell)
            if g_inr is not None or g_pct is not None:
                gmp_quotes.append({
                    "company": nm,
                    "source_domain": "ipo4u.in",
                    "source": "IPO4U",
                    "tier": "unofficial_tracker",
                    "gmp_inr": g_inr,
                    "gmp_pct": g_pct,
                    "source_price": p_hi if p_hi > 0 else None,
                    "url": url,
                    "detail_url": "",
                    "as_of_ist": now_ist_str,
                    "timestamp_basis": "fetch_time",
                })
        return records, gmp_quotes, _health_entry(
            url, status="ok" if gmp_quotes else "empty", rows_parsed=len(gmp_quotes)
        )
    except Exception as exc:
        return records, gmp_quotes, _health_entry(url, status="error", note=str(exc)[:120])


def fetch_nse_live_and_upcoming_ipos(today: dt.date) -> List[IpoRecord]:
    """Official NSE API backup for open/upcoming IPO metadata (no GMP)."""
    records: List[IpoRecord] = []
    today_iso = today.strftime("%Y-%m-%d")
    try:
        sess = requests.Session()
        sess.headers.update(_browser_headers("https://www.nseindia.com/"))
        sess.get("https://www.nseindia.com", timeout=6)
        for url, src, default_st in [
            ("https://www.nseindia.com/api/ipo-current-issue", "NSE India IPO API", "OPEN"),
            ("https://www.nseindia.com/api/all-upcoming-issues?category=ipo", "NSE Upcoming IPO API", "UPCOMING"),
        ]:
            r = sess.get(url, timeout=8)
            if r.status_code == 200 and isinstance(r.json(), list):
                for item in r.json():
                    name = _clean_company_display_name(str(item.get("companyName") or item.get("symbol") or ""))
                    if not _is_valid_company_name(name):
                        continue
                    p_lo, p_hi = _parse_price_band(str(item.get("issuePrice") or item.get("priceBand") or ""))
                    open_dt = _parse_date_iso(str(item.get("issueStartDate") or ""), today.year, ref_date=today)
                    close_dt = _parse_date_iso(str(item.get("issueEndDate") or ""), today.year, ref_date=today)
                    if not open_dt and not close_dt:
                        continue
                    sub_v = _parse_sub_x(str(item.get("noOfTime") or "")) or 0.0
                    rec = IpoRecord(
                        slug=_canonical_slug("", name),
                        company=name,
                        segment="SME" if "SME" in str(item.get("series") or "").upper() else "MAINBOARD",
                        status=_infer_status(open_dt, close_dt, "", today_iso, str(item.get("status") or default_st)),
                        price_low=p_lo,
                        price_high=p_hi,
                        open_date=open_dt,
                        close_date=close_dt,
                        confirmed_dates=_is_iso_date(open_dt),
                        total_x=sub_v,
                    )
                    _add_source(rec, src)
                    records.append(rec)
    except Exception:
        pass
    return records


def _enrich_detail_page_timestamp(quote: Dict[str, Any], now_ist: dt.datetime) -> Dict[str, Any]:
    """Fetch per-IPO GMP page (IPO Master / Alphave) to get exact per-IPO 'Last updated' timestamp & 1-day GMP change."""
    detail_url = quote.get("detail_url") or ""
    if not detail_url:
        return quote
    resp = _safe_get(detail_url, timeout=8, referer=f"https://{quote.get('source_domain', '')}/")
    if resp is None:
        return quote
    try:
        soup = _make_soup(resp.text)
        txt = soup.get_text(" ", strip=True)
        # Look for exact "Last updated 28 Dec 2026, 02:51 PM IST" or "as of 28 Dec, 1:25 pm"
        for pat in (
            r"Last\s+updated\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2}[,\s]+\d{1,2}:\d{2}\s*(?:AM|PM)\s*IST)",
            r"Updated\s+(\d{1,2}\s+[A-Za-z]{3,9}(?:\s+20\d{2})?[,\s]+\d{1,2}:\d{2}\s*(?:AM|PM))",
            r"as\s+of\s+(\d{1,2}\s+[A-Za-z]{3,9}(?:\s+20\d{2})?[,\s]+\d{1,2}:\d{2}\s*(?:am|pm))",
        ):
            m = re.search(pat, txt, flags=re.IGNORECASE)
            if m:
                ts_v, ok = _parse_source_timestamp_ist(m.group(1), now_ist)
                if ok:
                    quote["as_of_ist"] = ts_v
                    quote["timestamp_basis"] = "source_page"
                    break

        # Extract 1-day GMP change from day-wise history table (e.g., IPO Master)
        for tbl in soup.find_all("table"):
            hdrs, rows = _parse_table_with_headers(tbl)
            c_dt = _find_col(hdrs, ("date",))
            c_gmp = _find_col(hdrs, ("gmp",), exclude=("%",))
            if c_dt is not None and c_gmp is not None and len(rows) >= 2:
                g0, _ = _parse_gmp_cell(rows[0][c_gmp][0]) if len(rows[0]) > c_gmp else (None, None)
                g1, _ = _parse_gmp_cell(rows[1][c_gmp][0]) if len(rows[1]) > c_gmp else (None, None)
                if g0 is not None and g1 is not None:
                    quote["trend_1d_inr"] = round(g0 - g1, 2)
                break
    except Exception:
        pass
    return quote


def _pick_full_fy_col(headers: List[str]) -> Optional[int]:
    """Prefer the latest full financial year column (containing 'mar') over a partial stub quarter."""
    for idx in range(1, len(headers)):
        if "mar" in headers[idx].lower():
            return idx
    return 1 if len(headers) >= 2 else None


def _ipomaster_slug_candidates(rec: IpoRecord) -> List[str]:
    base = rec.slug
    cands = [f"{base}-ipo", base]
    no_india = re.sub(r"-india$", "", base)
    if no_india != base:
        cands.append(f"{no_india}-ipo")
    cands.append(base.replace("eco-fuel", "ecofuel") + "-ipo")
    cands.append(base.replace("eco-fuel", "ecofuel"))
    if base == "ndr":
        cands.extend(["ndr-invit-trust-ipo", "ndr-invit-ipo"])
    out: List[str] = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def _alphave_slug_candidates(rec: IpoRecord) -> List[str]:
    base = rec.slug
    cands = [base, f"{base}-limited", base.replace("ecofuel", "eco-fuel"), base.replace("eco-fuel", "ecofuel")]
    if base == "ndr":
        cands.append("ndr-invit-trust")
    out: List[str] = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def _enrich_from_ipomaster_detail(rec: IpoRecord, sess: requests.Session) -> bool:
    """Parse IPO Master /ipos/<slug> detail page for RHP fundamentals, peers, lot breakup, reservation & subscription."""
    soup = None
    hit_url = ""
    for slug_c in _ipomaster_slug_candidates(rec):
        u = f"https://ipomaster.net/ipos/{slug_c}"
        resp = _safe_get(u, timeout=8, referer="https://ipomaster.net/", session=sess)
        if resp is not None and len(resp.text) > 15000:
            soup = _make_soup(resp.text)
            hit_url = u
            break
    if soup is None:
        return False

    txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    low_txt = txt.lower()

    # Price band if floor is missing/collapsed
    m_band = re.search(r"price\s+band\s*(?:of\s+[^₹]{0,35})?₹\s*([\d,]+(?:\.\d+)?)\s*(?:to|[-–])\s*₹?\s*([\d,]+(?:\.\d+)?)", txt, flags=re.IGNORECASE)
    if m_band:
        b_lo, b_hi = _parse_price_band(f"{m_band.group(1)}-{m_band.group(2)}")
        if b_lo > 0 and b_hi > b_lo and (rec.price_high == 0 or abs(b_hi - rec.price_high) <= 1.0):
            rec.price_low = b_lo
            rec.price_high = b_hi

    # Fresh issue vs Offer for Sale (₹ Cr)
    m_fresh = re.search(r"fresh\s+issue\s+of\s*₹\s*([\d,]+(?:\.\d+)?)\s*Cr", txt, flags=re.IGNORECASE)
    m_ofs = re.search(r"offer\s+for\s+sale\s+of\s*₹\s*([\d,]+(?:\.\d+)?)\s*Cr", txt, flags=re.IGNORECASE)
    if m_fresh:
        fv = float(m_fresh.group(1).replace(",", ""))
        if 0 < fv < 200000:
            rec.fresh_issue_cr = round(fv, 2)
    if m_ofs:
        ov = float(m_ofs.group(1).replace(",", ""))
        if 0 < ov < 200000:
            rec.ofs_cr = round(ov, 2)
    if rec.fresh_issue_cr == 0 and rec.ofs_cr == 0 and rec.issue_size_cr > 0:
        if any(p in low_txt for p in ("100% offer for sale", "entirely an offer for sale", "entirely offer for sale")):
            rec.fresh_issue_cr = 0.0
            rec.ofs_cr = rec.issue_size_cr
        elif any(p in low_txt for p in ("100% fresh issue", "entirely a fresh issue", "entirely fresh issue", "no offer for sale")):
            rec.fresh_issue_cr = rec.issue_size_cr
            rec.ofs_cr = 0.0

    # Derive complement when only one side is present
    if rec.issue_size_cr > 0:
        if rec.fresh_issue_cr > 0 and rec.ofs_cr == 0 and rec.fresh_issue_cr <= rec.issue_size_cr * 1.02:
            diff = round(max(0.0, rec.issue_size_cr - rec.fresh_issue_cr), 2)
            if diff >= 0.5:
                rec.ofs_cr = diff
        elif rec.ofs_cr > 0 and rec.fresh_issue_cr == 0 and rec.ofs_cr <= rec.issue_size_cr * 1.02:
            diff = round(max(0.0, rec.issue_size_cr - rec.ofs_cr), 2)
            if diff >= 0.5:
                rec.fresh_issue_cr = diff

    # Parse every structured table on the detail page
    for tbl in soup.find_all("table"):
        hdrs, rows = _parse_table_with_headers(tbl)
        if not hdrs:
            continue
        h0 = hdrs[0]
        h_join = " ".join(hdrs)

        # 1) Final GMP summary table (Last GMP | GMP vs upper band)
        if "last gmp" in h0 or "gmp vs upper band" in h_join:
            all_kv = [(h0, hdrs[1] if len(hdrs) > 1 else "")] + [
                (r[0][0].lower(), r[1][0]) for r in rows if len(r) >= 2
            ]
            for k, v in all_kv:
                if "gmp vs upper band" in k and rec.final_gmp_pct_before_listing is None and rec.status == "LISTED":
                    pv = _parse_float(v)
                    if pv is not None and -90.0 <= pv <= 400.0:
                        rec.final_gmp_pct_before_listing = round(pv, 2)

        # 2) EPS / P/E / Promoter holding table
        elif "eps (pre-issue)" in h0 or ("p/e (pre-issue)" in h_join and not rows):
            all_kv = [(h0, hdrs[1] if len(hdrs) > 1 else "")] + [
                (r[0][0].lower(), r[1][0]) for r in rows if len(r) >= 2
            ]
            for k, v in all_kv:
                fv = _parse_float(v)
                if fv is None:
                    continue
                if "eps (pre-issue)" in k and -500 <= fv <= 5000:
                    rec.eps_ttm = round(fv, 2)
                elif "p/e (pre-issue)" in k and 0 < fv <= 500:
                    rec.pe_pre_ipo = round(fv, 2)
                elif "p/e (post-issue)" in k and 0 < fv <= 500:
                    rec.pe_post_ipo = round(fv, 2)
                elif "promoter holding (pre-issue)" in k and 0 <= fv <= 100:
                    rec.promoter_holding_pre_pct = round(fv, 2)

        # 3) Category Subscription table (Category | Subscribed)
        elif "category" in h0 and "subscribed" in h_join:
            for r in rows:
                if len(r) < 2:
                    continue
                cat = r[0][0].lower()
                sv = _parse_sub_x(r[1][0])
                if sv is None:
                    continue
                is_closed_or_listed = rec.status in ("CLOSED", "LISTED")
                if "qib" in cat:
                    rec.qib_x = max(rec.qib_x, sv) if is_closed_or_listed else (rec.qib_x or sv)
                elif "bnii" in cat or "bhni" in cat:
                    rec.bhni_x = max(rec.bhni_x, sv) if is_closed_or_listed else (rec.bhni_x or sv)
                elif "snii" in cat or "shni" in cat:
                    rec.shni_x = max(rec.shni_x, sv) if is_closed_or_listed else (rec.shni_x or sv)
                elif "nii" in cat or "hni" in cat or "non-institutional" in cat:
                    rec.hni_x = max(rec.hni_x, sv) if is_closed_or_listed else (rec.hni_x or sv)
                elif "retail" in cat:
                    rec.retail_x = max(rec.retail_x, sv) if is_closed_or_listed else (rec.retail_x or sv)
                elif "total" in cat:
                    rec.total_x = max(rec.total_x, sv) if is_closed_or_listed else (rec.total_x or sv)

        # 4) Reservation breakup table (Category | Shares offered | Share of issue)
        elif "category" in h0 and "share of issue" in h_join:
            res_map: Dict[str, str] = {}
            for r in rows:
                if len(r) >= 3 and r[0][0].strip() and r[2][0].strip():
                    label = re.sub(r"^[└\s]+", "", r[0][0]).strip()
                    res_map[label] = r[2][0].strip()
            if res_map:
                rec.reservation_breakup = res_map

        # 5) Lot distribution table (Application | Lots | Shares | Amount)
        elif "application" in h0 and "shares" in h_join and "amount" in h_join:
            lot_map: Dict[str, Any] = {}
            for r in rows:
                if len(r) < 3:
                    continue
                lbl = r[0][0].lower()
                if len(r) >= 4:
                    lots = int(_parse_float(r[1][0]) or 0)
                    shares = int(_parse_float(r[2][0]) or 0)
                    amt = _parse_float(r[3][0]) or 0.0
                else:
                    shares = int(_parse_float(r[1][0]) or 0)
                    amt = _parse_float(r[2][0]) or 0.0
                    lots = (shares // rec.lot_size) if (rec.lot_size > 0 and shares > 0) else 0
                if shares <= 0:
                    continue
                if "retail (min)" in lbl:
                    lot_map["retail"] = {"min_lots": lots or 1, "min_shares": shares, "min_amount_inr": round(amt, 2)}
                elif "retail (max)" in lbl:
                    lot_map["retail_max"] = {"lots": lots, "shares": shares, "amount_inr": round(amt, 2)}
                elif "s-hni (min)" in lbl or "shni (min)" in lbl:
                    lot_map["shni_2l_to_10l"] = {"min_lots": lots, "min_shares": shares, "min_amount_inr": round(amt, 2)}
                elif "b-hni (min)" in lbl or "bhni (min)" in lbl:
                    lot_map["bhni_10l_plus"] = {"min_lots": lots, "min_shares": shares, "min_amount_inr": round(amt, 2)}
            if lot_map:
                rec.lot_distribution = lot_map
                if rec.lot_size == 0 and "retail" in lot_map:
                    r_sh = lot_map["retail"]["min_shares"]
                    r_lots = max(1, lot_map["retail"]["min_lots"])
                    rec.lot_size = r_sh // r_lots

        # 6) Financial statements table (Period ended | ...)
        elif "period ended" in h0:
            fy_idx = _pick_full_fy_col(hdrs)
            if fy_idx is not None:
                for r in rows:
                    if len(r) <= fy_idx:
                        continue
                    metric = r[0][0].lower()
                    val = _parse_float(r[fy_idx][0])
                    if val is None or val < -50000 or val > 500000:
                        continue
                    if "total income" in metric or "revenue" in metric:
                        rec.revenue_latest_cr = round(val, 2)
                    elif "profit after tax" in metric or metric == "pat":
                        rec.pat_latest_cr = round(val, 2)
                    elif "ebitda" in metric:
                        rec.ebitda_latest_cr = round(val, 2)
                    elif "net worth" in metric:
                        rec.net_worth_cr = round(val, 2)
                    elif "borrowing" in metric:
                        rec.borrowings_cr = round(val, 2)
                if rec.revenue_latest_cr and rec.revenue_latest_cr > 0 and rec.pat_latest_cr is not None:
                    rec.pat_margin_pct = round((rec.pat_latest_cr / rec.revenue_latest_cr) * 100.0, 2)

        # 7) KPI table (KPI | ...)
        elif h0 == "kpi":
            fy_idx = _pick_full_fy_col(hdrs)
            if fy_idx is not None:
                for r in rows:
                    if len(r) <= fy_idx:
                        continue
                    metric = r[0][0].lower()
                    val = _parse_float(r[fy_idx][0])
                    if val is None:
                        continue
                    if "roe" in metric and -100 <= val <= 250:
                        rec.roe_pct = round(val, 2)
                    elif "roce" in metric and -100 <= val <= 250:
                        rec.roce_pct = round(val, 2)
                    elif "debt / equity" in metric or "debt/equity" in metric:
                        if 0 <= val <= 50:
                            rec.debt_to_equity = round(val, 2)
                    elif "ronw" in metric and rec.roe_pct is None and -100 <= val <= 250:
                        rec.roe_pct = round(val, 2)

        # 8) Peer group table (Company | Face value | P/E | EPS | RoNW | NAV)
        elif "face value" in h_join and "company" in h0:
            c_fv = _find_col(hdrs, ("face value",))
            c_pe = _find_col(hdrs, ("p/e",))
            c_eps = _find_col(hdrs, ("eps (basic)", "eps"))
            c_ronw = _find_col(hdrs, ("ronw", "roe"))
            c_nav = _find_col(hdrs, ("nav",))
            peers_list: List[Dict[str, Any]] = []
            peer_pes: List[float] = []
            for r_idx, r in enumerate(rows):
                if not r:
                    continue
                co_nm = r[0][0].strip()
                fv_val = _parse_float(r[c_fv][0]) if (c_fv is not None and len(r) > c_fv) else None
                pe_val = _parse_float(r[c_pe][0]) if (c_pe is not None and len(r) > c_pe) else None
                eps_val = _parse_float(r[c_eps][0]) if (c_eps is not None and len(r) > c_eps) else None
                ronw_val = _parse_float(r[c_ronw][0]) if (c_ronw is not None and len(r) > c_ronw) else None
                nav_val = _parse_float(r[c_nav][0]) if (c_nav is not None and len(r) > c_nav) else None
                if r_idx == 0 and _names_match(co_nm, rec.company):
                    if fv_val is not None and 1 <= fv_val <= 1000:
                        rec.face_value = round(fv_val, 2)
                    if rec.eps_ttm is None and eps_val is not None and -500 <= eps_val <= 5000:
                        rec.eps_ttm = round(eps_val, 2)
                    continue
                peers_list.append({
                    "company": co_nm,
                    "face_value": fv_val,
                    "pe": pe_val,
                    "eps_basic": eps_val,
                    "ronw_pct": ronw_val,
                    "nav": nav_val,
                })
                if pe_val is not None and 1.0 <= pe_val <= 150.0:
                    peer_pes.append(pe_val)
            if peers_list:
                rec.peers = peers_list
            if peer_pes:
                rec.peer_pe_median = round(statistics.median(peer_pes), 2)

    rec.detail_enriched = True
    _add_source(rec, "IPO Master Details")
    return bool(hit_url)


def _enrich_from_alphave_detail(rec: IpoRecord, sess: requests.Session, today: dt.date) -> bool:
    """Fill registrar, lead managers, sector, and any missing dates/subscription/financials from Alphave."""
    soup = None
    for slug_c in _alphave_slug_candidates(rec):
        u = f"https://www.alphave.in/ipo/{slug_c}"
        resp = _safe_get(u, timeout=8, referer="https://www.alphave.in/ipo", session=sess)
        if resp is not None and len(resp.text) > 15000:
            soup = _make_soup(resp.text)
            break
    if soup is None:
        return False

    txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    bad_prose_tokens = ("are from", "can show", "whether", "exchange's", "application", "allotted", "lead manager", "you will need", "pan,")
    entity_tokens = (
        "limited", "ltd", "services", "capital", "advisors", "securities", "financial",
        "sharegistry", "intime", "kfintech", "bigshare", "skyline", "maashitla", "purva",
        "mas ", "cameo", "alankit", "beetal", "adroit", "integrated", "bank", "equirus",
        "axis", "kotak", "icici", "motilal", "pantomath", "hem ", "choice", "iifl",
        "jm ", "dam ", "nuvama", "sbi", "horizon", "bajaj", "kfin", "link",
    )

    def _clean_entity(raw_e: str) -> str:
        s = re.sub(r"([a-z])(Limited|Ltd\b)", r"\1 \2", raw_e)
        s = re.sub(r"\s+", " ", s).strip(" -·|,.")
        if not s or _is_placeholder(s) or not s[0].isupper():
            return ""
        low_s = s.lower()
        if any(bp in low_s for bp in bad_prose_tokens):
            return ""
        if not any(et in low_s for et in entity_tokens):
            return ""
        return s

    # Registrar (reject non-entity FAQ prose and normalize spacing)
    if rec.registrar and not _clean_entity(rec.registrar):
        rec.registrar = ""
    if not rec.registrar:
        m_reg = re.search(
            r"\bRegistrar\s+([A-Z][A-Za-z0-9 &().,'-]{4,95}?)\s+(?:Lead\s+managers?|Offer\s+document|Red\s+Herring|Draft\s+Red|About|FAQs|Website)\b",
            txt,
        )
        if m_reg:
            reg_clean = _clean_entity(m_reg.group(1))
            if reg_clean:
                rec.registrar = reg_clean

    # Lead managers (reject non-entity FAQ prose)
    if rec.lead_managers:
        rec.lead_managers = [e for e in (_clean_entity(x) for x in rec.lead_managers) if e]
    if not rec.lead_managers:
        m_lm = re.search(
            r"\bLead\s+managers?\s+([A-Z][A-Za-z0-9 &().,'-]{4,180}?)\s+(?:Offer\s+document|Red\s+Herring|Draft\s+Red|About|FAQs|Registrar|Promoters)\b",
            txt,
        )
        if m_lm:
            parts = [_clean_entity(p) for p in re.split(r"\s*,\s*|\s*;\s*", m_lm.group(1))]
            parts = [p for p in parts if p]
            if parts:
                rec.lead_managers = parts[:6]

    # Sector tag if shown (e.g., "MAHARAJA · Packaging · BSE")
    if rec.sector == "Indian Equity":
        m_sec = re.search(r"·\s*([A-Z][A-Za-z &/-]{3,35}?)\s*·\s*(?:NSE|BSE)\b", txt)
        if m_sec and m_sec.group(1).strip().lower() not in {"mainboard", "sme", "open", "closed", "listed", "upcoming"}:
            rec.sector = m_sec.group(1).strip()

    # Listing price fallback for newly listed IPOs
    if rec.status == "LISTED" and rec.actual_listing_price is None:
        m_lp = re.search(r"\bListing\s+price\s*₹\s*([\d,]+(?:\.\d+)?)", txt, flags=re.IGNORECASE)
        if m_lp:
            lp = float(m_lp.group(1).replace(",", ""))
            if lp > 0:
                rec.actual_listing_price = round(lp, 2)

    # Tables fallback (financials, subscription, lot distribution)
    for tbl in soup.find_all("table"):
        hdrs, rows = _parse_table_with_headers(tbl)
        if not hdrs:
            continue
        h0 = hdrs[0]
        h_join = " ".join(hdrs)
        if "₹ crore" in h0 or "crore" in h0:
            last_idx = len(hdrs) - 1
            if last_idx >= 1:
                for r in rows:
                    if len(r) <= last_idx:
                        continue
                    metric = r[0][0].lower()
                    val = _parse_float(r[last_idx][0])
                    if val is None:
                        continue
                    if "revenue" in metric and rec.revenue_latest_cr is None:
                        rec.revenue_latest_cr = round(val, 2)
                    elif ("net profit" in metric or "pat" in metric) and rec.pat_latest_cr is None:
                        rec.pat_latest_cr = round(val, 2)
                    elif "net worth" in metric and rec.net_worth_cr is None:
                        rec.net_worth_cr = round(val, 2)
                if rec.revenue_latest_cr and rec.revenue_latest_cr > 0 and rec.pat_latest_cr is not None and rec.pat_margin_pct is None:
                    rec.pat_margin_pct = round((rec.pat_latest_cr / rec.revenue_latest_cr) * 100.0, 2)
        elif h0 == "day" and "qib" in h_join and "total" in h_join:
            c_qib = _find_col(hdrs, ("qib",))
            c_nii = _find_col(hdrs, ("nii", "hni"))
            c_ret = _find_col(hdrs, ("retail",))
            c_tot = _find_col(hdrs, ("total",))
            if rows:
                last_r = rows[-1]
                is_closed = rec.status in ("CLOSED", "LISTED")
                for attr, ci in (("qib_x", c_qib), ("hni_x", c_nii), ("retail_x", c_ret), ("total_x", c_tot)):
                    if ci is not None and len(last_r) > ci:
                        sv = _parse_sub_x(last_r[ci][0])
                        if sv is not None and sv > 0:
                            cur = getattr(rec, attr)
                            setattr(rec, attr, max(cur, sv) if is_closed else (cur or sv))

    _add_source(rec, "Alphave Details")
    return True


def _enrich_ipo_details(rec: IpoRecord, today: dt.date) -> IpoRecord:
    sess = requests.Session()
    try:
        _enrich_from_ipomaster_detail(rec, sess)
    except Exception:
        pass
    try:
        _enrich_from_alphave_detail(rec, sess, today)
    except Exception:
        pass
    return rec


# ---------------------------------------------------------------------------
# GMP Validation, Deduplication & Consensus
# ---------------------------------------------------------------------------

def _validate_gmp_quote(
    quote: Dict[str, Any],
    rec: IpoRecord,
    now_ist: dt.datetime,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Cross-check GMP quote against issue price, lot size, and % consistency."""
    upper = rec.price_high if rec.price_high > 0 else (rec.price_low if rec.price_low > 0 else float(quote.get("source_price") or 0.0))
    if upper <= 0:
        return False, "missing_issue_price", None

    src_px = quote.get("source_price")
    if src_px and rec.price_high > 0 and abs(float(src_px) - rec.price_high) / rec.price_high > 0.08:
        return False, "price_mismatch", None

    gmp_inr = quote.get("gmp_inr")
    gmp_pct = quote.get("gmp_pct")
    if gmp_inr is None and gmp_pct is not None:
        gmp_inr = round(upper * (float(gmp_pct) / 100.0), 2)
    if gmp_inr is None:
        return False, "missing_gmp", None

    gmp_inr = round(float(gmp_inr), 2)
    computed_pct = round((gmp_inr / upper) * 100.0, 2)

    # Reject insane outliers
    max_abs = max(80.0, upper * 3.0)
    if gmp_inr < -0.85 * upper or gmp_inr > max_abs:
        return False, "outlier", None

    # Guard against scraping reported % mismatch (catches price_high / lot_size / day-of-month bugs!)
    if gmp_pct is not None:
        if abs(float(gmp_pct) - computed_pct) > 2.5:
            return False, "pct_mismatch", None
    else:
        # Without reported %, reject suspicious exact matches with issue price or lot size
        if gmp_inr == round(upper, 2) or (rec.lot_size > 0 and gmp_inr == float(rec.lot_size)):
            return False, "equals_price_or_lot", None

    as_of = str(quote.get("as_of_ist") or now_ist.strftime("%Y-%m-%d %H:%M IST"))
    age_h = _age_hours_ist(as_of, now_ist)
    is_stale = bool(age_h is not None and age_h > GMP_STALE_HOURS)

    implied = round(upper + gmp_inr, 2)
    clean_q: Dict[str, Any] = {
        "source": str(quote.get("source") or "Unofficial Tracker"),
        "source_domain": str(quote.get("source_domain") or ""),
        "tier": str(quote.get("tier") or "unofficial_tracker"),
        "gmp_inr": gmp_inr,
        "gmp_pct": computed_pct,
        "implied_price": implied,
        "vs_retail_pct": _pct_delta(implied, upper),
        "url": str(quote.get("url") or ""),
        "as_of_ist": as_of,
        "timestamp_basis": str(quote.get("timestamp_basis") or "fetch_time"),
        "age_hours": age_h,
        "is_stale": is_stale,
    }
    if quote.get("trend_1d_inr") is not None:
        clean_q["trend_1d_inr"] = float(quote["trend_1d_inr"])
    return True, "ok", clean_q


def _select_newest_gmp_quote(
    quotes: List[Dict[str, Any]],
    upper_price: float,
    fallback_ts: str = "",
) -> Optional[Dict[str, Any]]:
    if not quotes:
        return None
    tier_rank = {"manual_override": 4, "unofficial_tracker": 3, "google_search_ai": 2, "rss_news": 1}
    best: Optional[Dict[str, Any]] = None
    best_key: Tuple[int, int, float, int, int] = (-1, -1, -1.0, -1, -1)
    for idx, q in enumerate(quotes):
        if q.get("gmp_inr") is None and q.get("gmp_pct") is None:
            continue
        is_fresh = 1 if not q.get("is_stale") else 0
        ts_val = _parse_ist_timestamp(str(q.get("as_of_ist") or fallback_ts))
        basis_bonus = 1 if q.get("timestamp_basis") == "source_page" else 0
        t_rank = tier_rank.get(str(q.get("tier") or ""), 0)
        key = (is_fresh, basis_bonus, ts_val, t_rank, -idx)
        if key > best_key:
            best_key = key
            best = q
    if best is None:
        return None
    q_inr = best.get("gmp_inr")
    q_imp = best.get("implied_price")
    if q_imp is None and q_inr is not None and upper_price > 0:
        q_imp = round(upper_price + float(q_inr), 2)
    return {
        "source": best.get("source") or "Unofficial GMP",
        "tier": best.get("tier") or "unofficial_tracker",
        "gmp_inr": q_inr,
        "gmp_pct": best.get("gmp_pct") if best.get("gmp_pct") is not None else _pct_delta(q_inr, upper_price),
        "implied_price": q_imp,
        "vs_retail_pct": _pct_delta(q_imp, upper_price),
        "url": best.get("url") or "",
        "as_of_ist": best.get("as_of_ist") or fallback_ts,
        "timestamp_basis": best.get("timestamp_basis") or "fetch_time",
        "age_hours": best.get("age_hours"),
    }


def _search_google_direct_gmp_with_gemini(
    company: str,
    upper_price: float,
    now_ist: dt.datetime,
) -> List[Dict[str, Any]]:
    """Optional Gemini Google Search grounding fallback when GEMINI_API_KEY is configured."""
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key or upper_price <= 0:
        return []
    prompt = (
        f'Search Google for latest unofficial IPO GMP of "{company}" (issue upper price band: ₹{upper_price}). '
        "Ignore Chittorgarh/InvestorGain/IPOWatch discontinued notices. Use active trackers (ipomaster.net, alphave.in, ipo360.in, ipowiz.in, ipo4u.in). "
        'Return ONLY JSON: {"results":[{"source_name":"...","url":"https://...","gmp_inr":10.5,"gmp_pct":3.96,"article_date":"YYYY-MM-DD HH:MM IST"}]}.'
    )
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={urllib.parse.quote(api_key)}",
            json={
                "tools": [{"google_search": {}}],
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1},
            },
            timeout=15,
        )
        if resp.status_code != 200:
            return []
        parts = resp.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
        raw_txt = "".join(str(p.get("text") or "") for p in parts).strip()
        m_json = re.search(r"\{.*\}", raw_txt, flags=re.DOTALL)
        if not m_json:
            return []
        parsed = json.loads(m_json.group(0))
        out: List[Dict[str, Any]] = []
        for row in (parsed.get("results") or [])[:5]:
            g_inr = _parse_float(row.get("gmp_inr"))
            g_pct = _parse_float(row.get("gmp_pct"))
            if g_inr is None and g_pct is None:
                continue
            ts_raw = str(row.get("article_date") or "")
            ts_ist, ok_ts = _parse_source_timestamp_ist(ts_raw, now_ist)
            src_name = str(row.get("source_name") or "Google Search").strip()
            dom = urllib.parse.urlparse(str(row.get("url") or "")).netloc.lower().replace("www.", "") or src_name.lower()
            out.append({
                "company": company,
                "source_domain": dom,
                "source": f"{src_name} (Search AI)",
                "tier": "google_search_ai",
                "gmp_inr": g_inr,
                "gmp_pct": g_pct,
                "source_price": upper_price,
                "url": str(row.get("url") or ""),
                "as_of_ist": ts_ist if ok_ts else now_ist.strftime("%Y-%m-%d %H:%M IST"),
                "timestamp_basis": "source_page" if ok_ts else "fetch_time",
            })
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# State, Overrides, History & Macro
# ---------------------------------------------------------------------------

def _load_state(out_dir: str) -> Dict[str, IpoRecord]:
    state: Dict[str, IpoRecord] = {}
    state_path = os.path.join(out_dir, "ipos_state.json")
    valid_fields = set(IpoRecord.__dataclass_fields__.keys())
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                raw_list = json.load(f)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict) or not item.get("company"):
                        continue
                    # Drop old headline-junk or undated ghosts immediately on load
                    nm = _clean_company_display_name(str(item["company"]))
                    if not _is_valid_company_name(nm):
                        continue
                    has_any_date = any(_is_iso_date(str(item.get(d) or "")) for d in ("open_date", "close_date", "listing_date"))
                    if not has_any_date:
                        continue
                    filtered = {k: v for k, v in item.items() if k in valid_fields}
                    filtered["company"] = nm
                    filtered["slug"] = _canonical_slug(str(filtered.get("slug") or ""), nm)
                    # Clear legacy unvalidated GMP quotes so fresh validated quotes replace them cleanly
                    filtered["gmp_quotes"] = []
                    filtered["gmp_inr"] = None
                    filtered["gmp_pct"] = None
                    filtered["gmp_implied_price"] = None
                    filtered["gmp_source"] = ""
                    filtered["gmp_updated_at_ist"] = ""
                    filtered["google_search_gmp_results"] = []
                    _upsert_record(state, IpoRecord(**filtered))
        except Exception:
            pass
    return state


def _save_state(out_dir: str, records: List[IpoRecord]) -> None:
    try:
        with open(os.path.join(out_dir, "ipos_state.json"), "w", encoding="utf-8") as f:
            json.dump([asdict(r) for r in records], f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _load_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path: str, data: Any) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def load_ipo_overrides(out_dir: str) -> Dict:
    data = _load_json(os.path.join(out_dir, "ipo_overrides.json"), {})
    if not isinstance(data, dict):
        return {"revision": 0, "updated_by_username": "", "updated_at_ist": "", "overrides": {}}
    overrides = data.get("overrides")
    return {
        "revision": int(_parse_float(data.get("revision")) or 0),
        "updated_by_username": str(data.get("updated_by_username") or "").strip(),
        "updated_at_ist": str(data.get("updated_at_ist") or "").strip(),
        "overrides": overrides if isinstance(overrides, dict) else {},
    }


def _coerce_override_value(field_name: str, val: Any, ref_year: int, ref_date: Optional[dt.date] = None) -> Any:
    int_fields = {"lot_size", "total_applications", "broker_apply", "broker_neutral", "broker_avoid"}
    cr_amount_fields = {
        "issue_size_cr", "fresh_issue_cr", "ofs_cr",
        "revenue_latest_cr", "ebitda_latest_cr", "pat_latest_cr",
        "net_worth_cr", "borrowings_cr",
    }
    mult_fields = {"qib_x", "hni_x", "bhni_x", "shni_x", "retail_x", "total_x"}
    float_fields = {"price_low", "price_high", "face_value", "day1_circuit_band_pct"}
    pct_ratio_fields = {"roe_pct", "roce_pct", "pat_margin_pct"}
    opt_float_fields = {
        "eps_ttm", "pe_pre_ipo", "pe_post_ipo", "peer_pe_median",
        "debt_to_equity", "waca_inr", "actual_listing_price",
        "gmp_inr", "gmp_pct", "gmp_implied_price",
    }
    date_fields = {"open_date", "close_date", "allotment_date", "listing_date"}
    list_fields = {"strengths", "risk_flags", "headlines", "lead_managers"}

    if field_name in int_fields:
        parsed = _parse_float(val)
        if parsed is None or parsed < 0:
            return None
        iv = int(round(parsed))
        if field_name == "lot_size" and not (1 <= iv <= 50000):
            return None
        return iv
    if field_name in cr_amount_fields:
        parsed = _parse_amount_cr(val)
        # Guard against share counts (e.g., 20,408,163) or year-fragment typos (e.g., -26 from 'Jun-26')
        if parsed is None or parsed < 0 or parsed > 200000.0:
            return None
        return parsed
    if field_name in pct_ratio_fields:
        parsed = _parse_float(val)
        if parsed is None or parsed < -100.0 or parsed > 250.0 or parsed == -26.0:
            return None
        return parsed
    if field_name in mult_fields:
        parsed = _parse_float(val)
        if parsed is None or parsed < 0 or parsed > 5000:
            return None
        return parsed
    if field_name in float_fields:
        parsed = _parse_float(val)
        if parsed is None or parsed <= 0:
            return None
        if field_name in {"price_low", "price_high"} and parsed > 50000:
            return None
        if field_name == "face_value" and parsed > 1000:
            return None
        return parsed
    if field_name in opt_float_fields:
        return _parse_float(val)
    if field_name in date_fields:
        s = str(val or "").strip()
        return _parse_date_iso(s, ref_year, ref_date=ref_date) if s and not _is_placeholder(s) else ""
    if field_name in list_fields:
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        return [x.strip() for x in re.split(r"[;\n]+", str(val or "")) if x.strip()]
    if field_name == "status":
        s = str(val or "").strip().upper()
        return s if s in {"UPCOMING", "OPEN", "CLOSED", "LISTED"} else None
    if field_name == "segment":
        s = str(val or "").strip().upper()
        return s if s in {"MAINBOARD", "SME"} else None
    if _is_placeholder(val):
        return None
    return str(val).strip() if val is not None else None


def _has_manual_gmp_override(override_doc: Dict, slug: str) -> bool:
    overrides = override_doc.get("overrides") or {}
    for raw_k, entry in overrides.items():
        if not isinstance(entry, dict):
            continue
        if _canonical_slug(str(entry.get("slug") or raw_k)) != slug:
            continue
        fields = entry.get("fields") or {}
        cleared = set(entry.get("cleared_fields") or [])
        if {"gmp_inr", "gmp_pct", "gmp_source"} & cleared:
            return True
        # Ignore old auto-generated bogus 'Rumours Avg (Unofficial)' entry
        if str(fields.get("gmp_source") or "").strip().lower() == "rumours avg (unofficial)":
            return False
        if any(fields.get(k) not in (None, "") for k in ("gmp_inr", "gmp_pct", "gmp_source")):
            return True
    return False


def apply_ipo_overrides(
    merged_records: Dict[str, IpoRecord],
    override_doc: Dict,
    ref_year: int,
    today: Optional[dt.date] = None,
) -> Dict[str, Any]:
    overrides_map = override_doc.get("overrides") or {}
    revision = int(override_doc.get("revision") or 0)
    updated_by = str(override_doc.get("updated_by_username") or "")
    updated_at = str(override_doc.get("updated_at_ist") or "")
    today_iso = today.strftime("%Y-%m-%d") if today else ""

    allowed_fields = set(IpoRecord.__dataclass_fields__.keys()) - {
        "slug", "override_applied", "override_revision", "override_by",
        "override_updated_at_ist", "override_fields_used", "sources_used", "gmp_quotes",
    }
    reset_defaults = {
        "price_low": 0.0, "price_high": 0.0, "lot_size": 0, "issue_size_cr": 0.0,
        "fresh_issue_cr": 0.0, "ofs_cr": 0.0, "open_date": "", "close_date": "",
        "allotment_date": "", "listing_date": "", "registrar": "", "eps_ttm": None,
        "pe_pre_ipo": None, "pe_post_ipo": None, "peer_pe_median": None, "roe_pct": None,
        "roce_pct": None, "debt_to_equity": None, "revenue_latest_cr": None,
        "ebitda_latest_cr": None, "pat_latest_cr": None, "pat_margin_pct": None,
        "net_worth_cr": None, "borrowings_cr": None, "waca_inr": None,
        "qib_x": 0.0, "hni_x": 0.0, "bhni_x": 0.0, "shni_x": 0.0, "retail_x": 0.0,
        "total_x": 0.0, "total_applications": 0, "broker_apply": 0, "broker_neutral": 0,
        "broker_avoid": 0, "strengths": [], "risk_flags": [], "actual_listing_price": None,
        "gmp_inr": None, "gmp_pct": None, "gmp_implied_price": None,
        "gmp_source": "", "gmp_updated_at_ist": "",
    }

    applied_slugs: List[str] = []
    for raw_slug, entry in overrides_map.items():
        if not isinstance(entry, dict):
            continue
        slug = _canonical_slug(str(entry.get("slug") or raw_slug))
        if not slug:
            continue
        match_key = _find_matching_key(merged_records, slug.replace("-", " "))
        if match_key is None:
            company_name = str((entry.get("fields") or {}).get("company") or entry.get("company") or slug.replace("-", " ").title())
            if not _is_valid_company_name(company_name):
                continue
            merged_records[slug] = IpoRecord(slug=slug, company=company_name)
            match_key = slug

        rec = merged_records[match_key]
        explicit_fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        cleared_fields = entry.get("cleared_fields") if isinstance(entry.get("cleared_fields"), list) else []
        used_keys = list(rec.override_fields_used)

        for c_key in cleared_fields:
            ck = str(c_key).strip()
            if ck in reset_defaults:
                setattr(rec, ck, reset_defaults[ck])
                used_keys.append(f"cleared:{ck}")

        # Skip auto-saved bogus 'Rumours Avg (Unofficial)' GMP overrides
        skip_gmp = str(explicit_fields.get("gmp_source") or "").strip().lower() == "rumours avg (unofficial)"
        verified_rhp_fields = {
            "face_value", "eps_ttm", "pe_pre_ipo", "pe_post_ipo", "peer_pe_median",
            "roe_pct", "roce_pct", "debt_to_equity", "revenue_latest_cr", "ebitda_latest_cr",
            "pat_latest_cr", "pat_margin_pct", "net_worth_cr", "borrowings_cr",
            "issue_size_cr", "fresh_issue_cr", "ofs_cr", "lot_size",
        }

        for k, v in explicit_fields.items():
            if k not in allowed_fields:
                continue
            if skip_gmp and k in {"gmp_inr", "gmp_pct", "gmp_implied_price", "gmp_source"}:
                continue
            # Keep verified live RHP numbers intact when already populated by detail-page enrichment
            if rec.detail_enriched and k in verified_rhp_fields and getattr(rec, k) not in (None, 0, 0.0):
                continue
            # Preserve already-fetched real issue size if override value looks like share count
            if k in {"issue_size_cr", "fresh_issue_cr", "ofs_cr"} and getattr(rec, k) > 0:
                fv = _parse_float(v)
                if fv is not None and fv > 200000:
                    continue
            if v is None:
                if k in reset_defaults:
                    setattr(rec, k, reset_defaults[k])
                    used_keys.append(k)
                continue
            coerced = _coerce_override_value(k, v, ref_year, ref_date=today)
            if coerced is not None:
                # Never overwrite verified live actual_listing_price with empty
                if k == "actual_listing_price" and not coerced:
                    continue
                setattr(rec, k, coerced)
                used_keys.append(k)

        if rec.price_high > 0 and rec.price_low == 0:
            rec.price_low = rec.price_high
        if rec.issue_size_cr == 0 and (rec.fresh_issue_cr > 0 or rec.ofs_cr > 0):
            rec.issue_size_cr = round(rec.fresh_issue_cr + rec.ofs_cr, 2)
        if today_iso:
            rec.status = _infer_status(
                rec.open_date, rec.close_date, rec.listing_date, today_iso,
                raw_status=rec.status,
                has_listing_price=bool(rec.actual_listing_price and rec.actual_listing_price > 0),
            )

        rec.override_applied = True
        rec.override_revision = revision
        rec.override_by = updated_by
        rec.override_updated_at_ist = updated_at
        rec.override_fields_used = sorted(set(used_keys))
        _add_source(rec, "Manual Override (ipo_overrides.json)")
        if match_key not in applied_slugs:
            applied_slugs.append(match_key)

    return {
        "file": "output/ipo_overrides.json",
        "revision": revision,
        "updated_by_username": updated_by,
        "updated_at_ist": updated_at,
        "applied_count": len(applied_slugs),
        "applied_slugs": applied_slugs,
    }


def _should_keep_in_lifecycle(rec: IpoRecord, today: dt.date, is_seen_live: bool) -> bool:
    today_iso = today.strftime("%Y-%m-%d")
    has_list_px = rec.actual_listing_price is not None and rec.actual_listing_price > 0
    rec.status = _infer_status(
        rec.open_date, rec.close_date, rec.listing_date, today_iso,
        raw_status=rec.status, has_listing_price=has_list_px,
    )
    if not _is_valid_company_name(rec.company):
        return False

    # Never keep undated ghosts not backed by a live structured listing
    has_any_date = any(_is_iso_date(d) for d in (rec.open_date, rec.close_date, rec.listing_date))
    if not has_any_date:
        return False

    if rec.status == "LISTED":
        list_date_obj: Optional[dt.date] = None
        if _is_iso_date(rec.listing_date):
            list_date_obj = dt.date.fromisoformat(rec.listing_date)
        elif _is_iso_date(rec.close_date):
            list_date_obj = dt.date.fromisoformat(rec.close_date) + dt.timedelta(days=4)
        if list_date_obj is not None:
            days_old = (today - list_date_obj).days
            rec.days_since_listing = max(0, days_old)
            rec.auto_remove_on_date = (list_date_obj + dt.timedelta(days=LISTED_RETENTION_DAYS)).strftime("%Y-%m-%d")
            if days_old > LISTED_RETENTION_DAYS:
                return False
        rec.prediction_active = False
        rec.awaiting_listing = False
        return True

    if rec.status == "CLOSED":
        rec.awaiting_listing = True
        rec.prediction_active = True
        if _is_iso_date(rec.close_date):
            age_closed = (today - dt.date.fromisoformat(rec.close_date)).days
            if age_closed > CLOSED_STALE_DAYS:
                return False
        return True

    if rec.status == "UPCOMING":
        # Must have a real future open date (never show undated/past IPOs under UPCOMING)
        if not _is_iso_date(rec.open_date) or rec.open_date <= today_iso:
            return False
        rec.awaiting_listing = False
        rec.prediction_active = True
        rec.confirmed_dates = True
        return True

    # OPEN
    rec.awaiting_listing = False
    rec.prediction_active = True
    rec.confirmed_dates = _is_iso_date(rec.open_date)
    return is_seen_live or (_is_iso_date(rec.close_date) and rec.close_date >= today_iso)


def _yf_pct_change(symbol: str, period: str = "5d") -> Tuple[Optional[float], Optional[float]]:
    try:
        import yfinance as yf
        hist = yf.Ticker(symbol).history(period=period, interval="1d", timeout=5)
        if hist is not None and len(hist) >= 2:
            closes = hist["Close"].dropna().tolist()
            last_val = round(float(closes[-1]), 2)
            pct = round(((closes[-1] - closes[0]) / closes[0]) * 100.0, 2) if closes[0] else 0.0
            return last_val, pct
    except Exception:
        pass
    return None, None


def fetch_macro_regime() -> Dict[str, Any]:
    nifty_last, nifty_5d = _yf_pct_change("^NSEI", "5d")
    _, nifty_1m = _yf_pct_change("^NSEI", "1mo")
    vix_last, vix_5d = _yf_pct_change("^INDIAVIX", "5d")
    usdinr_last, usdinr_5d = _yf_pct_change("INR=X", "5d")
    brent_last, brent_5d = _yf_pct_change("BZ=F", "5d")
    us10y_last, us10y_5d = _yf_pct_change("^TNX", "5d")

    bias = 0.0
    if nifty_5d is not None:
        bias += nifty_5d * 0.55
    if nifty_1m is not None:
        bias += max(-3.0, min(3.0, nifty_1m * 0.18))
    if vix_last is not None:
        if vix_last >= 22.0:
            bias -= 3.5
        elif vix_last >= 18.0:
            bias -= 1.5
        elif vix_last <= 13.5:
            bias += 1.2
    if brent_5d is not None and brent_5d >= 6.0:
        bias -= 1.2
    if us10y_5d is not None and us10y_5d >= 5.0:
        bias -= 0.8

    return {
        "nifty_last": nifty_last,
        "nifty_5d_pct": nifty_5d or 0.0,
        "nifty_1m_pct": nifty_1m or 0.0,
        "india_vix": vix_last,
        "india_vix_5d_pct": vix_5d or 0.0,
        "usdinr": usdinr_last,
        "usdinr_5d_pct": usdinr_5d or 0.0,
        "brent_usd": brent_last,
        "brent_5d_pct": brent_5d or 0.0,
        "us10y_yield": us10y_last,
        "us10y_5d_pct": us10y_5d or 0.0,
        "computed_macro_bias_pct": round(max(-8.0, min(8.0, bias)), 2),
    }


def fetch_ipo_news_headlines(rec: IpoRecord, now_ist: dt.datetime) -> IpoRecord:
    """Attach recent news headlines strictly to already-verified IPOs (never creates records or overrides price)."""
    q = urllib.parse.quote(f'"{rec.company}" IPO subscription OR allotment OR listing')
    url = f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
    headlines: List[str] = []
    resp = _safe_get(url, timeout=6)
    if resp is not None:
        try:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:6]:
                t_el = item.find("title")
                p_el = item.find("pubDate")
                if t_el is None or not t_el.text:
                    continue
                title = _clean_html(t_el.text)
                age_tag = "recent"
                if p_el is not None and p_el.text:
                    try:
                        parsed = email.utils.parsedate_to_datetime(p_el.text)
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=dt.timezone.utc)
                        age_h = max(0.0, (now_ist - parsed.astimezone(IST)).total_seconds() / 3600.0)
                        age_tag = f"{age_h:.1f}h ago"
                    except Exception:
                        pass
                headlines.append(f"[Google News · {age_tag}] {title}")
        except Exception:
            pass
    rec.headlines = headlines[:5]
    return rec


def fetch_actual_listing_price_if_listed(rec: IpoRecord, today: dt.date) -> IpoRecord:
    today_iso = today.strftime("%Y-%m-%d")
    is_due = (rec.actual_listing_price is not None and rec.actual_listing_price > 0) or (
        _is_iso_date(rec.listing_date) and today_iso >= rec.listing_date
    )
    if not is_due:
        return rec
    if rec.actual_listing_price is None:
        try:
            import yfinance as yf
            base_sym = re.sub(r"\b(limited|ltd|india|industries|technologies|systems)\b", "", rec.company.lower())
            sym_clean = re.sub(r"[^a-z0-9]+", "", base_sym).upper()
            for suffix in (".NS", ".BO"):
                if not sym_clean:
                    break
                hist = yf.Ticker(f"{sym_clean}{suffix}").history(period="5d", interval="1d", timeout=5)
                if hist is not None and len(hist) > 0:
                    px = float(hist["Close"].dropna().iloc[-1])
                    if px > 0:
                        rec.actual_listing_price = round(px, 2)
                        _add_source(rec, f"yfinance ({suffix})")
                        break
        except Exception:
            pass
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if rec.actual_listing_price and upper > 0:
        rec.actual_listing_gain_pct = round(((rec.actual_listing_price - upper) / upper) * 100.0, 2)
        rec.status = "LISTED"
    return rec


def compute_lot_and_qib_tables(rec: IpoRecord) -> IpoRecord:
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if upper > 0 and rec.lot_size > 0:
        lot_amt = round(upper * rec.lot_size, 2)
        min_lots_retail = 2 if (rec.segment == "SME" and lot_amt < 200000.0) else 1
        shni_lots = max(min_lots_retail + 1, math.ceil(200001.0 / lot_amt))
        bhni_lots = max(shni_lots + 1, math.ceil(1000001.0 / lot_amt))
        if not rec.lot_distribution:
            rec.lot_distribution = {
                "retail": {
                    "min_lots": min_lots_retail,
                    "min_shares": rec.lot_size * min_lots_retail,
                    "min_amount_inr": round(lot_amt * min_lots_retail, 2),
                },
                "shni_2l_to_10l": {
                    "min_lots": shni_lots,
                    "min_shares": shni_lots * rec.lot_size,
                    "min_amount_inr": round(shni_lots * lot_amt, 2),
                },
                "bhni_10l_plus": {
                    "min_lots": bhni_lots,
                    "min_shares": bhni_lots * rec.lot_size,
                    "min_amount_inr": round(bhni_lots * lot_amt, 2),
                },
            }
        eff_qib_x = max(1.0, min(rec.qib_x, 500.0))
        rec.qib_interest_cost_per_share = {
            f"{rate}%": round(upper * (rate / 100.0) * (7.0 / 365.0) * eff_qib_x, 2)
            for rate in (7, 8, 9, 10, 11, 12)
        }
    if rec.issue_size_cr > 0:
        rec.day1_circuit_band_pct = 5.0 if rec.issue_size_cr <= 250.0 else 20.0
    if rec.segment == "MAINBOARD" and not rec.reservation_breakup:
        rec.reservation_breakup = {"Anchor": "30.00%", "QIB": "20.00%", "HNI": "15.00%", "Retail": "35.00%"}
    return rec


def _bidding_day_number(rec: IpoRecord, today: dt.date) -> int:
    if rec.status == "CLOSED":
        return 4
    if rec.status == "UPCOMING":
        return 0
    if _is_iso_date(rec.open_date):
        try:
            d = (today - dt.date.fromisoformat(rec.open_date)).days + 1
            return max(1, min(d, 3))
        except Exception:
            pass
    return 2


def estimate_pre_open_listing_price(
    rec: IpoRecord,
    today: dt.date,
    macro_bias_pct: float = 0.0,
    open_pipeline_cr: float = 0.0,
    recent_listing_avg_pct: float = 0.0,
    prev_entry: Optional[Dict[str, Any]] = None,
) -> IpoRecord:
    """
    Calibrated dynamic listing-price model:
    1) Segment-aware (SME vs Mainboard) Peer Valuation + Quality + Institutional Demand + Macro estimate
       (prevents small-base SME ROE/peer-multiple inflation and penalizes retail-only traps with weak QIB)
    2) Reliability-weighted blend with verified, fresh, agreeing multi-source live GMP
    3) Tracks delta vs previous run so changing data visibly updates the projection.
    """
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if upper <= 0:
        return rec

    is_sme = rec.segment == "SME"
    basis = ["Upper Band"]

    # 1. Segment-aware Peer P/E valuation adjustment (capped tighter on SME; demand-gated below 5x)
    pe_adj = 0.0
    has_pe_anchor = False
    if rec.peer_pe_median and rec.peer_pe_median > 0 and (
        (rec.pe_post_ipo and rec.pe_post_ipo > 0) or (rec.eps_ttm and rec.eps_ttm > 0)
    ):
        has_pe_anchor = True
        eff_pe = rec.pe_post_ipo if (rec.pe_post_ipo and rec.pe_post_ipo > 0) else (upper / float(rec.eps_ttm))
        disc = 0.58 if is_sme else 0.72
        if rec.issue_size_cr > 0 and rec.ofs_cr >= 0.85 * rec.issue_size_cr:
            disc -= 0.05
        ratio = (rec.peer_pe_median * disc) / eff_pe if eff_pe > 0 else 1.0
        pe_cap = 0.06 if is_sme else 0.12
        pe_slope = 0.12 if is_sme else 0.22
        pe_adj = max(-0.10, min(pe_cap, (ratio - 1.0) * pe_slope))
        if rec.total_x < 5.0 and pe_adj > 0:
            pe_adj = min(pe_adj, 0.02)
        basis.append(f"Peer P/E {rec.peer_pe_median:.1f}x")

    # 2. Quality adjustment (muted on SME because tiny bases inflate ROE)
    quality_adj = 0.0
    if rec.issue_size_cr > 0 and rec.fresh_issue_cr > 0:
        quality_adj += ((rec.fresh_issue_cr / rec.issue_size_cr) - 0.50) * 0.04
    elif rec.issue_size_cr > 0 and rec.ofs_cr >= 0.95 * rec.issue_size_cr:
        quality_adj -= 0.02
    if rec.roe_pct is not None and -50.0 <= rec.roe_pct <= 150.0:
        roe_scale = 0.0008 if is_sme else 0.0020
        roe_cap = 0.04 if is_sme else 0.06
        quality_adj += max(-0.04, min(roe_cap, (rec.roe_pct - 18.0) * roe_scale))
    if rec.debt_to_equity is not None and rec.debt_to_equity > 1.5:
        quality_adj -= 0.03
    quality_adj -= min(0.12, 0.03 * len(rec.risk_flags))

    # 3. Broker consensus
    total_reviews = rec.broker_apply + rec.broker_avoid
    broker_adj = ((rec.broker_apply - rec.broker_avoid) / total_reviews) * 0.06 if total_reviews > 0 else 0.0

    # 4. Institutional-anchored demand curve (log-scaled; penalizes retail-only SME frenzy without QIB)
    bid_day = _bidding_day_number(rec, today)
    eff_hni = rec.hni_x if rec.hni_x > 0 else (round((rec.bhni_x * 2.0 + rec.shni_x) / 3.0, 2) if (rec.bhni_x or rec.shni_x) else 0.0)
    retail_frenzy_trap = (rec.qib_x < 1.0 and rec.retail_x >= 10.0)
    demand_adj = 0.0
    if rec.total_x > 0 or rec.qib_x > 0 or eff_hni > 0 or rec.retail_x > 0:
        qib_sig = math.log1p(max(0.0, rec.qib_x))
        hni_sig = math.log1p(max(0.0, eff_hni))
        tot_sig = math.log1p(max(0.0, rec.total_x))
        if is_sme:
            raw_demand = -0.055 + 0.014 * qib_sig + 0.016 * tot_sig
            if retail_frenzy_trap:
                raw_demand -= 0.14  # classic SME retail-only hype trap without QIB backing
                basis.append("Low QIB Trap Risk")
            elif rec.qib_x < 1.5 and rec.total_x < 5.0:
                raw_demand -= 0.03
            elif rec.retail_x < 1.0 and rec.total_x < 10.0:
                raw_demand -= 0.05
        else:
            raw_demand = -0.075 + 0.046 * qib_sig + 0.016 * hni_sig + 0.014 * tot_sig
            if rec.qib_x < 2.0 and rec.total_x < 3.0:
                raw_demand -= 0.04
            elif rec.retail_x < 1.0 and rec.qib_x < 10.0:
                raw_demand -= 0.03
            elif retail_frenzy_trap:
                raw_demand -= 0.08
                basis.append("Low QIB Warning")

        # Early bidding-day damping (Day-1 books naturally lag final institutional bids)
        if bid_day == 1:
            raw_demand = max(0.0 if rec.total_x < 1.5 else raw_demand, raw_demand * 0.50)
        elif rec.status == "CLOSED" and rec.total_x < 1.0:
            raw_demand -= 0.04
        elif rec.status == "CLOSED" and rec.total_x < 2.0:
            raw_demand -= 0.015

        # Large-issue dampener (mega mainboard issues move less in % than mid/small issues)
        if rec.issue_size_cr >= 2000.0 and raw_demand > 0.15:
            raw_demand *= 0.85

        demand_adj = max(-0.18, min(0.45, raw_demand))
        if rec.qib_x >= 1.0:
            basis.append(f"QIB {rec.qib_x:.1f}x")
        if rec.total_x > 0:
            basis.append(f"Sub {rec.total_x:.2f}x")

    # Dampen valuation/quality upside when live total demand is weak
    if rec.total_x > 0 and rec.total_x < 3.0 and (pe_adj + quality_adj) > 0:
        pe_adj *= 0.25
        quality_adj *= 0.25

    congestion_adj = -0.025 if open_pipeline_cr >= 8000.0 else (-0.01 if open_pipeline_cr >= 4000.0 else 0.0)
    peer_list_adj = max(-0.04, min(0.04, (recent_listing_avg_pct / 100.0) * 0.18))
    total_macro_adj = (macro_bias_pct / 100.0) + congestion_adj + peer_list_adj

    rec.quality_adj_pct = round((quality_adj + pe_adj) * 100.0, 2)
    rec.broker_adj_pct = round(broker_adj * 100.0, 2)
    rec.demand_adj_pct = round(demand_adj * 100.0, 2)
    rec.macro_regime_adj_pct = round(total_macro_adj * 100.0, 2)

    fund_pct = max(-0.22, min(0.55, pe_adj + quality_adj + broker_adj + demand_adj + total_macro_adj))
    fund_base = upper * (1.0 + fund_pct)
    rec.fundamental_expected_listing_base = round(fund_base, 2)
    rec.fundamental_gain_pct_base = round(((fund_base - upper) / upper) * 100.0, 2)

    # Reliability-weighted blend with verified, fresh, agreeing multi-source live GMP
    gmp_weight = 0.0
    if rec.gmp_inr is not None and rec.gmp_fresh_source_count > 0:
        if rec.gmp_fresh_source_count >= 3:
            gmp_weight = 0.72
        elif rec.gmp_fresh_source_count == 2:
            gmp_weight = 0.62
        else:
            gmp_weight = 0.45
        if rec.status == "CLOSED":
            gmp_weight = min(0.80, gmp_weight + 0.08)  # Grey market post-close incorporates full final QIB/NII book
        if bid_day == 1 and rec.gmp_inr == 0.0:
            gmp_weight *= 0.50  # Early Day-1 ₹0 GMP can lag initial interest
        if rec.gmp_spread_inr > 0.15 * upper:
            gmp_weight *= 0.55  # Reduce weight sharply when trackers disagree
        if retail_frenzy_trap and rec.gmp_inr > 0:
            gmp_weight *= 0.85  # Be slightly more cautious when GMP stays hot without QIB backing
        gmp_weight = round(gmp_weight, 2)

    if gmp_weight > 0 and rec.gmp_implied_price is not None:
        blended_base = (1.0 - gmp_weight) * fund_base + gmp_weight * rec.gmp_implied_price
        rec.prediction_mode = "Combined (Calibrated Fundamentals + Demand + Live GMP)"
        basis.append(f"GMP {rec.gmp_pct:+.1f}% ({rec.gmp_fresh_source_count} src, w={int(gmp_weight * 100)}%)")
    else:
        blended_base = fund_base
        rec.prediction_mode = "Calibrated Fundamentals + Demand Only"

    rec.gmp_weight_used = gmp_weight
    blended_base = max(upper * 0.72, blended_base)

    # Uncertainty spread shrinks as more data arrives (CLOSED + agreeing multi-source GMP = tightest range)
    spread = 0.12 if rec.status != "CLOSED" else 0.075
    if rec.gmp_fresh_source_count >= 3 and rec.gmp_spread_inr <= 0.10 * upper:
        spread -= 0.02
    elif rec.gmp_fresh_source_count >= 1:
        spread -= 0.008
    if is_sme:
        spread += 0.03
    if retail_frenzy_trap:
        spread += 0.04
    spread = max(0.05, min(0.20, spread))

    rec.expected_listing_bear = round(max(upper * 0.68, blended_base * (1.0 - spread)), 2)
    rec.expected_listing_base = round(blended_base, 2)
    rec.expected_listing_bull = round(blended_base * (1.0 + spread), 2)
    rec.expected_gain_pct_base = round(((rec.expected_listing_base - upper) / upper) * 100.0, 2)

    if rec.lot_size > 0:
        gain_per_sh = rec.expected_listing_base - upper
        ret_sh = rec.lot_distribution.get("retail", {}).get("min_shares", rec.lot_size)
        shni_sh = rec.lot_distribution.get("shni_2l_to_10l", {}).get("min_shares", rec.lot_size * 14)
        rec.expected_retail_lot_gain_inr = round(gain_per_sh * ret_sh, 2)
        rec.expected_shni_lot_gain_inr = round(gain_per_sh * shni_sh, 2)

    conf = 42.0
    if has_pe_anchor:
        conf += 8.0
    if rec.total_x > 0:
        conf += 12.0
    if rec.qib_x > 0:
        conf += 8.0
    if rec.status == "CLOSED":
        conf += 10.0
    if rec.gmp_fresh_source_count >= 3:
        conf += 12.0
    elif rec.gmp_fresh_source_count >= 1:
        conf += 6.0
    if rec.gmp_spread_inr > 0.15 * upper:
        conf -= 8.0
    if retail_frenzy_trap:
        conf -= 8.0
    rec.confidence_pct = round(max(28.0, min(92.0, conf)), 1)
    rec.pricing_basis = " · ".join(basis + (["Override"] if rec.override_applied else []))

    # Compute change vs previous run snapshot
    if prev_entry and prev_entry.get("expected_listing_base") is not None:
        prev_px = float(prev_entry["expected_listing_base"])
        rec.prev_expected_listing_base = round(prev_px, 2)
        delta = round(rec.expected_listing_base - prev_px, 2)
        rec.expected_listing_delta_inr = delta
        rec.expected_listing_delta_pct = round((delta / prev_px) * 100.0, 2) if prev_px > 0 else None
        if abs(delta) < 0.25:
            rec.prediction_change_trend = "UNCHANGED"
        else:
            rec.prediction_change_trend = "UP" if delta > 0 else "DOWN"
    else:
        rec.prediction_change_trend = "NEW"
    return rec


def _attach_retail_deltas(rec_dict: Dict[str, Any], fallback_ts: str = "") -> Dict[str, Any]:
    retail_price = float(rec_dict.get("price_high") or rec_dict.get("price_low") or 0.0)
    rec_dict["retail_cutoff_price"] = retail_price if retail_price > 0 else None
    rec_dict["model_bear_vs_retail_pct"] = _pct_delta(rec_dict.get("expected_listing_bear"), retail_price)
    rec_dict["model_base_vs_retail_pct"] = _pct_delta(rec_dict.get("expected_listing_base"), retail_price)
    rec_dict["model_bull_vs_retail_pct"] = _pct_delta(rec_dict.get("expected_listing_bull"), retail_price)
    rec_dict["fundamental_base_vs_retail_pct"] = _pct_delta(rec_dict.get("fundamental_expected_listing_base"), retail_price)
    rec_dict["gmp_implied_vs_retail_pct"] = _pct_delta(rec_dict.get("gmp_implied_price"), retail_price)
    rec_dict["actual_vs_retail_pct"] = _pct_delta(rec_dict.get("actual_listing_price"), retail_price)

    act_px = rec_dict.get("actual_listing_price")
    if act_px is not None and retail_price > 0:
        diff_inr = round(float(act_px) - retail_price, 2)
        gain_pct = round((diff_inr / retail_price) * 100.0, 2)
        rec_dict["actual_listing_gain_pct"] = gain_pct
        rec_dict["actual_vs_retail_pct"] = gain_pct
        rec_dict["actual_listing_diff_inr"] = diff_inr
        if abs(diff_inr) < 0.05:
            direction = "FLAT"
        else:
            direction = "ABOVE" if diff_inr > 0 else "BELOW"
        rec_dict["actual_listing_direction"] = direction

        lot_dist = rec_dict.get("lot_distribution") or {}
        ret_sh = int((lot_dist.get("retail") or {}).get("min_shares") or rec_dict.get("lot_size") or 0)
        shni_sh = int((lot_dist.get("shni_2l_to_10l") or {}).get("min_shares") or 0)
        ret_gain = round(diff_inr * ret_sh, 2) if ret_sh > 0 else None
        shni_gain = round(diff_inr * shni_sh, 2) if shni_sh > 0 else None
        rec_dict["actual_retail_lot_gain_inr"] = ret_gain
        rec_dict["actual_shni_lot_gain_inr"] = shni_gain

        lot_txt = f" · {ret_gain:+,.2f} per retail lot ({ret_sh} sh)" if ret_gain is not None else ""
        rec_dict["actual_listing_summary"] = (
            f"Listed at ₹{float(act_px):.2f} ({diff_inr:+.2f} / {gain_pct:+.2f}% {direction} "
            f"retail cut-off ₹{retail_price:.2f}{lot_txt})"
        )

        fgmp = rec_dict.get("final_gmp_pct_before_listing")
        if fgmp is not None:
            rec_dict["gmp_vs_actual_gap_pct"] = round(gain_pct - float(fgmp), 2)

    # Additive conviction & probability signals for Pulse UI
    qib_v = float(rec_dict.get("qib_x") or 0.0)
    ret_v = float(rec_dict.get("retail_x") or 0.0)
    rec_dict["retail_frenzy_warning"] = bool(qib_v < 1.0 and ret_v >= 10.0)

    conf_v = float(rec_dict.get("confidence_pct") or 0.0)
    if conf_v >= 78.0:
        rec_dict["pricing_conviction"] = "HIGH"
    elif conf_v >= 60.0:
        rec_dict["pricing_conviction"] = "MEDIUM"
    else:
        rec_dict["pricing_conviction"] = "LOW"

    base_pct = rec_dict.get("model_base_vs_retail_pct")
    bear_px = rec_dict.get("expected_listing_bear")
    bull_px = rec_dict.get("expected_listing_bull")
    if base_pct is not None and retail_price > 0:
        half_spread = 8.0
        if bear_px is not None and bull_px is not None and float(bull_px) > float(bear_px):
            half_spread = ((float(bull_px) - float(bear_px)) / 2.0 / retail_price) * 100.0
        scale = max(4.0, half_spread)
        prob = 100.0 / (1.0 + math.exp(-max(-20.0, min(20.0, float(base_pct) / scale))))
        rec_dict["listing_gain_probability_pct"] = round(max(5.0, min(95.0, prob)), 1)
    else:
        rec_dict["listing_gain_probability_pct"] = None

    # Freshest live source timestamp across GMP and subscription
    ts_candidates = [
        str(rec_dict.get("newest_gmp_updated_at_ist") or ""),
        str(rec_dict.get("gmp_updated_at_ist") or ""),
        str(rec_dict.get("subscription_updated_at_ist") or ""),
        fallback_ts,
    ]
    ts_candidates = [t for t in ts_candidates if t]
    if ts_candidates:
        ts_candidates.sort(key=lambda t: -_parse_ist_timestamp(t))
        rec_dict["data_last_updated_ist"] = ts_candidates[0]
    return rec_dict


def _compute_model_accuracy_summary(
    records_out: List[Dict[str, Any]],
    benchmark: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Backtests calibrated fundamental, final-GMP, and blended estimates against recently listed IPOs."""
    bench_gmp_by_key: Dict[str, float] = {}
    for b in benchmark:
        key = re.sub(r"[^a-z0-9]", "", str(b.get("company") or "").lower())
        fg = b.get("final_gmp_pct")
        if key and fg is not None:
            bench_gmp_by_key[key] = float(fg)

    fund_errs: List[float] = []
    gmp_errs: List[float] = []
    blend_errs: List[float] = []
    fund_dir_ok = 0
    gmp_dir_ok = 0
    blend_dir_ok = 0
    n_fund = 0
    n_gmp = 0

    for r in records_out:
        if r.get("status") != "LISTED":
            continue
        act_pct = r.get("actual_listing_gain_pct")
        if act_pct is None:
            continue
        act_pct = float(act_pct)
        act_pos = act_pct > 0

        fund_pct = r.get("fundamental_base_vs_retail_pct")
        if fund_pct is not None:
            fp = float(fund_pct)
            fund_errs.append(abs(fp - act_pct))
            if (fp > 0) == act_pos:
                fund_dir_ok += 1
            n_fund += 1

        key = re.sub(r"[^a-z0-9]", "", str(r.get("company") or "").lower())
        fg = r.get("final_gmp_pct_before_listing")
        if fg is None and key in bench_gmp_by_key:
            fg = bench_gmp_by_key[key]
        if fg is not None:
            gp = float(fg)
            gmp_errs.append(abs(gp - act_pct))
            if (gp > 0) == act_pos:
                gmp_dir_ok += 1
            n_gmp += 1
            if fund_pct is not None:
                frenzy = bool(r.get("retail_frenzy_warning"))
                w_gmp = 0.72 * (0.85 if frenzy else 1.0)
                bp = (1.0 - w_gmp) * float(fund_pct) + w_gmp * gp
                blend_errs.append(abs(bp - act_pct))
                if (bp > 0) == act_pos:
                    blend_dir_ok += 1

    n_blend = len(blend_errs)
    return {
        "sample_size": n_fund,
        "gmp_sample_size": n_gmp,
        "fundamental_mae_pct": round(statistics.mean(fund_errs), 2) if fund_errs else None,
        "gmp_only_mae_pct": round(statistics.mean(gmp_errs), 2) if gmp_errs else None,
        "blended_mae_pct": round(statistics.mean(blend_errs), 2) if blend_errs else None,
        "fundamental_direction_acc_pct": round((fund_dir_ok / n_fund) * 100.0, 1) if n_fund else None,
        "gmp_direction_acc_pct": round((gmp_dir_ok / n_gmp) * 100.0, 1) if n_gmp else None,
        "blended_direction_acc_pct": round((blend_dir_ok / n_blend) * 100.0, 1) if n_blend else None,
    }


def _build_gmp_rumours_payload(
    records: List[Dict[str, Any]],
    source_health: Dict[str, Any],
    now_ist_str: str,
) -> Dict[str, Any]:
    by_ipo: Dict[str, Dict[str, Any]] = {}
    source_rollup: Dict[str, Dict[str, Any]] = {}

    for rec in records:
        canon_slug = rec["slug"]
        upper = float(rec.get("price_high") or rec.get("price_low") or 0.0)
        quotes = list(rec.get("gmp_quotes") or [])
        if not quotes and rec.get("gmp_inr") is None:
            continue

        for q in quotes:
            s_name = q["source"]
            bucket = source_rollup.setdefault(
                s_name,
                {"source": s_name, "tier": q.get("tier", "unofficial_tracker"), "count": 0, "gmp_values": [], "latest_ts": ""},
            )
            bucket["count"] += 1
            if q.get("gmp_inr") is not None:
                bucket["gmp_values"].append(float(q["gmp_inr"]))
            q_ts = str(q.get("as_of_ist") or "")
            if _parse_ist_timestamp(q_ts) > _parse_ist_timestamp(bucket["latest_ts"]):
                bucket["latest_ts"] = q_ts

        inr_vals = [float(q["gmp_inr"]) for q in quotes if q.get("gmp_inr") is not None and not q.get("is_stale")]
        pct_vals = [float(q["gmp_pct"]) for q in quotes if q.get("gmp_pct") is not None and not q.get("is_stale")]
        imp_vals = [float(q["implied_price"]) for q in quotes if q.get("implied_price") is not None and not q.get("is_stale")]
        newest_quote = _select_newest_gmp_quote(quotes, upper, now_ist_str)
        med_imp = round(statistics.median(imp_vals), 2) if imp_vals else None

        by_ipo[canon_slug] = {
            "slug": canon_slug,
            "company": rec["company"],
            "status": rec["status"],
            "price_high": upper,
            "retail_cutoff_price": upper if upper > 0 else None,
            "model_base_price": rec.get("expected_listing_base"),
            "model_base_vs_retail_pct": _pct_delta(rec.get("expected_listing_base"), upper),
            "fundamental_base_price": rec.get("fundamental_expected_listing_base"),
            "gmp_trend_1d_inr": rec.get("gmp_trend_1d_inr"),
            "newest": newest_quote,
            "google_search_results": list(rec.get("google_search_gmp_results") or []),
            "quotes": quotes,
            "stats": {
                "quote_count": len(quotes),
                "fresh_quote_count": len(inr_vals),
                "median_gmp_inr": round(statistics.median(inr_vals), 2) if inr_vals else None,
                "avg_gmp_inr": round(statistics.mean(inr_vals), 2) if inr_vals else None,
                "min_gmp_inr": round(min(inr_vals), 2) if inr_vals else None,
                "max_gmp_inr": round(max(inr_vals), 2) if inr_vals else None,
                "spread_inr": round(max(inr_vals) - min(inr_vals), 2) if len(inr_vals) >= 2 else 0.0,
                "median_gmp_pct": round(statistics.median(pct_vals), 2) if pct_vals else None,
                "avg_gmp_pct": round(statistics.mean(pct_vals), 2) if pct_vals else None,
                "median_implied_price": med_imp,
                "avg_implied_price": round(statistics.mean(imp_vals), 2) if imp_vals else None,
                "avg_vs_retail_pct": _pct_delta(med_imp, upper),
                "min_vs_retail_pct": _pct_delta(min(imp_vals), upper) if imp_vals else None,
                "max_vs_retail_pct": _pct_delta(max(imp_vals), upper) if imp_vals else None,
            },
        }

    top_sources = sorted(
        [
            {
                "source": b["source"],
                "tier": b["tier"],
                "ipos_covered": b["count"],
                "avg_gmp_inr": round(statistics.mean(b["gmp_values"]), 2) if b["gmp_values"] else None,
                "last_updated_ist": b["latest_ts"],
            }
            for b in source_rollup.values()
        ],
        key=lambda x: (-x["ipos_covered"], x["source"]),
    )

    newest_feed = sorted(
        [
            {
                "slug": entry["slug"],
                "company": entry["company"],
                "status": entry["status"],
                "retail_cutoff_price": entry["retail_cutoff_price"],
                "gmp_median_inr": entry["stats"]["median_gmp_inr"],
                "source_count": entry["stats"]["fresh_quote_count"],
                "newest": entry["newest"],
            }
            for entry in by_ipo.values()
            if entry.get("newest") is not None
        ],
        key=lambda x: (
            -_parse_ist_timestamp((x.get("newest") or {}).get("as_of_ist") or ""),
            x["company"],
        ),
    )

    return {
        "generated_at_ist": now_ist_str,
        "official_sources_note": (
            "NSE/BSE/SEBI do not publish GMP. Chittorgarh, InvestorGain, IPOWatch, and IPO Market discontinued live GMP "
            "after SEBI's Nov 23 & Dec 16, 2026 advisories. Quotes below come only from active unofficial trackers with "
            "header-verified parsing, sanity checks, and real source timestamps where exposed."
        ),
        "source_health": source_health,
        "top_sources": top_sources,
        "newest_gmp": newest_feed[:20],
        "by_ipo": by_ipo,
    }


def _update_prediction_history(
    history_doc: Dict[str, Any],
    records: List[Dict[str, Any]],
    now_ist_str: str,
) -> Dict[str, Any]:
    hist = history_doc.get("by_ipo") if isinstance(history_doc.get("by_ipo"), dict) else {}
    for r in records:
        if r["status"] == "LISTED" or not r.get("prediction_active"):
            continue
        slug = r["slug"]
        series = list(hist.get(slug) or [])
        point = {
            "at_ist": now_ist_str,
            "status": r["status"],
            "expected_listing_base": r.get("expected_listing_base"),
            "fundamental_expected_listing_base": r.get("fundamental_expected_listing_base"),
            "gmp_inr": r.get("gmp_inr"),
            "gmp_source_count": r.get("gmp_fresh_source_count", 0),
            "total_x": r.get("total_x", 0.0),
            "qib_x": r.get("qib_x", 0.0),
        }
        # Always append if first entry or values changed or > 30 mins since last point
        if series:
            last = series[-1]
            unchanged = (
                last.get("expected_listing_base") == point["expected_listing_base"]
                and last.get("gmp_inr") == point["gmp_inr"]
                and last.get("total_x") == point["total_x"]
            )
            age_min = (
                (_parse_ist_timestamp(now_ist_str) - _parse_ist_timestamp(str(last.get("at_ist") or ""))) / 60.0
            )
            if unchanged and age_min < 30.0:
                continue
        series.append(point)
        hist[slug] = series[-MAX_HISTORY_POINTS_PER_IPO:]
    return {"updated_at_ist": now_ist_str, "by_ipo": hist}


def run_ipo_monitor(out_dir: str = "output") -> Dict[str, Any]:
    os.makedirs(out_dir, exist_ok=True)
    now_ist = dt.datetime.now(IST)
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M IST")
    today = now_ist.date()

    macro = fetch_macro_regime()
    override_doc = load_ipo_overrides(out_dir)
    history_doc = _load_json(os.path.join(out_dir, "prediction_history.json"), {"by_ipo": {}})
    prev_by_ipo: Dict[str, Any] = history_doc.get("by_ipo") if isinstance(history_doc.get("by_ipo"), dict) else {}

    merged_records: Dict[str, IpoRecord] = _load_state(out_dir)
    seen_live_keys: set = set()
    raw_gmp_quotes: List[Dict[str, Any]] = []
    source_health: Dict[str, Any] = {}

    # 1. Fetch all structured live sources concurrently (metadata, dates, subscription, actual listings, GMP)
    def _run_collectors():
        results = {}
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = {
                pool.submit(_fetch_investorgain_live, today, now_ist): "investorgain",
                pool.submit(_fetch_ipomaster, today, now_ist): "ipomaster",
                pool.submit(_fetch_alphave, today, now_ist): "alphave",
                pool.submit(_fetch_ipo360, today, now_ist): "ipo360",
                pool.submit(_fetch_ipowiz, today, now_ist): "ipowiz",
                pool.submit(_fetch_ipo4u, today, now_ist): "ipo4u",
            }
            for fut in as_completed(futs):
                name = futs[fut]
                try:
                    results[name] = fut.result()
                except Exception as exc:
                    results[name] = ([], [], _health_entry("", status="error", note=str(exc)[:100]))
        return results

    collected = _run_collectors()
    # InvestorGain returns (records, health); others return (records, gmp_quotes, health)
    ig_recs, ig_health = collected.get("investorgain", ([], _health_entry("", status="error")))
    source_health["investorgain.com (metadata)"] = ig_health
    for rec in ig_recs:
        _upsert_record(merged_records, rec, seen_live_keys)

    for src_key, label in (
        ("ipomaster", "ipomaster.net"),
        ("alphave", "alphave.in"),
        ("ipo360", "ipo360.in"),
        ("ipowiz", "ipowiz.in"),
        ("ipo4u", "ipo4u.in"),
    ):
        recs, quotes, health = collected.get(src_key, ([], [], _health_entry("", status="error")))
        source_health[label] = health
        for rec in recs:
            _upsert_record(merged_records, rec, seen_live_keys)
        raw_gmp_quotes.extend(quotes)

    # Also record discontinued GMP sources clearly in source_health
    for disc_dom, disc_note in (
        ("chittorgarh.com", "Discontinued GMP per SEBI advisory (16 Dec 2026)"),
        ("ipowatch.in", "Discontinued GMP per SEBI advisory"),
        ("ipomarket.in", "GMP frozen on 22 Dec 2026 per SEBI advisory"),
    ):
        source_health[disc_dom] = _health_entry(f"https://{disc_dom}", status="discontinued", note=disc_note)

    # NSE API backup (metadata/subscription only)
    for rec in fetch_nse_live_and_upcoming_ipos(today):
        _upsert_record(merged_records, rec, seen_live_keys)

    # Cold-start fallback ONLY if every live collector returned zero active IPOs
    if not merged_records:
        for seed in SEED_LIFECYCLE_IPOS:
            _upsert_record(merged_records, IpoRecord(**seed), seen_live_keys)

    # Recompute statuses after merging all authoritative sources before GMP validation
    for rec in merged_records.values():
        has_lpx = rec.actual_listing_price is not None and rec.actual_listing_price > 0
        rec.status = _infer_status(
            rec.open_date, rec.close_date, rec.listing_date, today.strftime("%Y-%m-%d"),
            raw_status=rec.status, has_listing_price=has_lpx,
        )

    # 2. Enrich per-IPO detail page timestamps (for active OPEN/CLOSED IPOs only, fast parallel pool)
    active_company_names = [r.company for r in merged_records.values() if r.status in ("OPEN", "CLOSED")]
    to_enrich = [
        q for q in raw_gmp_quotes
        if q.get("detail_url") and any(_names_match(q["company"], nm) for nm in active_company_names)
    ]
    if to_enrich:
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda q: _enrich_detail_page_timestamp(q, now_ist), to_enrich))

    # 3. Validate, match, and deduplicate GMP quotes (1 quote per canonical IPO x source domain)
    quotes_by_slug: Dict[str, Dict[str, Dict[str, Any]]] = {}
    reject_counts: Dict[str, int] = {}
    for q in raw_gmp_quotes:
        src_dom = q.get("source_domain") or "web"
        match_key = _find_matching_key(merged_records, q.get("company", ""))
        if match_key is None:
            continue
        rec = merged_records[match_key]
        if rec.status == "LISTED":
            continue
        ok, reason, clean_q = _validate_gmp_quote(q, rec, now_ist)
        if not ok or clean_q is None:
            reject_counts[reason] = reject_counts.get(reason, 0) + 1
            if src_dom in source_health:
                source_health[src_dom]["quotes_rejected"] = source_health[src_dom].get("quotes_rejected", 0) + 1
            continue
        bucket = quotes_by_slug.setdefault(match_key, {})
        existing = bucket.get(src_dom)
        if existing is None or _parse_ist_timestamp(clean_q["as_of_ist"]) >= _parse_ist_timestamp(existing["as_of_ist"]):
            bucket[src_dom] = clean_q
            if src_dom in source_health and existing is None:
                source_health[src_dom]["quotes_accepted"] = source_health[src_dom].get("quotes_accepted", 0) + 1

    # Optional Gemini search fallback if GEMINI_API_KEY is configured and an active IPO has < 2 live quotes
    ai_reader_hits = 0
    if os.environ.get("GEMINI_API_KEY"):
        for slug, rec in merged_records.items():
            if rec.status in ("OPEN", "CLOSED") and len(quotes_by_slug.get(slug, {})) < 2:
                upper = rec.price_high if rec.price_high > 0 else rec.price_low
                ai_qs = _search_google_direct_gmp_with_gemini(rec.company, upper, now_ist)
                added = []
                for aq in ai_qs:
                    ok, _, clean_q = _validate_gmp_quote(aq, rec, now_ist)
                    if ok and clean_q:
                        dom = clean_q["source_domain"]
                        if dom not in quotes_by_slug.get(slug, {}):
                            quotes_by_slug.setdefault(slug, {})[dom] = clean_q
                            added.append(clean_q)
                if added:
                    rec.google_search_gmp_results = added
                    ai_reader_hits += 1

    # Assign validated GMP quotes + median consensus onto each IPO record
    gmp_diag = {
        "candidates_checked": 0,
        "tracker_hits": 0,
        "ai_reader_hits": ai_reader_hits,
        "skipped_listed": 0,
        "skipped_manual_override": 0,
        "unresolved_count": 0,
        "rejected_quotes": reject_counts,
    }
    for slug, rec in merged_records.items():
        gmp_diag["candidates_checked"] += 1
        if rec.status == "LISTED":
            gmp_diag["skipped_listed"] += 1
            continue
        if _has_manual_gmp_override(override_doc, slug):
            gmp_diag["skipped_manual_override"] += 1
            continue
        q_list = list(quotes_by_slug.get(slug, {}).values())
        q_list.sort(key=lambda x: (-_parse_ist_timestamp(x.get("as_of_ist") or ""), x.get("source") or ""))
        rec.gmp_quotes = q_list
        fresh_qs = [q for q in q_list if not q.get("is_stale") and q.get("gmp_inr") is not None]
        upper = rec.price_high if rec.price_high > 0 else rec.price_low

        if fresh_qs and upper > 0:
            vals = [float(q["gmp_inr"]) for q in fresh_qs]
            med_inr = round(statistics.median(vals), 2)
            rec.gmp_inr = med_inr
            rec.gmp_pct = round((med_inr / upper) * 100.0, 2)
            rec.gmp_implied_price = round(upper + med_inr, 2)
            rec.gmp_source_count = len(q_list)
            rec.gmp_fresh_source_count = len(fresh_qs)
            rec.gmp_min_inr = round(min(vals), 2)
            rec.gmp_max_inr = round(max(vals), 2)
            rec.gmp_spread_inr = round(max(vals) - min(vals), 2) if len(vals) >= 2 else 0.0
            names = [q["source"] for q in fresh_qs]
            rec.gmp_source = (
                f"{names[0]}" if len(names) == 1
                else f"Median of {len(names)} sources ({', '.join(names)})"
            )
            newest_q = _select_newest_gmp_quote(q_list, upper, now_ist_str)
            if newest_q:
                rec.gmp_updated_at_ist = newest_q["as_of_ist"]
                rec.newest_gmp_inr = newest_q["gmp_inr"]
                rec.newest_gmp_pct = newest_q["gmp_pct"]
                rec.newest_gmp_implied_price = newest_q["implied_price"]
                rec.newest_gmp_source = newest_q["source"]
                rec.newest_gmp_updated_at_ist = newest_q["as_of_ist"]
                rec.newest_gmp_timestamp_basis = newest_q["timestamp_basis"]
                rec.newest_gmp_url = newest_q["url"]
                rec.newest_gmp_vs_retail_pct = newest_q["vs_retail_pct"]
            trends = [float(q["trend_1d_inr"]) for q in fresh_qs if q.get("trend_1d_inr") is not None]
            if trends:
                rec.gmp_trend_1d_inr = round(statistics.median(trends), 2)
            for q in fresh_qs:
                _add_source(rec, f"{q['source']} GMP")
            gmp_diag["tracker_hits"] += 1
        else:
            gmp_diag["unresolved_count"] += 1

    # 4. Identify lifecycle IPOs (active + recently listed within retention window) and enrich full details in parallel
    active_objs: List[IpoRecord] = []
    for slug, rec in list(merged_records.items()):
        rec = fetch_actual_listing_price_if_listed(rec, today)
        if _should_keep_in_lifecycle(rec, today, is_seen_live=(slug in seen_live_keys)):
            active_objs.append(rec)

    with ThreadPoolExecutor(max_workers=8) as pool:
        active_objs = list(pool.map(lambda r: _enrich_ipo_details(r, today), active_objs))

    # Re-index enriched records so overrides apply cleanly without clobbering verified live RHP data
    enriched_map: Dict[str, IpoRecord] = {r.slug: r for r in active_objs}
    override_summary = apply_ipo_overrides(enriched_map, override_doc, today.year, today=today)
    active_objs = []
    for slug, rec in enriched_map.items():
        rec = fetch_actual_listing_price_if_listed(rec, today)
        rec = compute_lot_and_qib_tables(rec)
        if _should_keep_in_lifecycle(rec, today, is_seen_live=(slug in seen_live_keys or rec.detail_enriched)):
            active_objs.append(rec)

    # 5. Fetch news headlines in parallel strictly for active/recent IPOs
    with ThreadPoolExecutor(max_workers=6) as pool:
        active_objs = list(pool.map(lambda r: fetch_ipo_news_headlines(r, now_ist), active_objs))

    # Build recent listings benchmark from enriched + all real recently listed IPOs discovered
    bench_map: Dict[str, IpoRecord] = dict(merged_records)
    bench_map.update({r.slug: r for r in active_objs})
    all_recent_listed = [
        r for r in bench_map.values()
        if r.status == "LISTED" and r.actual_listing_price is not None and r.price_high > 0
    ]
    all_recent_listed.sort(key=lambda r: r.listing_date or "0000-00-00", reverse=True)
    recent_gains = [
        round(((r.actual_listing_price - r.price_high) / r.price_high) * 100.0, 2)
        for r in all_recent_listed[:15]
        if r.actual_listing_price is not None and r.price_high > 0
    ]
    recent_listing_avg_pct = round(statistics.mean(recent_gains), 2) if recent_gains else 0.0
    recent_listings_benchmark = [
        {
            "company": r.company,
            "listing_date": r.listing_date,
            "issue_price": r.price_high,
            "actual_listing_price": r.actual_listing_price,
            "actual_listing_diff_inr": round(r.actual_listing_price - r.price_high, 2),
            "actual_listing_gain_pct": round(((r.actual_listing_price - r.price_high) / r.price_high) * 100.0, 2),
            "actual_listing_direction": (
                "FLAT" if abs(r.actual_listing_price - r.price_high) < 0.05
                else ("ABOVE" if r.actual_listing_price > r.price_high else "BELOW")
            ),
            "final_gmp_pct": r.final_gmp_pct_before_listing,
        }
        for r in all_recent_listed[:13]
        if r.actual_listing_price is not None and r.price_high > 0
    ]

    _save_state(out_dir, active_objs)

    open_pipeline_cr = sum(r.issue_size_cr for r in active_objs if r.status == "OPEN")

    # 6. Dynamic pre-open listing price estimation + change tracking vs previous run
    records_out: List[Dict[str, Any]] = []
    for rec in active_objs:
        series = prev_by_ipo.get(rec.slug) or []
        prev_entry = series[-1] if isinstance(series, list) and series else None
        rec = estimate_pre_open_listing_price(
            rec,
            today=today,
            macro_bias_pct=macro["computed_macro_bias_pct"],
            open_pipeline_cr=open_pipeline_cr,
            recent_listing_avg_pct=recent_listing_avg_pct,
            prev_entry=prev_entry,
        )
        # Fallback 1-day GMP trend from saved history if detail page didn't expose it
        if rec.gmp_trend_1d_inr is None and rec.gmp_inr is not None and isinstance(series, list):
            older = [
                p for p in series
                if p.get("gmp_inr") is not None
                and _age_hours_ist(str(p.get("at_ist") or ""), now_ist) is not None
                and _age_hours_ist(str(p.get("at_ist") or ""), now_ist) >= 12.0
            ]
            if older:
                rec.gmp_trend_1d_inr = round(rec.gmp_inr - float(older[-1]["gmp_inr"]), 2)

        records_out.append(_attach_retail_deltas(asdict(rec), now_ist_str))

    order = {"OPEN": 0, "CLOSED": 1, "UPCOMING": 2, "LISTED": 3}
    records_out.sort(key=lambda r: (order.get(r["status"], 9), r.get("open_date") or "9999-99-99", r["company"]))

    # Save rolling prediction history
    new_history = _update_prediction_history(history_doc, records_out, now_ist_str)
    _save_json(os.path.join(out_dir, "prediction_history.json"), new_history)

    payload = {
        "generated_at_ist": now_ist_str,
        "lifecycle_policy": {
            "predict_until_listed": True,
            "closed_awaiting_listing_included": True,
            "upcoming_confirmed_dates_included": True,
            "listed_retention_days": LISTED_RETENTION_DAYS,
        },
        "overrides_meta": override_summary,
        "gmp_diagnostics": gmp_diag,
        "source_health": source_health,
        "market_bias_pct": macro["computed_macro_bias_pct"],
        "macro_regime": {
            **macro,
            "open_pipeline_cr": round(open_pipeline_cr, 2),
            "recent_listing_avg_pct": recent_listing_avg_pct,
            "recent_listings_count": len(recent_gains),
        },
        "recent_listings_benchmark": recent_listings_benchmark,
        "model_accuracy_summary": _compute_model_accuracy_summary(records_out, recent_listings_benchmark),
        "disclaimer": (
            "Expected listing prices are dynamic algorithmic estimates combining issue fundamentals, live category-wise "
            "subscription demand, market conditions, recent listing performance, and (when verified) unofficial live GMP. "
            "No estimate guarantees the actual listing price."
        ),
        "counts": {
            "total": len(records_out),
            "open": sum(1 for r in records_out if r["status"] == "OPEN"),
            "closed": sum(1 for r in records_out if r["status"] == "CLOSED"),
            "upcoming": sum(1 for r in records_out if r["status"] == "UPCOMING"),
            "listed": sum(1 for r in records_out if r["status"] == "LISTED"),
        },
        "ipos": records_out,
    }

    _save_json(os.path.join(out_dir, "ipos_latest.json"), payload)
    rumours_payload = _build_gmp_rumours_payload(records_out, source_health, now_ist_str)
    _save_json(os.path.join(out_dir, "gmp_rumours.json"), rumours_payload)
    return payload


if __name__ == "__main__":
    res = run_ipo_monitor()
    print(
        f"IPO Monitor complete at {res['generated_at_ist']} | {res['counts']} | "
        f"Overrides={res['overrides_meta']['applied_count']} | GMP={res['gmp_diagnostics']} | "
        f"MacroBias={res['market_bias_pct']}% | RecentListAvg={res['macro_regime']['recent_listing_avg_pct']}%"
    )
