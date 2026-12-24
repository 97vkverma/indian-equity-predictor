import datetime as dt
import email.utils
import json
import math
import os
import re
import statistics
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
LISTED_RETENTION_DAYS = 7
CLOSED_STALE_DAYS = 21

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

# Known fallback seed for IPOs that closed right before state persistence existed
SEED_CLOSED_AWAITING_LISTING: List[Dict] = [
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
        "registrar": "MUFG Intime India Private Limited",
        "qib_x": 238.53,
        "hni_x": 127.41,
        "bhni_x": 133.99,
        "shni_x": 114.26,
        "retail_x": 26.53,
        "total_x": 108.72,
        "total_applications": 6009571,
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
    }
]


@dataclass
class IpoRecord:
    slug: str
    company: str
    segment: str = "MAINBOARD"          # MAINBOARD | SME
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

    # KPIs, Financials & Peers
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

    # Lot Distribution & Reservation
    lot_distribution: Dict = field(default_factory=dict)
    reservation_breakup: Dict = field(default_factory=dict)

    # Live Subscription & QIB Interest Cost
    qib_x: float = 0.0
    hni_x: float = 0.0
    bhni_x: float = 0.0
    shni_x: float = 0.0
    retail_x: float = 0.0
    total_x: float = 0.0
    total_applications: int = 0
    qib_interest_cost_per_share: Dict[str, float] = field(default_factory=dict)

    # Broker Reviews, News & Qualitative
    broker_apply: int = 0
    broker_neutral: int = 0
    broker_avoid: int = 0
    broker_reviews: List[Dict] = field(default_factory=list)
    strengths: List[str] = field(default_factory=list)
    risk_flags: List[str] = field(default_factory=list)
    headlines: List[str] = field(default_factory=list)
    sources_used: List[str] = field(default_factory=list)

    # Listing-Day Mechanics & Macro Regime Adjustments
    day1_circuit_band_pct: float = 20.0
    macro_regime_adj_pct: float = 0.0
    quality_adj_pct: float = 0.0
    broker_adj_pct: float = 0.0
    demand_adj_pct: float = 0.0

    # Pre-Open & Live Expected Listing Calculations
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
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = (
        txt.replace("&amp;", "&")
        .replace("&nbsp;", " ")
        .replace("&#8377;", "₹")
        .replace("&rsquo;", "'")
        .replace("&quot;", '"')
    )
    return re.sub(r"\s+", " ", txt).strip()


