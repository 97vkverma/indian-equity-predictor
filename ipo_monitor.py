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

IST = ZoneInfo("Asia/Kolkata")
LISTED_RETENTION_DAYS = 7
CLOSED_STALE_DAYS = 25
MAX_WEB_PAGES_PER_IPO = 8

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
]

HEADERS = {
    "User-Agent": USER_AGENTS[0],
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

TARGET_GMP_DOMAINS = [
    "ipomaster.net",
    "ipo4u.in",
    "alphave.in",
    "chittorgarh.com",
    "investorgain.com",
    "ipowatch.in",
    "gmpipowatch.in",
    "ipocentral.in",
]


def _browser_headers(referer: str = "https://www.google.com/") -> Dict[str, str]:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-IN,en-GB;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Referer": referer,
        "Upgrade-Insecure-Requests": "1",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


def _safe_get(
    url: str,
    timeout: int = 8,
    referer: str = "https://www.google.com/",
    session: Optional[requests.Session] = None,
) -> Optional[requests.Response]:
    """Best-effort HTTP GET with browser-like headers and one retry on soft failures."""
    client = session or requests
    for attempt in range(2):
        try:
            resp = client.get(url, timeout=timeout, headers=_browser_headers(referer), allow_redirects=True)
            if resp.status_code == 200 and resp.text:
                return resp
            if resp.status_code in (403, 429, 503) and attempt == 0:
                continue
        except Exception:
            if attempt == 1:
                return None
    return None


# Verified Dec 2026 seed so CLOSED awaiting-listing & UPCOMING IPOs are never empty on cold start
SEED_LIFECYCLE_IPOS: List[Dict] = [
    {
        "slug": "anjali-labtech-limited",
        "company": "Anjali Labtech Limited",
        "segment": "MAINBOARD",
        "status": "CLOSED",
        "price_low": 512.0,
        "price_high": 539.0,
        "lot_size": 27,
        "issue_size_cr": 1100.0,
        "fresh_issue_cr": 925.0,
        "ofs_cr": 175.0,
        "face_value": 5.0,
        "open_date": "2026-12-18",
        "close_date": "2026-12-22",
        "allotment_date": "2026-12-23",
        "listing_date": "2026-12-28",
        "confirmed_dates": True,
        "registrar": "MUFG Intime India Private Limited",
        "qib_x": 238.53,
        "hni_x": 127.41,
        "bhni_x": 133.99,
        "shni_x": 114.26,
        "retail_x": 26.53,
        "total_x": 108.72,
        "roe_pct": 47.99,
        "roce_pct": 46.23,
        "eps_ttm": 13.40,
        "pe_pre_ipo": 40.22,
        "pe_post_ipo": 29.03,
        "peer_pe_median": 24.49,
        "broker_apply": 6,
        "broker_neutral": 2,
        "broker_avoid": 1,
        "sources_used": ["Verified Closed Seed"],
    },
    {
        "slug": "carlsberg-india-limited",
        "company": "Carlsberg India Limited",
        "segment": "MAINBOARD",
        "status": "LISTED",
        "price_low": 404.0,
        "price_high": 425.0,
        "lot_size": 35,
        "issue_size_cr": 3672.80,
        "fresh_issue_cr": 0.0,
        "ofs_cr": 3672.80,
        "face_value": 1.0,
        "open_date": "2026-12-17",
        "close_date": "2026-12-21",
        "allotment_date": "2026-12-22",
        "listing_date": "2026-12-24",
        "confirmed_dates": True,
        "registrar": "MUFG Intime India Private Limited",
        "qib_x": 178.0,
        "hni_x": 46.57,
        "retail_x": 7.84,
        "total_x": 64.75,
        "actual_listing_price": 509.0,
        "sources_used": ["Verified Listed Seed"],
    },
    {
        "slug": "ndr-invit-trust",
        "company": "NDR InvIT Trust",
        "segment": "MAINBOARD",
        "status": "CLOSED",
        "price_low": 145.0,
        "price_high": 145.0,
        "lot_size": 0,
        "issue_size_cr": 300.0,
        "open_date": "2026-12-17",
        "close_date": "2026-12-21",
        "allotment_date": "2026-12-27",
        "listing_date": "2026-12-30",
        "confirmed_dates": True,
        "total_x": 0.74,
        "sources_used": ["Verified Closed Seed"],
    },
    {
        "slug": "eco-fuel-systems-india-limited",
        "company": "Eco Fuel Systems (India) Limited",
        "segment": "SME",
        "status": "CLOSED",
        "price_low": 102.0,
        "price_high": 108.0,
        "lot_size": 0,
        "issue_size_cr": 64.83,
        "fresh_issue_cr": 61.57,
        "open_date": "2026-12-21",
        "close_date": "2026-12-23",
        "allotment_date": "2026-12-24",
        "listing_date": "2026-12-29",
        "confirmed_dates": True,
        "registrar": "Skyline Financial Services",
        "total_x": 3.71,
        "sources_used": ["Verified Closed Seed"],
    },
    {
        "slug": "transline-technologies-limited",
        "company": "Transline Technologies Limited",
        "segment": "MAINBOARD",
        "status": "UPCOMING",
        "price_low": 252.0,
        "price_high": 265.0,
        "lot_size": 0,
        "issue_size_cr": 429.07,
        "open_date": "2026-12-27",
        "close_date": "2026-12-30",
        "confirmed_dates": True,
        "sources_used": ["Verified Upcoming Seed"],
    },
    {
        "slug": "oswal-cables-limited",
        "company": "Oswal Cables Limited",
        "segment": "MAINBOARD",
        "status": "UPCOMING",
        "price_low": 100.0,
        "price_high": 106.0,
        "lot_size": 0,
        "issue_size_cr": 435.0,
        "ofs_cr": 300.0,
        "open_date": "2026-12-27",
        "close_date": "2026-12-30",
        "confirmed_dates": True,
        "sources_used": ["Verified Upcoming Seed"],
    },
    {
        "slug": "shriram-food-industry-limited",
        "company": "Shriram Food Industry Limited",
        "segment": "MAINBOARD",
        "status": "UPCOMING",
        "price_low": 52.0,
        "price_high": 57.0,
        "lot_size": 0,
        "issue_size_cr": 150.43,
        "fresh_issue_cr": 120.79,
        "open_date": "2026-12-27",
        "close_date": "2026-12-30",
        "confirmed_dates": True,
        "sources_used": ["Verified Upcoming Seed"],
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
    qib_interest_cost_per_share: Dict[str, float] = field(default_factory=dict)

    # Separate unofficial Grey Market Premium (GMP) fields + multi-source quotes
    gmp_inr: Optional[float] = None
    gmp_pct: Optional[float] = None
    gmp_implied_price: Optional[float] = None
    gmp_source: str = ""
    gmp_updated_at_ist: str = ""
    gmp_quotes: List[Dict[str, Any]] = field(default_factory=list)
    newest_gmp_inr: Optional[float] = None
    newest_gmp_pct: Optional[float] = None
    newest_gmp_implied_price: Optional[float] = None
    newest_gmp_source: str = ""
    newest_gmp_updated_at_ist: str = ""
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

    prediction_active: bool = True
    expected_listing_bear: float = 0.0
    expected_listing_base: float = 0.0
    expected_listing_bull: float = 0.0
    expected_gain_pct_base: float = 0.0
    expected_retail_lot_gain_inr: float = 0.0
    expected_shni_lot_gain_inr: float = 0.0
    actual_listing_price: Optional[float] = None
    actual_listing_gain_pct: Optional[float] = None
    confidence_pct: float = 45.0
    pricing_basis: str = ""


def _clean_html(raw: str) -> str:
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", raw or "", flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = (
        txt.replace("&amp;", "&")
        .replace("&nbsp;", " ")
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
    return s in {"—", "-", "n/a", "na", "nil", "none", "tba", "tbd"} or any(
        tok in s for tok in ("blank [", "not specified", "not explicitly", "not separately shown", "not in provided")
    )


def _parse_float(text: Any) -> Optional[float]:
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip()
    if _is_placeholder(s):
        return None
    m = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except Exception:
        return None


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
        return float(m_cr.group(1).replace(",", ""))
    m_mn = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)\s*(?:mn|million)\b", s, flags=re.IGNORECASE)
    if m_mn:
        return round(float(m_mn.group(1).replace(",", "")) / 10.0, 2)
    return _parse_float(s)


def _is_iso_date(s: str) -> bool:
    return bool(s and re.match(r"^\d{4}-\d{2}-\d{2}$", s))


def _slugify(name: str) -> str:
    base = re.sub(r"\b(ipo|ltd\.?|limited)\b", "", (name or "").lower())
    return re.sub(r"[^a-z0-9]+", "-", base).strip("-")


def _canonical_slug(slug: str, company: str = "") -> str:
    s = _slugify(slug or company)
    return s[:-8] if s.endswith("-limited") and len(s) > 12 else s


def _pct_delta(target: Optional[float], anchor: float) -> Optional[float]:
    if target is None or anchor <= 0:
        return None
    return round(((float(target) - anchor) / anchor) * 100.0, 2)


def _parse_date_iso(text: str, ref_year: int) -> str:
    if not text or _is_placeholder(text):
        return ""
    s = _clean_html(text)
    s = re.sub(r"^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*", "", s, flags=re.IGNORECASE)
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%d %b, %Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except Exception:
            pass
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})(?:\s*,?\s*(\d{4}))?", s)
    if m:
        day = int(m.group(1))
        mon_str = m.group(2)[:3].title()
        yr = int(m.group(3)) if m.group(3) else ref_year
        try:
            return dt.datetime.strptime(f"{day} {mon_str} {yr}", "%d %b %Y").strftime("%Y-%m-%d")
        except Exception:
            pass
    return ""