def _parse_float(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", str(text))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except Exception:
        return None


def _is_iso_date(s: str) -> bool:
    return bool(s and re.match(r"^\d{4}-\d{2}-\d{2}$", s))


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _parse_date_iso(text: str, ref_year: int) -> str:
    if not text:
        return ""
    s = _clean_html(text)
    for fmt in ("%b %d, %Y", "%d %b %Y", "%d %b, %Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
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
    return s


def _infer_status(
    open_iso: str,
    close_iso: str,
    listing_iso: str,
    today_iso: str,
    raw_status: str = "",
    has_listing_price: bool = False,
) -> str:
    rs = (raw_status or "").upper()
    if has_listing_price or "LISTED" in rs:
        return "LISTED"
    if _is_iso_date(listing_iso) and today_iso >= listing_iso:
        return "LISTED"
    if _is_iso_date(open_iso) and _is_iso_date(close_iso):
        if today_iso < open_iso:
            return "UPCOMING"
        if open_iso <= today_iso <= close_iso:
            return "OPEN"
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
    """Safely merges non-empty fields from incoming into target without losing cached data."""
    for f_name in (
        "open_date", "close_date", "allotment_date", "listing_date", "registrar"
    ):
        inc_v = getattr(incoming, f_name)
        if inc_v and not getattr(target, f_name):
            setattr(target, f_name, inc_v)

    for num_f in (
        "price_low", "price_high", "lot_size", "issue_size_cr",
        "fresh_issue_cr", "ofs_cr", "total_applications"
    ):
        inc_v = getattr(incoming, num_f)
        if inc_v and getattr(target, num_f) == 0:
            setattr(target, num_f, inc_v)

    for max_f in ("qib_x", "hni_x", "bhni_x", "shni_x", "retail_x", "total_x"):
        setattr(target, max_f, max(getattr(target, max_f), getattr(incoming, max_f)))

    for opt_f in (
        "eps_ttm", "pe_pre_ipo", "pe_post_ipo", "peer_pe_median",
        "roe_pct", "roce_pct", "debt_to_equity", "revenue_latest_cr",
        "ebitda_latest_cr", "pat_latest_cr", "pat_margin_pct",
        "net_worth_cr", "borrowings_cr", "waca_inr", "actual_listing_price"
    ):
        inc_v = getattr(incoming, opt_f)
        if inc_v is not None and getattr(target, opt_f) is None:
            setattr(target, opt_f, inc_v)

    if incoming.broker_apply > target.broker_apply:
        target.broker_apply = incoming.broker_apply
    if incoming.broker_neutral > target.broker_neutral:
        target.broker_neutral = incoming.broker_neutral
    if incoming.broker_avoid > target.broker_avoid:
        target.broker_avoid = incoming.broker_avoid
    if not target.broker_reviews and incoming.broker_reviews:
        target.broker_reviews = list(incoming.broker_reviews)
    if not target.peers and incoming.peers:
        target.peers = list(incoming.peers)

    for s in incoming.sources_used:
        _add_source(target, s)
    return target


def _load_state(out_dir: str) -> Dict[str, IpoRecord]:
    """Loads previously seen IPOs from output/ipos_state.json so closed-but-not-listed issues persist."""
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
                        state[filtered["slug"]] = IpoRecord(**filtered)
        except Exception:
            pass

    # Seed known closed-awaiting-listing IPOs if not yet tracked
    for seed in SEED_CLOSED_AWAITING_LISTING:
        if seed["slug"] not in state:
            filtered = {k: v for k, v in seed.items() if k in valid_fields}
            state[filtered["slug"]] = IpoRecord(**filtered)
    return state


def _save_state(out_dir: str, records: List[IpoRecord]) -> None:
    try:
        with open(os.path.join(out_dir, "ipos_state.json"), "w", encoding="utf-8") as f:
            json.dump([asdict(r) for r in records], f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _should_keep_in_lifecycle(rec: IpoRecord, today: dt.date) -> bool:
    today_iso = today.strftime("%Y-%m-%d")
    has_list_px = rec.actual_listing_price is not None and rec.actual_listing_price > 0
    rec.status = _infer_status(
        rec.open_date,
        rec.close_date,
        rec.listing_date,
        today_iso,
        raw_status=rec.status,
        has_listing_price=has_list_px,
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


# ---------------------------------------------------------------------------
# 1. LIVE MACRO & MARKET REGIME SNAPSHOT
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# 2. LIVE IPO DISCOVERY (NSE CURRENT + UPCOMING + CHITTORGARH)
# ---------------------------------------------------------------------------
def _parse_nse_items(items: list, today: dt.date, source_label: str, default_status: str) -> List[IpoRecord]:
    out: List[IpoRecord] = []
    today_iso = today.strftime("%Y-%m-%d")
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("companyName") or item.get("symbol") or "").strip()
        if not name:
            continue
        slug = _slugify(name)
        series = str(item.get("series") or "EQ").upper()
        segment = "SME" if ("SME" in series or series == "SM") else "MAINBOARD"
        band = str(item.get("issuePrice") or item.get("priceBand") or "")
        nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", band)]
        p_low = nums[0] if nums else 0.0
        p_high = nums[-1] if nums else p_low
        open_dt = _parse_date_iso(str(item.get("issueStartDate") or ""), today.year)
        close_dt = _parse_date_iso(str(item.get("issueEndDate") or ""), today.year)
        status = _infer_status(
            open_dt, close_dt, "", today_iso, str(item.get("status") or default_status)
        )
        sub_x = _parse_float(str(item.get("noOfTime") or item.get("subscription") or "")) or 0.0
        lot_sz = int(_parse_float(str(item.get("lotSize") or item.get("marketLot") or "")) or 0)
        issue_cr = _parse_float(str(item.get("issueSize") or "")) or 0.0

        rec = IpoRecord(
            slug=slug,
            company=name,
            segment=segment,
            status=status,
            price_low=p_low,
            price_high=p_high,
            lot_size=lot_sz,
            issue_size_cr=issue_cr,
            open_date=open_dt,
            close_date=close_dt,
            confirmed_dates=_is_iso_date(open_dt),
            total_x=sub_x,
        )
        _add_source(rec, source_label)
        out.append(rec)
    return out


def fetch_nse_live_and_upcoming_ipos(today: dt.date) -> List[IpoRecord]:
    records: List[IpoRecord] = []
    try:
        sess = requests.Session()
        sess.headers.update(HEADERS)
        sess.get("https://www.nseindia.com", timeout=6)

        # 1. Currently OPEN IPOs
        r_cur = sess.get("https://www.nseindia.com/api/ipo-current-issue", timeout=8)
        if r_cur.status_code == 200 and isinstance(r_cur.json(), list):
            records.extend(_parse_nse_items(r_cur.json(), today, "NSE India IPO API", "OPEN"))

        # 2. UPCOMING IPOs with confirmed dates
        r_upc = sess.get("https://www.nseindia.com/api/all-upcoming-issues?category=ipo", timeout=8)
        if r_upc.status_code == 200 and isinstance(r_upc.json(), list):
            records.extend(_parse_nse_items(r_upc.json(), today, "NSE Upcoming IPO API", "UPCOMING"))
    except Exception:
        pass
    return records


def fetch_chittorgarh_ipos(today: dt.date) -> List[Tuple[IpoRecord, str]]:
    year = today.year
    today_iso = today.strftime("%Y-%m-%d")
    urls = [
        ("MAINBOARD", f"https://www.chittorgarh.com/report/mainboard-ipo-list-in-india-bse-nse/83/?year={year}"),
        ("SME", f"https://www.chittorgarh.com/report/sme-ipo-list-in-india-bse-nse/84/?year={year}"),
    ]
    found: List[Tuple[IpoRecord, str]] = []

    for segment, url in urls:
        try:
            resp = requests.get(url, timeout=10, headers=HEADERS)
            if resp.status_code != 200:
                continue
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, flags=re.DOTALL | re.IGNORECASE)
            for row_html in rows:
                cols = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, flags=re.DOTALL | re.IGNORECASE)
                if len(cols) < 5:
                    continue
                link_m = re.search(r'href=["\']([^"\']+/ipo/[^"\']+)["\']', cols[0], flags=re.IGNORECASE)
                if not link_m:
                    continue
                detail_url = link_m.group(1)
                if detail_url.startswith("/"):
                    detail_url = "https://www.chittorgarh.com" + detail_url
                company = _clean_html(cols[0])
                if not company or "issuer company" in company.lower():
                    continue

                open_dt = _parse_date_iso(cols[1], year) if len(cols) > 1 else ""
                close_dt = _parse_date_iso(cols[2], year) if len(cols) > 2 else ""
                listing_dt = _parse_date_iso(cols[3], year) if len(cols) > 3 else ""

                parsed_dates = [
                    dt.date.fromisoformat(d)
                    for d in (open_dt, close_dt, listing_dt)
                    if _is_iso_date(d)
                ]
                if parsed_dates and not any(-21 <= (d - today).days <= 60 for d in parsed_dates):
                    continue

                band_txt = _clean_html(cols[4]) if len(cols) > 4 else ""
                band_nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", band_txt)]
                p_low = band_nums[0] if band_nums else 0.0
                p_high = band_nums[-1] if band_nums else p_low
                lot_sz = int(_parse_float(_clean_html(cols[5])) or 0) if len(cols) > 5 else 0
                issue_cr = (_parse_float(_clean_html(cols[6])) or 0.0) if len(cols) > 6 else 0.0

                rec = IpoRecord(
                    slug=_slugify(company),
                    company=company,
                    segment=segment,
                    status=_infer_status(open_dt, close_dt, listing_dt, today_iso),
                    price_low=p_low,
                    price_high=p_high,
                    lot_size=lot_sz,
                    issue_size_cr=issue_cr,
                    open_date=open_dt,
                    close_date=close_dt,
                    listing_date=listing_dt,
                    confirmed_dates=_is_iso_date(open_dt),
                )
                _add_source(rec, "Chittorgarh IPO Tracker")
                found.append((rec, detail_url))
        except Exception:
            pass
    return found


# ---------------------------------------------------------------------------
# 3. DEEP RHP / DETAIL PAGE + NEWS-SNIPPET BACKFILL (FIXES 0 / TBA BOXES)
# ---------------------------------------------------------------------------
def enrich_from_detail_page(rec: IpoRecord, detail_url: str) -> IpoRecord:
    if not detail_url:
        return rec
    try:
        resp = requests.get(detail_url, timeout=9, headers=HEADERS)
        if resp.status_code != 200:
            return rec
        html = resp.text
        plain = _clean_html(html)

        m_fresh = re.search(r"Fresh\s+Issue[^₹]*₹\s*([\d,]+(?:\.\d+)?)\s*Cr", plain, flags=re.IGNORECASE)
        if m_fresh:
            rec.fresh_issue_cr = float(m_fresh.group(1).replace(",", ""))
        m_ofs = re.search(r"Offer\s+for\s+Sale[^₹]*₹\s*([\d,]+(?:\.\d+)?)\s*Cr", plain, flags=re.IGNORECASE)
        if m_ofs:
            rec.ofs_cr = float(m_ofs.group(1).replace(",", ""))
        if rec.issue_size_cr == 0 and (rec.fresh_issue_cr > 0 or rec.ofs_cr > 0):
            rec.issue_size_cr = round(rec.fresh_issue_cr + rec.ofs_cr, 2)

        m_fv = re.search(r"Face\s+Value\s*₹?\s*(\d+(?:\.\d+)?)\s*per\s*share", plain, flags=re.IGNORECASE)
        if m_fv:
            rec.face_value = float(m_fv.group(1))
        m_reg = re.search(r"Registrar\s+([A-Za-z0-9 &.,()-]+?(?:Limited|Ltd\.?|Private Limited))", plain)
        if m_reg and not rec.registrar:
            rec.registrar = m_reg.group(1).strip()
        m_allot = re.search(r"Basis\s+of\s+Allotment\s+([A-Za-z0-9,\s/-]+?\d{4})", plain, flags=re.IGNORECASE)
        if m_allot and not rec.allotment_date:
            rec.allotment_date = _parse_date_iso(m_allot.group(1), dt.datetime.now(IST).year)

        for attr, pat in [
            ("roe_pct", r"\bROE\b\s*([-+]?\d+(?:\.\d+)?)\s*%"),
            ("roce_pct", r"\bROCE\b\s*([-+]?\d+(?:\.\d+)?)\s*%"),
            ("eps_ttm", r"\bEPS\s*(?:\(₹\))?\s*([-+]?\d+(?:\.\d+)?)"),
            ("pe_pre_ipo", r"Pre\s*IPO\s*P/E\s*(\d+(?:\.\d+)?)"),
            ("pe_post_ipo", r"Post\s*IPO\s*P/E\s*(\d+(?:\.\d+)?)"),
            ("debt_to_equity", r"Debt\s*/\s*Equity\s*(\d+(?:\.\d+)?)"),
            ("waca_inr", r"\bWACA\b[^₹]*₹\s*([\d,]+(?:\.\d+)?)"),
        ]:
            m = re.search(pat, plain, flags=re.IGNORECASE)
            if m and getattr(rec, attr) is None:
                setattr(rec, attr, float(m.group(1).replace(",", "")))

        table_rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.DOTALL | re.IGNORECASE)
        peer_pes: List[float] = []
        applies = neutrals = avoids = 0

        for r_html in table_rows:
            cols = [_clean_html(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r_html, flags=re.DOTALL | re.IGNORECASE)]
            if len(cols) < 2:
                continue
            label = cols[0].lower()

            val = _parse_float(cols[1])
            if val is not None:
                if "total income" in label or "total revenue" in label:
                    rec.revenue_latest_cr = val
                elif "profit after tax" in label or re.search(r"\bpat\b", label):
                    rec.pat_latest_cr = val
                elif "ebitda" in label and "margin" not in label:
                    rec.ebitda_latest_cr = val
                elif "net worth" in label:
                    rec.net_worth_cr = val
                elif "total borrowing" in label or "total debt" in label:
                    rec.borrowings_cr = val

            row_txt = " | ".join(cols)
            if re.search(r"(securities|capital|wealth|broking|equities|research|market|investmart|adroit|ventura|marwadi)", label):
                rating = None
                if re.search(r"\b(apply|subscribe)\b", row_txt, flags=re.IGNORECASE) and not re.search(r"\bmay\s+apply\b", row_txt, flags=re.IGNORECASE):
                    rating = "Apply"
                    applies += 1
                elif re.search(r"\b(neutral|may\s+apply)\b", row_txt, flags=re.IGNORECASE):
                    rating = "Neutral"
                    neutrals += 1
                elif re.search(r"\bavoid\b", row_txt, flags=re.IGNORECASE):
                    rating = "Avoid"
                    avoids += 1
                if rating and len(rec.broker_reviews) < 20:
                    rec.broker_reviews.append({"broker": cols[0], "rating": rating})

            if len(cols) >= 2 and re.search(r"(limited|ltd\.?)\b", label) and rec.company.split()[0].lower() not in label:
                pe_cand = _parse_float(cols[1])
                if pe_cand is not None and 3.0 <= pe_cand <= 180.0 and len(rec.peers) < 8:
                    rec.peers.append({"company": cols[0], "pe": pe_cand})
                    peer_pes.append(pe_cand)

        if peer_pes:
            rec.peer_pe_median = round(statistics.median(peer_pes), 2)
        if applies or neutrals or avoids:
            rec.broker_apply = max(rec.broker_apply, min(25, applies))
            rec.broker_neutral = max(rec.broker_neutral, min(20, neutrals))
            rec.broker_avoid = max(rec.broker_avoid, min(20, avoids))

        if rec.revenue_latest_cr and rec.revenue_latest_cr > 0 and rec.pat_latest_cr is not None:
            rec.pat_margin_pct = round((rec.pat_latest_cr / rec.revenue_latest_cr) * 100.0, 2)
        if rec.debt_to_equity is None and rec.borrowings_cr is not None and rec.net_worth_cr and rec.net_worth_cr > 0:
            rec.debt_to_equity = round(rec.borrowings_cr / rec.net_worth_cr, 2)
    except Exception:
        pass
    return rec