def _infer_status(
    open_iso: str,
    close_iso: str,
    listing_iso: str,
    today_iso: str,
    raw_status: str = "",
    has_listing_price: bool = False,
) -> str:
    rs = (raw_status or "").upper()
    if _is_iso_date(listing_iso) and today_iso >= listing_iso:
        return "LISTED"
    if has_listing_price and (not _is_iso_date(listing_iso) or today_iso >= listing_iso):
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
    if "OPEN" in rs or "LIVE" in rs:
        return "OPEN"
    if "CLOSE" in rs:
        return "CLOSED"
    return "UPCOMING"


def _add_source(rec: IpoRecord, source: str) -> None:
    if source and source not in rec.sources_used:
        rec.sources_used.append(source)


def _merge_record(target: IpoRecord, incoming: IpoRecord) -> IpoRecord:
    for f_name in ("open_date", "close_date", "allotment_date", "listing_date", "registrar"):
        inc_v = getattr(incoming, f_name)
        if _is_iso_date(inc_v) if "date" in f_name else bool(inc_v):
            if not getattr(target, f_name):
                setattr(target, f_name, inc_v)
    for num_f in ("price_low", "price_high", "lot_size", "issue_size_cr", "fresh_issue_cr", "ofs_cr"):
        inc_v = getattr(incoming, num_f)
        if inc_v and getattr(target, num_f) == 0:
            setattr(target, num_f, inc_v)
    for max_f in ("qib_x", "hni_x", "bhni_x", "shni_x", "retail_x", "total_x"):
        inc_v = getattr(incoming, max_f)
        if inc_v and inc_v < 5000:
            setattr(target, max_f, max(getattr(target, max_f), inc_v))
    for opt_f in (
        "eps_ttm", "pe_pre_ipo", "pe_post_ipo", "peer_pe_median", "roe_pct", "roce_pct",
        "debt_to_equity", "revenue_latest_cr", "pat_latest_cr", "pat_margin_pct",
        "actual_listing_price", "gmp_inr", "gmp_pct", "gmp_implied_price",
    ):
        inc_v = getattr(incoming, opt_f)
        if inc_v is not None and getattr(target, opt_f) is None:
            setattr(target, opt_f, inc_v)
    if incoming.gmp_source and not target.gmp_source:
        target.gmp_source = incoming.gmp_source
    if incoming.gmp_updated_at_ist and not target.gmp_updated_at_ist:
        target.gmp_updated_at_ist = incoming.gmp_updated_at_ist
    if incoming.confirmed_dates:
        target.confirmed_dates = True
    for s in incoming.sources_used:
        _add_source(target, s)
    return target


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
                    if isinstance(item, dict) and item.get("slug") and item.get("company"):
                        filtered = {k: v for k, v in item.items() if k in valid_fields}
                        c_slug = _canonical_slug(filtered["slug"], filtered["company"])
                        filtered["slug"] = c_slug
                        if c_slug not in state:
                            state[c_slug] = IpoRecord(**filtered)
        except Exception:
            pass

    for seed in SEED_LIFECYCLE_IPOS:
        c_slug = _canonical_slug(seed["slug"], seed["company"])
        if c_slug not in state:
            filtered = {k: v for k, v in seed.items() if k in valid_fields}
            filtered["slug"] = c_slug
            state[c_slug] = IpoRecord(**filtered)
    return state