def _backfill_from_text(rec: IpoRecord, text: str, ref_year: int) -> None:
    """Extracts lot size, issue size, fresh/OFS, registrar, dates & subscription from news titles/snippets."""
    if rec.lot_size == 0:
        m_lot = re.search(r"\blot\s+size\s*(?:of|:)?\s*(\d{2,5})\s*(?:shares|equity)?\b", text, flags=re.IGNORECASE)
        if m_lot:
            rec.lot_size = int(m_lot.group(1))

    if rec.issue_size_cr == 0:
        m_iss = re.search(r"₹\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore)\s+IPO\b", text, flags=re.IGNORECASE)
        if not m_iss:
            m_iss = re.search(r"issue\s+size\s*(?:of|:)?\s*₹?\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore)", text, flags=re.IGNORECASE)
        if m_iss:
            rec.issue_size_cr = float(m_iss.group(1).replace(",", ""))

    if rec.fresh_issue_cr == 0:
        m_fr = re.search(r"fresh\s+issue\s*(?:of|:)?\s*₹?\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore)", text, flags=re.IGNORECASE)
        if m_fr:
            rec.fresh_issue_cr = float(m_fr.group(1).replace(",", ""))

    if rec.ofs_cr == 0:
        m_of = re.search(r"(?:OFS|offer\s+for\s+sale)\s*(?:of|:)?\s*₹?\s*([\d,]+(?:\.\d+)?)\s*(?:cr|crore)", text, flags=re.IGNORECASE)
        if m_of:
            rec.ofs_cr = float(m_of.group(1).replace(",", ""))

    if not rec.registrar:
        for reg_name in ("MUFG Intime India Private Limited", "KFin Technologies Limited", "Bigshare Services", "Cameo Corporate", "Maashitla Securities", "Purva Sharegistry"):
            short = reg_name.split()[0].lower()
            if re.search(rf"\b{re.escape(short)}\b", text, flags=re.IGNORECASE):
                rec.registrar = reg_name
                break

    if not rec.allotment_date:
        m_al = re.search(r"allotment\s+(?:date\s+)?(?:on\s+|is\s+)?([0-3]?\d\s+[A-Za-z]{3,9}(?:\s+\d{4})?)", text, flags=re.IGNORECASE)
        if m_al:
            d = _parse_date_iso(m_al.group(1), ref_year)
            if _is_iso_date(d):
                rec.allotment_date = d

    if not rec.listing_date:
        m_ld = re.search(r"listing\s+(?:date\s+)?(?:on\s+|is\s+)?([0-3]?\d\s+[A-Za-z]{3,9}(?:\s+\d{4})?)", text, flags=re.IGNORECASE)
        if m_ld:
            d = _parse_date_iso(m_ld.group(1), ref_year)
            if _is_iso_date(d):
                rec.listing_date = d

    for target, pat in [
        ("total_x", r"subscribed\s+(\d+(?:\.\d+)?)\s*(?:times|x)\b"),
        ("qib_x", r"QIBs?\s+(?:at|portion\s+subscribed|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
        ("hni_x", r"(?:NIIs?|HNIs?)\s+(?:at|portion\s+subscribed|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
        ("bhni_x", r"bHNIs?\s+(?:surges\s+to|at|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
        ("shni_x", r"sHNIs?\s+(?:surges\s+to|at|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
        ("retail_x", r"Retail\s+(?:leads\s+at|at|portion\s+subscribed|subscribed)\s+(\d+(?:\.\d+)?)\s*(?:times|x)"),
    ]:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            setattr(rec, target, max(getattr(rec, target), float(m.group(1))))


def fetch_ipo_news_and_extract_signals(rec: IpoRecord, now_ist: dt.datetime) -> IpoRecord:
    feeds = [
        ("Google News India RSS", f"https://news.google.com/rss/search?q={urllib.parse.quote(f'\"{rec.company}\" IPO subscription OR lot size OR issue size OR allotment OR listing')}&hl=en-IN&gl=IN&ceid=IN:en"),
        ("ET Markets IPO", "https://economictimes.indiatimes.com/markets/ipos/fpos/rssfeeds/18076643.cms"),
    ]
    headlines: List[str] = []
    seen = set()
    company_key = rec.company.split()[0].lower() if rec.company else ""

    for src_name, url in feeds:
        try:
            resp = requests.get(url, timeout=7, headers=HEADERS)
            if resp.status_code != 200 or not resp.text:
                continue
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:10]:
                title_el = item.find("title")
                desc_el = item.find("description")
                pub_el = item.find("pubDate")
                if title_el is None or not title_el.text:
                    continue
                title = _clean_html(title_el.text)
                desc = _clean_html(desc_el.text) if desc_el is not None and desc_el.text else ""
                if src_name == "ET Markets IPO" and company_key and company_key not in title.lower():
                    continue
                k = title.lower()
                if k in seen:
                    continue
                seen.add(k)

                age_tag = "recent"
                if pub_el is not None and pub_el.text:
                    try:
                        parsed = email.utils.parsedate_to_datetime(pub_el.text)
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=dt.timezone.utc)
                        age_h = max(0.0, (now_ist - parsed.astimezone(IST)).total_seconds() / 3600.0)
                        age_tag = f"{age_h:.1f}h ago"
                    except Exception:
                        pass
                headlines.append(f"[{src_name} · {age_tag}] {title}")

                # Backfill missing fields from both headline title and RSS description
                _backfill_from_text(rec, f"{title} {desc}", now_ist.year)

                m_list = re.search(r"lists?\s+(?:at|on\s+\w+\s+at)\s*₹?\s*(\d[\d,]*(?:\.\d+)?)", title, flags=re.IGNORECASE)
                if m_list:
                    rec.actual_listing_price = float(m_list.group(1).replace(",", ""))
                    rec.status = "LISTED"

                if re.search(r"\b(anchor|oversubscribed|strong\s+demand|profit\s+jumps|growth)\b", title, flags=re.IGNORECASE) and len(rec.strengths) < 5:
                    rec.strengths.append(title)
                if re.search(r"\b(avoid|expensive|weak|loss|debt|risk|delay)\b", title, flags=re.IGNORECASE) and len(rec.risk_flags) < 5:
                    rec.risk_flags.append(title)
            _add_source(rec, src_name)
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

    if rec.actual_listing_price is None or rec.actual_listing_price <= 0:
        stem = re.sub(r"\b(limited|ltd|india|pvt|private|ipo)\b", "", rec.company.lower())
        sym = re.sub(r"[^a-z0-9]+", "", stem).upper()
        if sym:
            try:
                import yfinance as yf
                for suffix in (".NS", ".BO"):
                    hist = yf.Ticker(f"{sym}{suffix}").history(period="5d", interval="1d", timeout=5)
                    if hist is not None and len(hist) >= 1:
                        opens = hist["Open"].dropna().tolist()
                        if opens:
                            rec.actual_listing_price = round(float(opens[0]), 2)
                            rec.status = "LISTED"
                            _add_source(rec, f"yfinance ({suffix})")
                            break
            except Exception:
                pass

    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if rec.actual_listing_price and upper > 0:
        rec.actual_listing_gain_pct = round(((rec.actual_listing_price - upper) / upper) * 100.0, 2)
    return rec


# ---------------------------------------------------------------------------
# 4. LOT DISTRIBUTION, QIB 7-DAY COST & MULTI-FACTOR LISTING ENGINE
# ---------------------------------------------------------------------------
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
        eff_qib_x = max(1.0, rec.qib_x)
        rec.qib_interest_cost_per_share = {
            f"{rate}%": round(upper * (rate / 100.0) * (7.0 / 365.0) * eff_qib_x, 2)
            for rate in (7, 8, 9, 10, 11, 12)
        }

    if rec.issue_size_cr > 0:
        rec.day1_circuit_band_pct = 5.0 if rec.issue_size_cr <= 250.0 else 20.0

    if rec.segment == "MAINBOARD" and not rec.reservation_breakup:
        rec.reservation_breakup = {"Anchor": "30.00%", "QIB": "20.00%", "HNI": "15.00%", "Retail": "35.00%"}
    return rec


def estimate_pre_open_listing_price(
    rec: IpoRecord,
    macro_bias_pct: float = 0.0,
    open_pipeline_cr: float = 0.0,
    recent_listing_avg_pct: float = 0.0,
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
        basis.append(f"Fresh {fresh_ratio * 100:.0f}%")
    if rec.roe_pct is not None:
        quality_adj += max(-0.08, min(0.10, (rec.roe_pct - 18.0) * 0.004))
    if rec.roce_pct is not None:
        quality_adj += max(-0.05, min(0.06, (rec.roce_pct - 16.0) * 0.0025))
    if rec.pat_margin_pct is not None and rec.pat_margin_pct >= 15.0:
        quality_adj += 0.03
    if rec.debt_to_equity is not None and rec.debt_to_equity > 1.5:
        quality_adj -= 0.06
    quality_adj -= min(0.14, 0.032 * len(rec.risk_flags))

    total_reviews = rec.broker_apply + rec.broker_avoid
    broker_adj = ((rec.broker_apply - rec.broker_avoid) / total_reviews) * 0.08 if total_reviews > 0 else 0.0
    if total_reviews > 0:
        basis.append(f"Brokers {rec.broker_apply}A/{rec.broker_avoid}Av")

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

    rec.confidence_pct = round(
        min(
            90.0,
            42.0
            + (14.0 if len(anchors) > 1 else 0.0)
            + (18.0 if rec.total_x > 0 else 0.0)
            + min(10.0, total_reviews * 1.5)
            + (6.0 if rec.revenue_latest_cr else 0.0),
        ),
        1,
    )
    rec.pricing_basis = " · ".join(basis)
    return rec


# ---------------------------------------------------------------------------
# 5. MAIN RUNNER
# ---------------------------------------------------------------------------
def run_ipo_monitor(out_dir: str = "output") -> Dict:
    os.makedirs(out_dir, exist_ok=True)
    now_ist = dt.datetime.now(IST)
    today = now_ist.date()

    macro = fetch_macro_regime()

    # Start with persisted state (keeps CLOSED awaiting listing & LISTED within 7d)
    merged_records: Dict[str, IpoRecord] = _load_state(out_dir)
    detail_urls: Dict[str, str] = {}

    for rec, d_url in fetch_chittorgarh_ipos(today):
        if rec.slug in merged_records:
            _merge_record(merged_records[rec.slug], rec)
        else:
            merged_records[rec.slug] = rec
        detail_urls[rec.slug] = d_url

    for nse_rec in fetch_nse_live_and_upcoming_ipos(today):
        if nse_rec.slug in merged_records:
            _merge_record(merged_records[nse_rec.slug], nse_rec)
        else:
            merged_records[nse_rec.slug] = nse_rec

    def _enrich(slug: str) -> Optional[IpoRecord]:
        rec = merged_records[slug]
        rec = enrich_from_detail_page(rec, detail_urls.get(slug, ""))
        rec = fetch_ipo_news_and_extract_signals(rec, now_ist)
        rec = fetch_actual_listing_price_if_listed(rec, today)
        rec = compute_lot_and_qib_tables(rec)
        if not _should_keep_in_lifecycle(rec, today):
            return None
        return rec

    enriched_objs: List[IpoRecord] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_enrich, slug) for slug in list(merged_records.keys())]
        for fut in as_completed(futures):
            try:
                res = fut.result()
                if res is not None:
                    enriched_objs.append(res)
            except Exception:
                pass

    # Persist active lifecycle records for future runs
    _save_state(out_dir, enriched_objs)

    open_pipeline_cr = sum(r.issue_size_cr for r in enriched_objs if r.status == "OPEN")
    recent_gains = [
        r.actual_listing_gain_pct
        for r in enriched_objs
        if r.status == "LISTED" and r.actual_listing_gain_pct is not None
    ]
    recent_listing_avg_pct = round(statistics.mean(recent_gains), 2) if recent_gains else 0.0

    records: List[Dict] = []
    for rec in enriched_objs:
        rec = estimate_pre_open_listing_price(
            rec,
            macro_bias_pct=macro["computed_macro_bias_pct"],
            open_pipeline_cr=open_pipeline_cr,
            recent_listing_avg_pct=recent_listing_avg_pct,
        )
        records.append(asdict(rec))

    order = {"OPEN": 0, "CLOSED": 1, "UPCOMING": 2, "LISTED": 3}
    records.sort(key=lambda r: (order.get(r["status"], 9), r.get("open_date") or "9999-99-99"))

    payload = {
        "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "lifecycle_policy": {
            "predict_until_listed": True,
            "closed_awaiting_listing_included": True,
            "upcoming_confirmed_dates_included": True,
            "listed_retention_days": LISTED_RETENTION_DAYS,
        },
        "market_bias_pct": macro["computed_macro_bias_pct"],
        "macro_regime": {
            **macro,
            "open_pipeline_cr": round(open_pipeline_cr, 2),
            "recent_listing_avg_pct": recent_listing_avg_pct,
        },
        "disclaimer": (
            "Pre-open listing estimates are algorithmic projections from public filings, peer multiples, "
            "broker consensus, live subscription, and macro indicators—not unofficial GMP or guaranteed returns."
        ),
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
    return payload


if __name__ == "__main__":
    res = run_ipo_monitor()
    print(f"IPO Monitor complete at {res['generated_at_ist']} | {res['counts']} | MacroBias={res['market_bias_pct']}%")