def _save_state(out_dir: str, records: List[IpoRecord]) -> None:
    try:
        with open(os.path.join(out_dir, "ipos_state.json"), "w", encoding="utf-8") as f:
            json.dump([asdict(r) for r in records], f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def load_ipo_overrides(out_dir: str) -> Dict:
    path = os.path.join(out_dir, "ipo_overrides.json")
    if not os.path.exists(path):
        return {"revision": 0, "updated_by_username": "", "updated_at_ist": "", "overrides": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"revision": 0, "updated_by_username": "", "updated_at_ist": "", "overrides": {}}
        overrides = data.get("overrides")
        if not isinstance(overrides, dict):
            overrides = {}
        return {
            "revision": int(_parse_float(data.get("revision")) or 0),
            "updated_by_username": str(data.get("updated_by_username") or "").strip(),
            "updated_at_ist": str(data.get("updated_at_ist") or "").strip(),
            "overrides": overrides,
        }
    except Exception:
        return {"revision": 0, "updated_by_username": "", "updated_at_ist": "", "overrides": {}}


def _parse_raw_form_text(raw_text: str, ref_year: int) -> Dict[str, Any]:
    extracted: Dict[str, Any] = {}
    if not raw_text:
        return extracted

    key_map = {
        "price_low": "price_low",
        "floor_price": "price_low",
        "price_high": "price_high",
        "cap_price": "price_high",
        "offer_price": "price_high",
        "cut_off_price": "price_high",
        "offer_price_cut_off_price": "price_high",
        "anchor_investor_allocation_price": "price_high",
        "minimum_bid_lot": "lot_size",
        "minimum_bid_lot_lot_size": "lot_size",
        "lot_size": "lot_size",
        "total_issue_size": "issue_size_cr",
        "total_offer_size": "issue_size_cr",
        "total_issue_size_total_offer_size": "issue_size_cr",
        "issue_size_cr": "issue_size_cr",
        "fresh_issue_size": "fresh_issue_cr",
        "fresh_issue_cr": "fresh_issue_cr",
        "offer_for_sale_ofs_size": "ofs_cr",
        "ofs_size": "ofs_cr",
        "ofs_cr": "ofs_cr",
        "face_value_per_equity_share": "face_value",
        "face_value": "face_value",
        "bid_offer_opening_date": "open_date",
        "open_date": "open_date",
        "bid_offer_closing_date": "close_date",
        "close_date": "close_date",
        "basis_of_allotment_finalization_date": "allotment_date",
        "allotment_date": "allotment_date",
        "listing_date": "listing_date",
        "registrar": "registrar",
        "total_subscription_times": "total_x",
        "total_x": "total_x",
        "qib_x": "qib_x",
        "hni_x": "hni_x",
        "bhni_x": "bhni_x",
        "shni_x": "shni_x",
        "retail_x": "retail_x",
        "total_number_of_applications_received": "total_applications",
        "total_applications": "total_applications",
        "gmp": "gmp_inr",
        "gmp_inr": "gmp_inr",
        "grey_market_premium": "gmp_inr",
        "gmp_pct": "gmp_pct",
        "gmp_percent": "gmp_pct",
        "gmp_source": "gmp_source",
        "return_on_equity_roe": "roe_pct",
        "return_on_net_worth_ronw": "roe_pct",
        "roe_pct": "roe_pct",
        "return_on_capital_employed_roce": "roce_pct",
        "roce_pct": "roce_pct",
        "basic_earnings_per_share_eps": "eps_ttm",
        "diluted_earnings_per_share_eps": "eps_ttm",
        "eps_ttm": "eps_ttm",
        "pre_ipo_price_to_earnings_p_e_ratio": "pe_pre_ipo",
        "pe_pre_ipo": "pe_pre_ipo",
        "post_ipo_price_to_earnings_p_e_ratio": "pe_post_ipo",
        "pe_post_ipo": "pe_post_ipo",
        "peer_group_p_e_ratio": "peer_pe_median",
        "peer_pe_median": "peer_pe_median",
        "debt_to_equity_ratio_net_leverage": "debt_to_equity",
        "debt_to_equity": "debt_to_equity",
        "total_income": "revenue_latest_cr",
        "revenue_from_operations": "revenue_latest_cr",
        "revenue_latest_cr": "revenue_latest_cr",
        "ebitda_ebitda_margin": "ebitda_latest_cr",
        "ebitda_latest_cr": "ebitda_latest_cr",
        "profit_after_tax_pat_pat_margin": "pat_latest_cr",
        "pat_latest_cr": "pat_latest_cr",
        "net_worth": "net_worth_cr",
        "net_worth_cr": "net_worth_cr",
        "total_borrowings_current_non_current": "borrowings_cr",
        "borrowings_cr": "borrowings_cr",
        "weighted_average_cost_of_acquisition_waca": "waca_inr",
        "waca_inr": "waca_inr",
        "actual_listing_price": "actual_listing_price",
        "status": "status",
        "segment": "segment",
    }
    for line in re.split(r"[\r\n]+", raw_text):
        m = re.match(r"^\s*([a-zA-Z0-9_()&.,/\s-]{2,60})\s*[:=]\s*(.+?)\s*$", line)
        if m:
            k = re.sub(r"[^a-z0-9]+", "_", m.group(1).strip().lower()).strip("_")
            v_str = m.group(2).strip()
            if k in key_map and not _is_placeholder(v_str):
                extracted[key_map[k]] = v_str
    return extracted


def _coerce_override_value(field_name: str, val: Any, ref_year: int) -> Any:
    int_fields = {"lot_size", "total_applications", "broker_apply", "broker_neutral", "broker_avoid"}
    cr_amount_fields = {
        "issue_size_cr", "fresh_issue_cr", "ofs_cr",
        "revenue_latest_cr", "ebitda_latest_cr", "pat_latest_cr",
        "net_worth_cr", "borrowings_cr",
    }
    mult_fields = {"qib_x", "hni_x", "bhni_x", "shni_x", "retail_x", "total_x"}
    float_fields = {"price_low", "price_high", "face_value", "day1_circuit_band_pct"}
    opt_float_fields = {
        "eps_ttm", "pe_pre_ipo", "pe_post_ipo", "peer_pe_median", "roe_pct", "roce_pct",
        "debt_to_equity", "pat_margin_pct", "waca_inr", "actual_listing_price",
        "gmp_inr", "gmp_pct", "gmp_implied_price",
    }
    date_fields = {"open_date", "close_date", "allotment_date", "listing_date"}
    list_fields = {"strengths", "risk_flags", "headlines", "lead_managers"}

    if field_name in int_fields:
        parsed = _parse_float(val)
        if parsed is None:
            return None
        iv = int(round(parsed))
        if field_name == "lot_size" and not (1 <= iv <= 50000):
            return None
        return iv
    if field_name in cr_amount_fields:
        return _parse_amount_cr(val)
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
        return parsed
    if field_name in opt_float_fields:
        return _parse_float(val)
    if field_name in date_fields:
        s = str(val or "").strip()
        return _parse_date_iso(s, ref_year) if s and not _is_placeholder(s) else ""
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


def apply_ipo_overrides(
    merged_records: Dict[str, IpoRecord],
    override_doc: Dict,
    ref_year: int,
    today_iso: str = "",
) -> Dict[str, Any]:
    overrides_map = override_doc.get("overrides") or {}
    revision = int(override_doc.get("revision") or 0)
    updated_by = str(override_doc.get("updated_by_username") or "")
    updated_at = str(override_doc.get("updated_at_ist") or "")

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

        raw_text = str(entry.get("raw_form_text") or "")
        parsed_text_fields = _parse_raw_form_text(raw_text, ref_year)
        explicit_fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        cleared_fields = entry.get("cleared_fields") if isinstance(entry.get("cleared_fields"), list) else []

        if slug not in merged_records:
            company_name = str(explicit_fields.get("company") or entry.get("company") or slug.replace("-", " ").title())
            merged_records[slug] = IpoRecord(slug=slug, company=company_name)

        rec = merged_records[slug]
        used_keys: List[str] = []

        for c_key in cleared_fields:
            ck = str(c_key).strip()
            if ck in reset_defaults:
                setattr(rec, ck, reset_defaults[ck])
                used_keys.append(f"cleared:{ck}")

        combined: Dict[str, Any] = {**parsed_text_fields, **explicit_fields}
        for k, v in combined.items():
            if k not in allowed_fields:
                continue
            if v is None:
                if k in reset_defaults:
                    setattr(rec, k, reset_defaults[k])
                    used_keys.append(k)
                continue
            coerced = _coerce_override_value(k, v, ref_year)
            if coerced is not None:
                setattr(rec, k, coerced)
                used_keys.append(k)

        if rec.price_high > 0 and rec.price_low == 0:
            rec.price_low = rec.price_high
        if rec.issue_size_cr == 0 and (rec.fresh_issue_cr > 0 or rec.ofs_cr > 0):
            rec.issue_size_cr = round(rec.fresh_issue_cr + rec.ofs_cr, 2)
        if rec.revenue_latest_cr and rec.revenue_latest_cr > 0 and rec.pat_latest_cr is not None:
            rec.pat_margin_pct = round((rec.pat_latest_cr / rec.revenue_latest_cr) * 100.0, 2)

        if today_iso:
            rec.status = _infer_status(
                rec.open_date, rec.close_date, rec.listing_date, today_iso,
                raw_status=rec.status,
                has_listing_price=bool(rec.actual_listing_price and rec.actual_listing_price > 0),
            )
            if rec.status != "LISTED" and (not _is_iso_date(rec.listing_date) or today_iso < rec.listing_date):
                rec.actual_listing_price = None
                rec.actual_listing_gain_pct = None

        rec.override_applied = True
        rec.override_revision = revision
        rec.override_by = updated_by
        rec.override_updated_at_ist = updated_at
        rec.override_fields_used = sorted(set(used_keys))
        _add_source(rec, "Manual Override (ipo_overrides.json)")
        applied_slugs.append(slug)

    return {
        "file": "output/ipo_overrides.json",
        "revision": revision,
        "updated_by_username": updated_by,
        "updated_at_ist": updated_at,
        "applied_count": len(applied_slugs),
        "applied_slugs": applied_slugs,
    }


def _should_keep_in_lifecycle(rec: IpoRecord, today: dt.date) -> bool:
    today_iso = today.strftime("%Y-%m-%d")
    has_list_px = rec.actual_listing_price is not None and rec.actual_listing_price > 0
    rec.status = _infer_status(
        rec.open_date, rec.close_date, rec.listing_date, today_iso,
        raw_status=rec.status, has_listing_price=has_list_px,
    )

    if rec.status == "LISTED":
        list_date_obj: Optional[dt.date] = None
        if _is_iso_date(rec.listing_date):
            list_date_obj = dt.date.fromisoformat(rec.listing_date)
        elif _is_iso_date(rec.close_date):
            list_date_obj = dt.date.fromisoformat(rec.close_date) + dt.timedelta(days=3)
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
            if not _is_iso_date(rec.listing_date) and age_closed > CLOSED_STALE_DAYS:
                return False
        return True

    rec.awaiting_listing = False
    rec.prediction_active = True
    rec.confirmed_dates = _is_iso_date(rec.open_date)
    return True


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


def fetch_macro_regime() -> Dict:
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


def fetch_nse_live_and_upcoming_ipos(today: dt.date) -> List[IpoRecord]:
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
                    name = str(item.get("companyName") or item.get("symbol") or "").strip()
                    if not name:
                        continue
                    band = str(item.get("issuePrice") or item.get("priceBand") or "")
                    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", band)]
                    open_dt = _parse_date_iso(str(item.get("issueStartDate") or ""), today.year)
                    close_dt = _parse_date_iso(str(item.get("issueEndDate") or ""), today.year)
                    rec = IpoRecord(
                        slug=_canonical_slug(_slugify(name), name),
                        company=name,
                        segment="SME" if "SME" in str(item.get("series") or "").upper() else "MAINBOARD",
                        status=_infer_status(open_dt, close_dt, "", today_iso, str(item.get("status") or default_st)),
                        price_low=nums[0] if nums else 0.0,
                        price_high=nums[-1] if nums else (nums[0] if nums else 0.0),
                        open_date=open_dt,
                        close_date=close_dt,
                        confirmed_dates=_is_iso_date(open_dt),
                        total_x=_parse_float(str(item.get("noOfTime") or "")) or 0.0,
                    )
                    _add_source(rec, src)
                    records.append(rec)
    except Exception:
        pass
    return records


def fetch_groww_dashboard_ipos(today: dt.date) -> List[IpoRecord]:
    records: List[IpoRecord] = []
    today_iso = today.strftime("%Y-%m-%d")
    resp = _safe_get("https://groww.in/ipo", timeout=10, referer="https://groww.in/")
    if resp is None:
        return records
    try:
        plain = _clean_html(resp.text)
        pattern = re.compile(
            r"([A-Z][A-Za-z0-9&().\s-]{2,55}?)\s+Type\s+(Mainboard|SME)\s+"
            r"Open Date\.\s*([0-9]{1,2}\s+[A-Za-z]{3}\s+[0-9]{4})\s+"
            r"Close Date\.\s*([0-9]{1,2}\s+[A-Za-z]{3}\s+[0-9]{4}).*?Issue Price\s*₹?\s*([0-9,.]+)(?:\s*-\s*₹?\s*([0-9,.]+))?",
            flags=re.IGNORECASE,
        )
        for m in pattern.finditer(plain):
            company = m.group(1).strip()
            segment = m.group(2).upper()
            open_dt = _parse_date_iso(m.group(3), today.year)
            close_dt = _parse_date_iso(m.group(4), today.year)
            p_low = float(m.group(5).replace(",", ""))
            p_high = float(m.group(6).replace(",", "")) if m.group(6) else p_low
            rec = IpoRecord(
                slug=_canonical_slug(_slugify(company), company),
                company=company,
                segment=segment,
                status=_infer_status(open_dt, close_dt, "", today_iso),
                price_low=p_low,
                price_high=p_high,
                open_date=open_dt,
                close_date=close_dt,
                confirmed_dates=_is_iso_date(open_dt),
            )
            _add_source(rec, "Groww IPO Dashboard")
            records.append(rec)
    except Exception:
        pass
    return records


def fetch_rss_calendar_ipos(today: dt.date) -> List[IpoRecord]:
    records: List[IpoRecord] = []
    today_iso = today.strftime("%Y-%m-%d")
    feeds = [
        ("ET Markets IPO RSS", "https://economictimes.indiatimes.com/markets/ipos/fpos/rssfeeds/18076643.cms"),
        ("Chittorgarh IPO RSS", "https://www.chittorgarh.com/rss/ipo-rss.xml"),
        (
            "Google News IPO Calendar",
            f"https://news.google.com/rss/search?q={urllib.parse.quote('India IPO (opens OR closes OR allotment OR listing) December 2026')}&hl=en-IN&gl=IN&ceid=IN:en",
        ),
    ]
    for src, url in feeds:
        resp = _safe_get(url, timeout=8)
        if resp is None:
            continue
        try:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:25]:
                t_el = item.find("title")
                if t_el is None or not t_el.text:
                    continue
                title = _clean_html(t_el.text)
                m_co = re.search(r"([A-Z][A-Za-z0-9&().\s-]{2,45}?)\s+IPO\b", title)
                if not m_co:
                    continue
                company = m_co.group(1).strip()
                if company.lower() in ("india", "sme", "mainboard", "upcoming", "latest", "live"):
                    continue
                full_co = f"{company} Limited"
                slug = _canonical_slug(_slugify(full_co), full_co)
                m_dates = re.findall(r"\b([0-3]?\d\s+(?:Dec|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov))\b", title, flags=re.IGNORECASE)
                open_dt = _parse_date_iso(m_dates[0], today.year) if len(m_dates) >= 1 else ""
                close_dt = _parse_date_iso(m_dates[1], today.year) if len(m_dates) >= 2 else ""
                m_band = re.findall(r"₹\s*([0-9,.]+)", title)
                p_low = float(m_band[0].replace(",", "")) if m_band else 0.0
                p_high = float(m_band[-1].replace(",", "")) if len(m_band) > 1 else p_low
                rec = IpoRecord(
                    slug=slug,
                    company=full_co,
                    segment="SME" if "sme" in title.lower() else "MAINBOARD",
                    status=_infer_status(open_dt, close_dt, "", today_iso, raw_status="CLOSED" if "close" in title.lower() else "UPCOMING"),
                    price_low=p_low,
                    price_high=p_high,
                    open_date=open_dt,
                    close_date=close_dt,
                    confirmed_dates=_is_iso_date(open_dt),
                )
                _add_source(rec, src)
                records.append(rec)
        except Exception:
            pass
    return records


def _backfill_from_text(rec: IpoRecord, text: str, ref_year: int) -> None:
    if rec.lot_size == 0:
        m = re.search(r"\blot\s+size\s*(?:of|:)?\s*(\d{2,5})\s*(?:shares|equity)?\b", text, flags=re.IGNORECASE)
        if m:
            rec.lot_size = int(m.group(1))
    if rec.issue_size_cr == 0:
        m = re.search(r"₹\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore)\s+IPO\b", text, flags=re.IGNORECASE)
        if m:
            rec.issue_size_cr = float(m.group(1).replace(",", ""))
    if not rec.allotment_date:
        m = re.search(r"allotment\s+(?:date\s+)?(?:on\s+|is\s+)?([0-3]?\d\s+[A-Za-z]{3,9}(?:\s+\d{4})?)", text, flags=re.IGNORECASE)
        if m:
            d = _parse_date_iso(m.group(1), ref_year)
            if _is_iso_date(d):
                rec.allotment_date = d
    if not rec.listing_date:
        m = re.search(r"listing\s+(?:date\s+)?(?:on\s+|is\s+)?([0-3]?\d\s+[A-Za-z]{3,9}(?:\s+\d{4})?)", text, flags=re.IGNORECASE)
        if m:
            d = _parse_date_iso(m.group(1), ref_year)
            if _is_iso_date(d):
                rec.listing_date = d
    for target, pat in [
        ("total_x", r"subscribed\s+(\d+(?:\.\d+)?)\s*(?:times|x)\b"),
        ("qib_x", r"QIBs?\s+(?:at|portion\s+subscribed|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
        ("hni_x", r"(?:NIIs?|HNIs?)\s+(?:at|portion\s+subscribed|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
        ("retail_x", r"Retail\s+(?:leads\s+at|at|portion\s+subscribed|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
    ]:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            val = float(m.group(1))
            if val <= 5000:
                setattr(rec, target, max(getattr(rec, target), val))


def _norm_tokens(name: str) -> List[str]:
    s = re.sub(r"\([^)]*\)", " ", (name or "").lower())
    s = re.sub(
        r"\b(ipo|limited|ltd|india|industries|technologies|technology|systems|solutions|private|pvt)\b",
        " ",
        s,
    )
    return [t for t in re.findall(r"[a-z0-9]+", s) if len(t) >= 3]


def _extract_gmp_from_text(text: str, upper_price: float) -> Tuple[Optional[float], Optional[float]]:
    """Best-effort parser for explicit GMP mentions (INR and/or %) with sanity guards."""
    if not text:
        return None, None
    gmp_inr: Optional[float] = None
    gmp_pct: Optional[float] = None

    m_inr = re.search(
        r"(?:GMP|grey\s*market\s*premium|kostak|sauda)[^0-9+-₹\n]{0,25}([+-]?\s*₹?\s*\d[\d,]*(?:\.\d+)?)\s*(?:₹|rs\.?|inr)?",
        text,
        flags=re.IGNORECASE,
    )
    if m_inr:
        parsed = _parse_float(m_inr.group(1))
        if parsed is not None:
            max_abs = max(2500.0, upper_price * 2.0) if upper_price > 0 else 5000.0
            if -max_abs <= parsed <= max_abs:
                gmp_inr = round(parsed, 2)

    m_pct = re.search(
        r"(?:GMP|grey\s*market\s*premium)[^%\n]{0,40}([+-]?\s*\d+(?:\.\d+)?)\s*%",
        text,
        flags=re.IGNORECASE,
    )
    if m_pct:
        parsed_pct = _parse_float(m_pct.group(1))
        if parsed_pct is not None and -90.0 <= parsed_pct <= 400.0:
            gmp_pct = round(parsed_pct, 2)

    if gmp_inr is None and gmp_pct is not None and upper_price > 0:
        gmp_inr = round(upper_price * (gmp_pct / 100.0), 2)
    return gmp_inr, gmp_pct


def _domain_label(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
        return re.sub(r"^www\.", "", host) or "web"
    except Exception:
        return "web"


def _friendly_source_name(url_or_domain: str, fallback: str = "Web") -> str:
    d = _domain_label(url_or_domain) if "://" in (url_or_domain or "") else (url_or_domain or "").lower()
    mapping = {
        "ipo4u.in": "IPO4U",
        "theipolist.in": "The IPO List",
        "ipo360.in": "IPO360",
        "ipomaster.net": "IPO Master",
        "alphave.in": "Alphave",
        "investorgain.com": "InvestorGain",
        "ipowatch.in": "IPOWatch",
        "gmpipowatch.in": "GMP IPOWatch",
        "chittorgarh.com": "Chittorgarh",
        "ipocentral.in": "IPO Central",
    }
    for k, v in mapping.items():
        if k in d:
            return v
    if d and d != "web":
        return d.split(".")[0].upper() if len(d.split(".")[0]) <= 5 else d
    return fallback


def _extract_article_date_from_text(text: str, ref_dt: Optional[dt.datetime] = None) -> str:
    """Extract article/tracking date like '27 Dec 2026', '17 Dec 2026', or '12 hours ago' into ISO/IST string."""
    if not text:
        return ""
    now_ref = ref_dt or dt.datetime.now(IST)
    m_full = re.search(
        r"\b([0-3]?\d)\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s*,?\s*(20\d{2})\b",
        text,
        flags=re.IGNORECASE,
    )
    if m_full:
        try:
            d = dt.datetime.strptime(f"{int(m_full.group(1))} {m_full.group(2)[:3].title()} {m_full.group(3)}", "%d %b %Y")
            return d.strftime("%Y-%m-%d")
        except Exception:
            pass
    m_us = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+([0-3]?\d)\s*,?\s*(20\d{2})\b",
        text,
        flags=re.IGNORECASE,
    )
    if m_us:
        try:
            d = dt.datetime.strptime(f"{int(m_us.group(2))} {m_us.group(1)[:3].title()} {m_us.group(3)}", "%d %b %Y")
            return d.strftime("%Y-%m-%d")
        except Exception:
            pass
    m_rel = re.search(r"\b(\d{1,3})\s*(min|minute|hr|hour|day)s?\s+ago\b", text, flags=re.IGNORECASE)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        if unit.startswith("min"):
            return (now_ref - dt.timedelta(minutes=val)).strftime("%Y-%m-%d %H:%M IST")
        if unit.startswith("hr") or unit.startswith("hour"):
            return (now_ref - dt.timedelta(hours=val)).strftime("%Y-%m-%d %H:%M IST")
        if unit.startswith("day"):
            return (now_ref - dt.timedelta(days=val)).strftime("%Y-%m-%d")
    return ""


def _search_google_direct_gmp_with_gemini(
    company: str,
    upper_price: float,
    now_ist_str: str,
) -> List[Dict[str, Any]]:
    """Run Gemini with Google Search grounding for 'latest gmp of <company>' reading search snippets directly."""
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return []
    prompt = (
        f'Search Google for: latest gmp of "{company}" IPO. '
        "Read the Google search result snippets directly (even if the page cannot be opened) and check pages from above. "
        f"ONLY extract GMP for '{company}' itself (upper band: {upper_price}) — ignore any other IPOs mentioned on the same page. "
        "Return ONLY valid JSON: "
        '{"results":[{"source_name":"IPO4U","url":"https://...","gmp_inr":303.0,"gmp_pct":56.22,'
        '"article_date":"2026-12-27","snippet":"..."}]}. '
        "Include article_date in YYYY-MM-DD (or YYYY-MM-DD HH:MM IST) whenever shown in the search result or page."
    )
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={urllib.parse.quote(api_key)}",
            json={
                "tools": [{"google_search": {}}],
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1},
            },
            timeout=18,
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
        for row in (parsed.get("results") or [])[:10]:
            gmp_inr = _parse_float(row.get("gmp_inr"))
            gmp_pct = _parse_float(row.get("gmp_pct"))
            if gmp_inr is None and gmp_pct is None:
                continue
            if gmp_inr is None and gmp_pct is not None and upper_price > 0:
                gmp_inr = round(upper_price * (gmp_pct / 100.0), 2)
            implied = round(upper_price + float(gmp_inr), 2) if (gmp_inr is not None and upper_price > 0) else None
            url = str(row.get("url") or "").strip()
            src_name = str(row.get("source_name") or "").strip() or _friendly_source_name(url, "Google Search")
            art_date = str(row.get("article_date") or "").strip() or _extract_article_date_from_text(str(row.get("snippet") or "")) or now_ist_str
            out.append({
                "source": f"{src_name} (Google Search AI)",
                "source_name": src_name,
                "tier": "google_search_ai",
                "gmp_inr": gmp_inr,
                "gmp_pct": gmp_pct if gmp_pct is not None else _pct_delta(gmp_inr, upper_price),
                "implied_price": implied,
                "vs_retail_pct": _pct_delta(implied, upper_price),
                "url": url,
                "snippet": str(row.get("snippet") or "")[:240],
                "article_date": art_date,
                "from_snippet_only": True,
                "as_of_ist": art_date,
            })
        return out
    except Exception:
        return []


def _extract_gmp_with_gemini(
    company: str,
    upper_price: float,
    excerpts: List[Tuple[str, str, str]],
    now_ist_str: str,
) -> List[Dict[str, Any]]:
    """Optional AI reader over fetched pages/reports (requires GEMINI_API_KEY)."""
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key or not excerpts:
        return []

    combined = "\n\n".join(
        f"[{label} | {url}]\n{text[:2500]}" for label, url, text in excerpts[:MAX_WEB_PAGES_PER_IPO]
    )
    prompt = (
        f"Extract unofficial Grey Market Premium (GMP) quotes for '{company}' "
        f"(upper price band: {upper_price}). Return ONLY JSON: "
        '{"quotes":[{"source":"...","gmp_inr":0.0,"gmp_pct":0.0,"as_of":"..."}]}. '
        "Ignore issue price/cap price if not explicitly labeled GMP.\n\n" + combined
    )
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={urllib.parse.quote(api_key)}",
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
            },
            timeout=12,
        )
        if resp.status_code != 200:
            return []
        raw_txt = (
            resp.json()
            .get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        parsed = json.loads(raw_txt)
        out: List[Dict[str, Any]] = []
        for q in (parsed.get("quotes") or [])[:5]:
            gmp_inr = _parse_float(q.get("gmp_inr"))
            gmp_pct = _parse_float(q.get("gmp_pct"))
            if gmp_inr is None and gmp_pct is None:
                continue
            if gmp_inr is None and gmp_pct is not None and upper_price > 0:
                gmp_inr = round(upper_price * (gmp_pct / 100.0), 2)
            implied = round(upper_price + float(gmp_inr), 2) if (gmp_inr is not None and upper_price > 0) else None
            out.append({
                "source": f"AI Reader · {str(q.get('source') or 'Web Report').strip()} (Unofficial)",
                "tier": "ai_web_reader",
                "gmp_inr": gmp_inr,
                "gmp_pct": gmp_pct if gmp_pct is not None else _pct_delta(gmp_inr, upper_price),
                "implied_price": implied,
                "vs_retail_pct": _pct_delta(implied, upper_price),
                "url": "",
                "as_of_ist": str(q.get("as_of") or now_ist_str),
            })
        return out
    except Exception:
        return []


def _search_gmp_web_and_read_pages(
    company: str,
    upper_price: float,
    now_ist_str: str,
    max_pages: int = MAX_WEB_PAGES_PER_IPO,
) -> List[Dict[str, Any]]:
    """Discovers up to max_pages web pages across Google News RSS + DuckDuckGo (with targeted GMP domains), reads them, and runs optional AI extraction."""
    quotes: List[Dict[str, Any]] = []
    candidate_urls: List[Tuple[str, str]] = []
    seen_urls = set()
    page_excerpts: List[Tuple[str, str, str]] = []

    latest_query = f'latest gmp of "{company}"'
    broad_query = f'"{company}" IPO GMP today grey market premium'
    site_filter = " OR ".join(f"site:{d}" for d in TARGET_GMP_DOMAINS[:6])
    targeted_query = f'latest gmp of "{company}" ({site_filter})'

    # 0. Gemini Google Search grounding (reads search result snippets directly & sorts newest first)
    if os.environ.get("GEMINI_API_KEY"):
        grounded_quotes = _search_google_direct_gmp_with_gemini(company, upper_price, now_ist_str)
        quotes.extend(grounded_quotes)

    # 1. Google News RSS search (yields titles/descriptions + pubDate + outbound links)
    for query in (latest_query, broad_query, targeted_query):
        gn_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-IN&gl=IN&ceid=IN:en"
        gn_resp = _safe_get(gn_url, timeout=6)
        if gn_resp is None:
            continue
        try:
            root = ET.fromstring(gn_resp.text)
            for item in root.findall(".//item")[:8]:
                title = _clean_html(item.findtext("title") or "")
                desc = _clean_html(item.findtext("description") or "")
                link = (item.findtext("link") or "").strip()
                pub_raw = (item.findtext("pubDate") or "").strip()
                snippet = f"{title} — {desc}"[:240]
                art_date = _extract_article_date_from_text(f"{title} {desc}")
                if not art_date and pub_raw:
                    try:
                        parsed_dt = email.utils.parsedate_to_datetime(pub_raw)
                        if parsed_dt.tzinfo is None:
                            parsed_dt = parsed_dt.replace(tzinfo=dt.timezone.utc)
                        art_date = parsed_dt.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
                    except Exception:
                        art_date = now_ist_str
                src_name = _friendly_source_name(link, "Google News")
                gmp_inr, gmp_pct = _extract_gmp_from_text(f"{title} {desc}", upper_price)
                if gmp_inr is not None or gmp_pct is not None:
                    implied = round(upper_price + gmp_inr, 2) if (gmp_inr is not None and upper_price > 0) else None
                    quotes.append({
                        "source": f"{src_name} (Search Snippet)",
                        "source_name": src_name,
                        "tier": "rss_news",
                        "gmp_inr": gmp_inr,
                        "gmp_pct": gmp_pct if gmp_pct is not None else _pct_delta(gmp_inr, upper_price),
                        "implied_price": implied,
                        "vs_retail_pct": _pct_delta(implied, upper_price),
                        "url": link,
                        "snippet": snippet,
                        "article_date": art_date or now_ist_str,
                        "from_snippet_only": True,
                        "as_of_ist": art_date or now_ist_str,
                    })
                if link and link not in seen_urls and len(candidate_urls) < max_pages:
                    seen_urls.add(link)
                    candidate_urls.append((link, src_name))
        except Exception:
            pass

    # 2. DuckDuckGo HTML search (reads direct search result snippets even if target site blocks opening)
    for query in (latest_query, targeted_query, broad_query):
        if len(candidate_urls) >= max_pages:
            break
        ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
        ddg_resp = _safe_get(ddg_url, timeout=7, referer="https://duckduckgo.com/")
        if ddg_resp is not None:
            try:
                for m in re.finditer(
                    r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>(?:.*?class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>)?',
                    ddg_resp.text,
                    flags=re.IGNORECASE | re.DOTALL,
                ):
                    raw_href = m.group(1)
                    title = _clean_html(m.group(2) or "")
                    snip = _clean_html(m.group(3) or "")
                    if "uddg=" in raw_href:
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_href).query)
                        target_url = qs.get("uddg", [""])[0]
                    else:
                        target_url = raw_href
                    if not target_url.startswith("http") or target_url in seen_urls:
                        continue
                    src_name = _friendly_source_name(target_url)
                    art_date = _extract_article_date_from_text(f"{title} {snip}") or now_ist_str
                    gmp_inr, gmp_pct = _extract_gmp_from_text(f"{title} {snip}", upper_price)
                    if gmp_inr is not None or gmp_pct is not None:
                        implied = round(upper_price + gmp_inr, 2) if (gmp_inr is not None and upper_price > 0) else None
                        quotes.append({
                            "source": f"{src_name} (Search Snippet)",
                            "source_name": src_name,
                            "tier": "google_search_snippet",
                            "gmp_inr": gmp_inr,
                            "gmp_pct": gmp_pct if gmp_pct is not None else _pct_delta(gmp_inr, upper_price),
                            "implied_price": implied,
                            "vs_retail_pct": _pct_delta(implied, upper_price),
                            "url": target_url,
                            "snippet": f"{title} — {snip}"[:240],
                            "article_date": art_date,
                            "from_snippet_only": True,
                            "as_of_ist": art_date,
                        })
                    seen_urls.add(target_url)
                    candidate_urls.append((target_url, src_name))
                    if len(candidate_urls) >= max_pages:
                        break
            except Exception:
                pass

    # 3. Read up to max_pages discovered pages with browser-like headers
    sess = requests.Session()
    tokens = _norm_tokens(company)
    for page_url, src_label in candidate_urls[:max_pages]:
        page_resp = _safe_get(page_url, timeout=6, session=sess)
        if page_resp is None:
            continue
        plain = _clean_html(page_resp.text)[:120000]
        if tokens and not any(t in plain.lower() for t in tokens[:2]):
            continue
        page_excerpts.append((src_label, page_url, plain))
        gmp_inr, gmp_pct = _extract_gmp_from_text(plain, upper_price)
        if gmp_inr is not None or gmp_pct is not None:
            implied = round(upper_price + gmp_inr, 2) if (gmp_inr is not None and upper_price > 0) else None
            quotes.append({
                "source": f"{src_label} (Web Page)",
                "tier": "unofficial_tracker",
                "gmp_inr": gmp_inr,
                "gmp_pct": gmp_pct if gmp_pct is not None else _pct_delta(gmp_inr, upper_price),
                "implied_price": implied,
                "vs_retail_pct": _pct_delta(implied, upper_price),
                "url": page_url,
                "as_of_ist": now_ist_str,
            })

    # 4. Optional AI extraction over fetched page excerpts when regex missed or GEMINI_API_KEY is configured
    if page_excerpts and os.environ.get("GEMINI_API_KEY"):
        ai_quotes = _extract_gmp_with_gemini(company, upper_price, page_excerpts, now_ist_str)
        quotes.extend(ai_quotes)

    # Deduplicate by (source, gmp_inr, gmp_pct) and sort newest first by article_date / as_of_ist
    dedup: List[Dict[str, Any]] = []
    seen_q = set()
    for q_row in quotes:
        k = (q_row["source"], q_row.get("gmp_inr"), q_row.get("gmp_pct"))
        if k not in seen_q:
            seen_q.add(k)
            dedup.append(q_row)
    dedup.sort(key=lambda r: -_parse_ist_timestamp(str(r.get("article_date") or r.get("as_of_ist") or "")))
    return dedup


def _build_gmp_lookup_table() -> List[Dict[str, Any]]:
    """Parses <tr> rows from public GMP tracker tables into isolated per-IPO entries."""
    entries: List[Dict[str, Any]] = []
    seen_keys = set()
    sources = [
        ("Investorgain Live GMP", "https://www.investorgain.com/report/live-ipo-gmp/331/"),
        ("IPOWatch GMP Table", "https://ipowatch.in/ipo-grey-market-premium-latest-ipo-gmp/"),
        ("Chittorgarh GMP", "https://www.chittorgarh.com/report/ipo-gmp-grey-market-premium/109/"),
        ("IPO Master GMP", "https://ipomaster.net/"),
        ("IPO4U GMP", "https://ipo4u.in/"),
    ]
    for src_name, url in sources:
        resp = _safe_get(url, timeout=8)
        if resp is None:
            continue
        try:
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, flags=re.IGNORECASE | re.DOTALL)
            for row_html in rows:
                cells = [
                    _clean_html(c)
                    for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, flags=re.IGNORECASE | re.DOTALL)
                ]
                cells = [c for c in cells if c]
                if len(cells) < 2:
                    continue
                co_cell = cells[0]
                tokens = _norm_tokens(co_cell)
                if not tokens or any(w in co_cell.lower() for w in ("company", "ipo name", "gmp", "price")):
                    continue

                gmp_inr: Optional[float] = None
                gmp_pct: Optional[float] = None
                for cell in cells[1:5]:
                    if gmp_inr is None:
                        m_val = re.match(
                            r"^[+-]?\s*₹?\s*(\d+(?:\.\d+)?)\s*(?:\(([+-]?\d+(?:\.\d+)?)\s*%\))?$",
                            cell.strip(),
                        )
                        if m_val:
                            v = float(m_val.group(1))
                            if -2000 <= v <= 3000:
                                gmp_inr = round(v, 2)
                            if m_val.group(2):
                                gmp_pct = round(float(m_val.group(2)), 2)
                    if gmp_pct is None:
                        m_p = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", cell)
                        if m_p:
                            pv = float(m_p.group(1))
                            if -90.0 <= pv <= 400.0:
                                gmp_pct = round(pv, 2)

                if gmp_inr is None and gmp_pct is None:
                    gmp_inr, gmp_pct = _extract_gmp_from_text(f"GMP {' | '.join(cells[1:])}", 0.0)

                if gmp_inr is not None or gmp_pct is not None:
                    key = f"{src_name}:{' '.join(tokens[:3])}"
                    if key not in seen_keys:
                        seen_keys.add(key)
                        entries.append({
                            "tokens": set(tokens),
                            "gmp_inr": gmp_inr,
                            "gmp_pct": gmp_pct,
                            "source": f"{src_name} (Unofficial)",
                            "url": url,
                        })
        except Exception:
            continue
    return entries


def _match_gmp_entries(company: str, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rec_tokens = set(_norm_tokens(company))
    if not rec_tokens:
        return []
    matches: List[Dict[str, Any]] = []
    for entry in entries:
        overlap = len(rec_tokens & entry["tokens"])
        needed = min(2, len(rec_tokens))
        if overlap >= needed:
            matches.append(entry)
    return matches


def fetch_gmp_signals(
    rec: IpoRecord,
    now_ist_str: str,
    has_manual_gmp_override: bool = False,
    gmp_entries: Optional[List[Dict[str, Any]]] = None,
    diag: Optional[Dict[str, int]] = None,
) -> Tuple[IpoRecord, str]:
    """Row-aware tracker table + extended web search/read + optional AI GMP discovery."""
    if diag is not None:
        diag["candidates_checked"] = diag.get("candidates_checked", 0) + 1
    if rec.status == "LISTED":
        if diag is not None:
            diag["skipped_listed"] = diag.get("skipped_listed", 0) + 1
        return rec, "skipped_listed"
    if has_manual_gmp_override:
        if diag is not None:
            diag["skipped_manual_override"] = diag.get("skipped_manual_override", 0) + 1
        return rec, "skipped_manual_override"

    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    collected_quotes: List[Dict[str, Any]] = []

    for matched in _match_gmp_entries(rec.company, gmp_entries or []):
        gmp_inr = matched.get("gmp_inr")
        gmp_pct = matched.get("gmp_pct")
        if gmp_inr is None and gmp_pct is not None and upper > 0:
            gmp_inr = round(upper * (float(gmp_pct) / 100.0), 2)
        if gmp_inr is not None or gmp_pct is not None:
            implied = round(upper + float(gmp_inr), 2) if (gmp_inr is not None and upper > 0) else None
            collected_quotes.append({
                "source": str(matched.get("source") or "GMP Table (Unofficial)"),
                "tier": "unofficial_tracker",
                "gmp_inr": gmp_inr,
                "gmp_pct": gmp_pct if gmp_pct is not None else _pct_delta(gmp_inr, upper),
                "implied_price": implied,
                "vs_retail_pct": _pct_delta(implied, upper),
                "url": str(matched.get("url") or ""),
                "as_of_ist": now_ist_str,
            })

    web_quotes = _search_gmp_web_and_read_pages(rec.company, upper, now_ist_str, max_pages=MAX_WEB_PAGES_PER_IPO)
    collected_quotes.extend(web_quotes)

    if web_quotes:
        rec.google_search_gmp_results = sorted(
            web_quotes,
            key=lambda r: -_parse_ist_timestamp(str(r.get("article_date") or r.get("as_of_ist") or "")),
        )[:10]

    if collected_quotes:
        rec.gmp_quotes = collected_quotes
        inr_vals = [float(q["gmp_inr"]) for q in collected_quotes if q.get("gmp_inr") is not None]
        pct_vals = [float(q["gmp_pct"]) for q in collected_quotes if q.get("gmp_pct") is not None]
        if inr_vals:
            rec.gmp_inr = round(statistics.mean(inr_vals), 2)
        if pct_vals:
            rec.gmp_pct = round(statistics.mean(pct_vals), 2)
        rec.gmp_source = f"Avg of {len(collected_quotes)} unofficial source(s)"
        rec.gmp_updated_at_ist = now_ist_str
        for q in collected_quotes:
            _add_source(rec, q["source"])
        if diag is not None:
            if any(q.get("tier") == "ai_web_reader" for q in web_quotes):
                diag["ai_reader_hits"] = diag.get("ai_reader_hits", 0) + 1
            if web_quotes:
                diag["web_search_hits"] = diag.get("web_search_hits", 0) + 1
            if len(collected_quotes) > len(web_quotes):
                diag["tracker_hits"] = diag.get("tracker_hits", 0) + 1
        return rec, "multi_source_hit"

    if diag is not None:
        diag["unresolved_count"] = diag.get("unresolved_count", 0) + 1
    return rec, "unresolved"


def fetch_ipo_news_and_extract_signals(rec: IpoRecord, now_ist: dt.datetime) -> IpoRecord:
    q = urllib.parse.quote(f'"{rec.company}" IPO subscription OR lot size OR allotment OR listing')
    url = f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
    headlines: List[str] = []
    resp = _safe_get(url, timeout=7)
    if resp is not None:
        try:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:8]:
                t_el = item.find("title")
                d_el = item.find("description")
                p_el = item.find("pubDate")
                if t_el is None or not t_el.text:
                    continue
                title = _clean_html(t_el.text)
                desc = _clean_html(d_el.text) if d_el is not None and d_el.text else ""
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
                _backfill_from_text(rec, f"{title} {desc}", now_ist.year)
                m_list = re.search(r"lists?\s+(?:at|on\s+\w+\s+at)\s*₹?\s*(\d[\d,]*(?:\.\d+)?)", title, flags=re.IGNORECASE)
                if m_list and rec.actual_listing_price is None and not rec.override_applied:
                    rec.actual_listing_price = float(m_list.group(1).replace(",", ""))
                    rec.status = "LISTED"
            _add_source(rec, "Google News India RSS")
        except Exception:
            pass
    rec.headlines = headlines[:6]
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
        shni_lots = max(2, math.ceil(200001.0 / lot_amt))
        bhni_lots = max(shni_lots + 1, math.ceil(1000001.0 / lot_amt))
        rec.lot_distribution = {
            "retail": {"min_lots": 1, "min_shares": rec.lot_size, "min_amount_inr": lot_amt},
            "shni_2l_to_10l": {"min_lots": shni_lots, "min_shares": shni_lots * rec.lot_size, "min_amount_inr": round(shni_lots * lot_amt, 2)},
            "bhni_10l_plus": {"min_lots": bhni_lots, "min_shares": bhni_lots * rec.lot_size, "min_amount_inr": round(bhni_lots * lot_amt, 2)},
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


def sync_gmp_fields(rec: IpoRecord, updated_at_ist: str = "") -> IpoRecord:
    """Compute derived unofficial GMP fields separately from Expected Listing Price."""
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if rec.gmp_inr is not None and upper > 0:
        rec.gmp_implied_price = round(upper + rec.gmp_inr, 2)
        rec.gmp_pct = round((rec.gmp_inr / upper) * 100.0, 2)
    elif rec.gmp_pct is not None and upper > 0:
        rec.gmp_inr = round(upper * (rec.gmp_pct / 100.0), 2)
        rec.gmp_implied_price = round(upper + rec.gmp_inr, 2)
    if (rec.gmp_inr is not None or rec.gmp_pct is not None) and updated_at_ist:
        if not rec.gmp_updated_at_ist:
            rec.gmp_updated_at_ist = updated_at_ist
        if not rec.gmp_source:
            rec.gmp_source = "Override / Manual"
    return rec


def estimate_pre_open_listing_price(
    rec: IpoRecord, macro_bias_pct: float = 0.0, open_pipeline_cr: float = 0.0, recent_listing_avg_pct: float = 0.0
) -> IpoRecord:
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if upper <= 0:
        return rec
    anchors = [upper]
    basis = ["Upper Band"]
    if rec.eps_ttm and rec.peer_pe_median and rec.eps_ttm > 0 and rec.peer_pe_median > 0:
        disc = 0.78 if rec.segment == "MAINBOARD" else 0.70
        if rec.issue_size_cr > 0 and rec.ofs_cr >= 0.85 * rec.issue_size_cr:
            disc -= 0.05
        anchors.append(rec.eps_ttm * rec.peer_pe_median * disc)
        basis.append(f"Peer P/E {rec.peer_pe_median:.1f}x")

    quality_adj = 0.0
    if rec.issue_size_cr > 0 and rec.fresh_issue_cr > 0:
        fresh_ratio = rec.fresh_issue_cr / rec.issue_size_cr
        quality_adj += (fresh_ratio - 0.50) * 0.12
    elif rec.issue_size_cr > 0 and rec.ofs_cr >= 0.95 * rec.issue_size_cr:
        quality_adj -= 0.03
    if rec.roe_pct is not None:
        quality_adj += max(-0.08, min(0.10, (rec.roe_pct - 18.0) * 0.004))
    if rec.debt_to_equity is not None and rec.debt_to_equity > 1.5:
        quality_adj -= 0.06
    quality_adj -= min(0.14, 0.032 * len(rec.risk_flags))

    total_reviews = rec.broker_apply + rec.broker_avoid
    broker_adj = ((rec.broker_apply - rec.broker_avoid) / total_reviews) * 0.08 if total_reviews > 0 else 0.0

    demand_adj = 0.0
    if rec.total_x > 0:
        demand_adj += min(0.32, (rec.total_x ** 0.48) * 0.042)
        if rec.qib_x >= 10.0:
            demand_adj += 0.08
        if rec.hni_x >= 15.0:
            demand_adj += 0.05
        basis.append(f"Sub {rec.total_x:.1f}x")

    congestion_adj = -0.025 if open_pipeline_cr >= 8000.0 else (-0.01 if open_pipeline_cr >= 4000.0 else 0.0)
    peer_list_adj = max(-0.04, min(0.04, (recent_listing_avg_pct / 100.0) * 0.20))
    total_macro_adj = (macro_bias_pct / 100.0) + congestion_adj + peer_list_adj

    rec.quality_adj_pct = round(quality_adj * 100.0, 2)
    rec.broker_adj_pct = round(broker_adj * 100.0, 2)
    rec.demand_adj_pct = round(demand_adj * 100.0, 2)
    rec.macro_regime_adj_pct = round(total_macro_adj * 100.0, 2)

    base_price = (sum(anchors) / len(anchors)) * (1.0 + quality_adj + broker_adj + demand_adj + total_macro_adj)
    spread = 0.14 if rec.total_x == 0 else max(0.08, 0.17 - min(0.08, rec.total_x * 0.0015))
    rec.expected_listing_bear = round(max(upper * 0.72, base_price * (1.0 - spread)), 2)
    rec.expected_listing_base = round(max(upper * 0.78, base_price), 2)
    rec.expected_listing_bull = round(base_price * (1.0 + spread), 2)
    rec.expected_gain_pct_base = round(((rec.expected_listing_base - upper) / upper) * 100.0, 2)

    if rec.lot_size > 0:
        gain_per_sh = rec.expected_listing_base - upper
        rec.expected_retail_lot_gain_inr = round(gain_per_sh * rec.lot_size, 2)
        shni_shares = rec.lot_distribution.get("shni_2l_to_10l", {}).get("min_shares", rec.lot_size * 14)
        rec.expected_shni_lot_gain_inr = round(gain_per_sh * shni_shares, 2)

    rec.confidence_pct = round(min(90.0, 42.0 + (14.0 if len(anchors) > 1 else 0.0) + (18.0 if rec.total_x > 0 else 0.0)), 1)
    rec.pricing_basis = " · ".join(basis + (["Override"] if rec.override_applied else []))
    return rec


def _attach_retail_deltas(rec_dict: Dict[str, Any]) -> Dict[str, Any]:
    retail_price = float(rec_dict.get("price_high") or rec_dict.get("price_low") or 0.0)
    rec_dict["retail_cutoff_price"] = retail_price if retail_price > 0 else None
    rec_dict["model_bear_vs_retail_pct"] = _pct_delta(rec_dict.get("expected_listing_bear"), retail_price)
    rec_dict["model_base_vs_retail_pct"] = _pct_delta(rec_dict.get("expected_listing_base"), retail_price)
    rec_dict["model_bull_vs_retail_pct"] = _pct_delta(rec_dict.get("expected_listing_bull"), retail_price)
    rec_dict["gmp_implied_vs_retail_pct"] = _pct_delta(rec_dict.get("gmp_implied_price"), retail_price)
    rec_dict["actual_vs_retail_pct"] = _pct_delta(rec_dict.get("actual_listing_price"), retail_price)
    return rec_dict


def _has_manual_gmp_override(override_doc: Dict, slug: str) -> bool:
    overrides = override_doc.get("overrides") or {}
    entry = overrides.get(slug)
    if not isinstance(entry, dict):
        return False
    fields = entry.get("fields") or {}
    cleared = set(entry.get("cleared_fields") or [])
    if {"gmp_inr", "gmp_pct", "gmp_source"} & cleared:
        return True
    return any(fields.get(k) not in (None, "") for k in ("gmp_inr", "gmp_pct", "gmp_source"))




def _parse_ist_timestamp(ts_str: str) -> float:
    """Parse an IST/HTTP timestamp string to epoch seconds for newest-GMP selection."""
    if not ts_str:
        return 0.0
    s = str(ts_str).strip()
    s_clean = re.sub(r"\s+IST$", "", s, flags=re.IGNORECASE).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt_obj = dt.datetime.strptime(s_clean, fmt).replace(tzinfo=IST)
            return dt_obj.timestamp()
        except Exception:
            pass
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except Exception:
        return 0.0


def _select_newest_gmp_quote(
    quotes: List[Dict[str, Any]],
    upper_price: float,
    fallback_ts: str = "",
) -> Optional[Dict[str, Any]]:
    """Return the freshest quote using tier priority + parsed timestamp as tiebreaker."""
    if not quotes:
        return None
    tier_rank = {
        "manual_override": 4,
        "ai_web_reader": 3,
        "rss_news": 2,
        "unofficial_tracker": 1,
    }
    best: Optional[Dict[str, Any]] = None
    best_key: Tuple[float, int, int] = (-1.0, -1, -1)
    for idx, q in enumerate(quotes):
        has_val = 1 if (q.get("gmp_inr") is not None or q.get("gmp_pct") is not None) else 0
        if not has_val:
            continue
        ts_val = _parse_ist_timestamp(q.get("as_of_ist") or fallback_ts)
        t_rank = tier_rank.get(str(q.get("tier") or ""), 0)
        key = (ts_val, t_rank, -idx)
        if key > best_key:
            best_key = key
            best = q
    if best is None:
        return None
    q_inr = best.get("gmp_inr")
    q_pct = best.get("gmp_pct")
    q_imp = best.get("implied_price")
    if q_imp is None and q_inr is not None and upper_price > 0:
        q_imp = round(upper_price + float(q_inr), 2)
    return {
        "source": best.get("source") or "Unofficial GMP",
        "tier": best.get("tier") or "unofficial_tracker",
        "gmp_inr": q_inr,
        "gmp_pct": q_pct if q_pct is not None else _pct_delta(q_inr, upper_price),
        "implied_price": q_imp,
        "vs_retail_pct": _pct_delta(q_imp, upper_price),
        "url": best.get("url") or "",
        "as_of_ist": best.get("as_of_ist") or fallback_ts,
    }


def _build_gmp_rumours_payload(records: List[Dict[str, Any]], now_ist_str: str) -> Dict[str, Any]:
    by_ipo: Dict[str, Dict[str, Any]] = {}
    source_rollup: Dict[str, Dict[str, Any]] = {}

    for rec in records:
        canon_slug = _canonical_slug(rec["slug"], rec.get("company", ""))
        upper = float(rec.get("price_high") or rec.get("price_low") or 0.0)
        quotes: List[Dict[str, Any]] = []
        for q in (rec.get("gmp_quotes") or []):
            q_inr = q.get("gmp_inr")
            q_imp = q.get("implied_price")
            if q_imp is None and q_inr is not None and upper > 0:
                q_imp = round(upper + float(q_inr), 2)
            quotes.append({
                **q,
                "implied_price": q_imp,
                "vs_retail_pct": _pct_delta(q_imp, upper),
            })

        if not quotes and (rec.get("gmp_inr") is not None or rec.get("gmp_pct") is not None):
            gmp_inr = rec.get("gmp_inr")
            gmp_pct = rec.get("gmp_pct")
            implied = round(upper + float(gmp_inr), 2) if (gmp_inr is not None and upper > 0) else None
            quotes.append({
                "source": rec.get("gmp_source") or "Override / Manual",
                "tier": "manual_override" if rec.get("override_applied") else "unofficial_tracker",
                "gmp_inr": gmp_inr,
                "gmp_pct": gmp_pct,
                "implied_price": implied,
                "vs_retail_pct": _pct_delta(implied, upper),
                "url": "",
                "as_of_ist": rec.get("gmp_updated_at_ist") or now_ist_str,
            })

        existing = by_ipo.get(canon_slug)
        if existing:
            existing_quotes = existing.get("quotes") or []
            existing_has_px = float(existing.get("price_high") or 0) > 0
            if (existing_quotes or existing_has_px) and len(existing_quotes) >= len(quotes):
                continue

        for q in quotes:
            src_name = q["source"]
            bucket = source_rollup.setdefault(src_name, {"source": src_name, "tier": q.get("tier", "unofficial_tracker"), "count": 0, "gmp_values": []})
            bucket["count"] += 1
            if q.get("gmp_inr") is not None:
                bucket["gmp_values"].append(float(q["gmp_inr"]))

        inr_vals = [float(q["gmp_inr"]) for q in quotes if q.get("gmp_inr") is not None]
        pct_vals = [float(q["gmp_pct"]) for q in quotes if q.get("gmp_pct") is not None]
        imp_vals = [float(q["implied_price"]) for q in quotes if q.get("implied_price") is not None]
        avg_imp = round(statistics.mean(imp_vals), 2) if imp_vals else None

        newest_quote = _select_newest_gmp_quote(quotes, upper, now_ist_str)

        by_ipo[canon_slug] = {
            "slug": canon_slug,
            "company": rec["company"],
            "status": rec["status"],
            "price_high": upper,
            "retail_cutoff_price": upper if upper > 0 else None,
            "model_base_price": rec.get("expected_listing_base"),
            "model_base_vs_retail_pct": _pct_delta(rec.get("expected_listing_base"), upper),
            "newest": newest_quote,
            "google_search_results": sorted(
                list(rec.get("google_search_gmp_results") or []),
                key=lambda r: -_parse_ist_timestamp(str(r.get("article_date") or r.get("as_of_ist") or "")),
            )[:10],
            "quotes": quotes,
            "stats": {
                "quote_count": len(quotes),
                "avg_gmp_inr": round(statistics.mean(inr_vals), 2) if inr_vals else None,
                "median_gmp_inr": round(statistics.median(inr_vals), 2) if inr_vals else None,
                "min_gmp_inr": round(min(inr_vals), 2) if inr_vals else None,
                "max_gmp_inr": round(max(inr_vals), 2) if inr_vals else None,
                "spread_inr": round(max(inr_vals) - min(inr_vals), 2) if len(inr_vals) >= 2 else 0.0,
                "avg_gmp_pct": round(statistics.mean(pct_vals), 2) if pct_vals else None,
                "avg_implied_price": avg_imp,
                "avg_vs_retail_pct": _pct_delta(avg_imp, upper),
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
        "official_sources_note": "NSE/BSE/SEBI filings publish issue price, subscription, and listing dates—not GMP. All GMP rows are unofficial dealer/tracker quotes or manual overrides.",
        "top_sources": top_sources[:15],
        "newest_gmp": newest_feed[:20],
        "by_ipo": by_ipo,
    }


def run_ipo_monitor(out_dir: str = "output") -> Dict:
    os.makedirs(out_dir, exist_ok=True)
    now_ist = dt.datetime.now(IST)
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S %Z")
    today = now_ist.date()
    today_iso = today.strftime("%Y-%m-%d")

    macro = fetch_macro_regime()
    override_doc = load_ipo_overrides(out_dir)
    merged_records: Dict[str, IpoRecord] = _load_state(out_dir)

    candidates: List[IpoRecord] = []
    candidates.extend(fetch_nse_live_and_upcoming_ipos(today))
    candidates.extend(fetch_groww_dashboard_ipos(today))
    candidates.extend(fetch_rss_calendar_ipos(today))

    for rec in candidates:
        c_slug = _canonical_slug(rec.slug, rec.company)
        rec.slug = c_slug
        if c_slug in merged_records:
            _merge_record(merged_records[c_slug], rec)
        else:
            merged_records[c_slug] = rec

    gmp_entries = _build_gmp_lookup_table()
    gmp_diag: Dict[str, int] = {
        "candidates_checked": 0,
        "web_search_hits": 0,
        "ai_reader_hits": 0,
        "tracker_hits": 0,
        "skipped_listed": 0,
        "skipped_manual_override": 0,
        "unresolved_count": 0,
    }

    def _enrich(slug: str) -> IpoRecord:
        rec = merged_records[slug]
        rec = fetch_ipo_news_and_extract_signals(rec, now_ist)
        rec, _ = fetch_gmp_signals(
            rec,
            now_ist_str,
            has_manual_gmp_override=_has_manual_gmp_override(override_doc, slug),
            gmp_entries=gmp_entries,
            diag=gmp_diag,
        )
        return rec

    enriched_map: Dict[str, IpoRecord] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_enrich, slug): slug for slug in list(merged_records.keys())}
        for fut in as_completed(futures):
            try:
                r = fut.result()
                enriched_map[r.slug] = r
            except Exception:
                pass

    # Re-apply manual overrides AFTER enrichment so explicit GMP/field overrides always win
    override_summary = apply_ipo_overrides(enriched_map, override_doc, today.year, today_iso=today_iso)

    active_objs: List[IpoRecord] = []
    for rec in enriched_map.values():
        rec = fetch_actual_listing_price_if_listed(rec, today)
        rec = compute_lot_and_qib_tables(rec)
        rec = sync_gmp_fields(rec, now_ist_str)
        if _should_keep_in_lifecycle(rec, today):
            active_objs.append(rec)

    _save_state(out_dir, active_objs)

    open_pipeline_cr = sum(r.issue_size_cr for r in active_objs if r.status == "OPEN")
    recent_gains = [r.actual_listing_gain_pct for r in active_objs if r.status == "LISTED" and r.actual_listing_gain_pct is not None]
    recent_listing_avg_pct = round(statistics.mean(recent_gains), 2) if recent_gains else 0.0

    records: List[Dict] = []
    for rec in active_objs:
        rec = estimate_pre_open_listing_price(rec, macro["computed_macro_bias_pct"], open_pipeline_cr, recent_listing_avg_pct)
        rec_dict = _attach_retail_deltas(asdict(rec))
        retail_px = float(rec_dict.get("retail_cutoff_price") or 0.0)
        newest_q = _select_newest_gmp_quote(rec_dict.get("gmp_quotes") or [], retail_px, now_ist_str)
        if newest_q is None and (rec_dict.get("gmp_inr") is not None or rec_dict.get("gmp_pct") is not None):
            n_inr = rec_dict.get("gmp_inr")
            n_imp = rec_dict.get("gmp_implied_price")
            if n_imp is None and n_inr is not None and retail_px > 0:
                n_imp = round(retail_px + float(n_inr), 2)
            newest_q = {
                "source": rec_dict.get("gmp_source") or "Unofficial GMP",
                "tier": "manual_override" if rec_dict.get("override_applied") else "unofficial_tracker",
                "gmp_inr": n_inr,
                "gmp_pct": rec_dict.get("gmp_pct"),
                "implied_price": n_imp,
                "vs_retail_pct": _pct_delta(n_imp, retail_px),
                "url": "",
                "as_of_ist": rec_dict.get("gmp_updated_at_ist") or now_ist_str,
            }
        if newest_q:
            rec_dict["newest_gmp_inr"] = newest_q.get("gmp_inr")
            rec_dict["newest_gmp_pct"] = newest_q.get("gmp_pct")
            rec_dict["newest_gmp_implied_price"] = newest_q.get("implied_price")
            rec_dict["newest_gmp_source"] = newest_q.get("source") or ""
            rec_dict["newest_gmp_updated_at_ist"] = newest_q.get("as_of_ist") or ""
            rec_dict["newest_gmp_url"] = newest_q.get("url") or ""
            rec_dict["newest_gmp_vs_retail_pct"] = newest_q.get("vs_retail_pct")
        records.append(rec_dict)

    order = {"OPEN": 0, "CLOSED": 1, "UPCOMING": 2, "LISTED": 3}
    records.sort(key=lambda r: (order.get(r["status"], 9), r.get("open_date") or "9999-99-99"))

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
        "market_bias_pct": macro["computed_macro_bias_pct"],
        "macro_regime": {**macro, "open_pipeline_cr": round(open_pipeline_cr, 2), "recent_listing_avg_pct": recent_listing_avg_pct},
        "disclaimer": "Pre-open listing estimates are algorithmic projections from public filings, peer multiples, broker consensus, live subscription, and macro indicators—not unofficial GMP or guaranteed returns. Optional GMP fields reflect separate unofficial tracker/search quotes or manual overrides.",
        "counts": {
            "total": len(records),
            "open": sum(1 for r in records if r["status"] == "OPEN"),
            "closed": sum(1 for r in records if r["status"] == "CLOSED"),
            "upcoming": sum(1 for r in records if r["status"] == "UPCOMING"),
            "listed": sum(1 for r in records if r["status"] == "LISTED"),
        },
        "ipos": records,
    }

    with open(os.path.join(out_dir, "ipos_latest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    rumours_payload = _build_gmp_rumours_payload(records, now_ist_str)
    with open(os.path.join(out_dir, "gmp_rumours.json"), "w", encoding="utf-8") as f:
        json.dump(rumours_payload, f, indent=2, ensure_ascii=False)

    return payload


if __name__ == "__main__":
    res = run_ipo_monitor()
    print(f"IPO Monitor complete at {res['generated_at_ist']} | {res['counts']} | Overrides={res['overrides_meta']['applied_count']} | GMP={res['gmp_diagnostics']} | MacroBias={res['market_bias_pct']}%")
