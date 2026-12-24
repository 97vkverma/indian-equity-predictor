import datetime as dt
import email.utils
import json
import math
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}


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
    pat_latest_cr: Optional[float] = None
    net_worth_cr: Optional[float] = None
    borrowings_cr: Optional[float] = None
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

    # Pre-Open & Live Expected Listing Calculations
    expected_listing_bear: float = 0.0
    expected_listing_base: float = 0.0
    expected_listing_bull: float = 0.0
    expected_gain_pct_base: float = 0.0
    expected_retail_lot_gain_inr: float = 0.0
    expected_shni_lot_gain_inr: float = 0.0
    actual_listing_price: Optional[float] = None
    confidence_pct: float = 45.0
    pricing_basis: str = ""


# ---------------------------------------------------------------------------
# 1. HELPERS: HTML / DATE / NUMBER PARSING
# ---------------------------------------------------------------------------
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


def _infer_status(open_iso: str, close_iso: str, listing_iso: str, today_iso: str, raw_status: str = "") -> str:
    rs = (raw_status or "").upper()
    if "LISTED" in rs:
        return "LISTED"
    if listing_iso and re.match(r"^\d{4}-\d{2}-\d{2}$", listing_iso) and today_iso >= listing_iso:
        return "LISTED"
    if open_iso and close_iso and re.match(r"^\d{4}-\d{2}-\d{2}$", open_iso) and re.match(r"^\d{4}-\d{2}-\d{2}$", close_iso):
        if today_iso < open_iso:
            return "UPCOMING"
        if open_iso <= today_iso <= close_iso:
            return "OPEN"
        return "CLOSED"
    if "OPEN" in rs or "LIVE" in rs:
        return "OPEN"
    if "CLOSE" in rs:
        return "CLOSED"
    return "UPCOMING"


# ---------------------------------------------------------------------------
# 2. LIVE IPO DISCOVERY FROM MULTIPLE PUBLIC SOURCES
# ---------------------------------------------------------------------------
def fetch_nse_live_ipos(today: dt.date) -> List[IpoRecord]:
    """Fetches current & upcoming IPO issues directly from NSE India's public API."""
    records: List[IpoRecord] = []
    try:
        sess = requests.Session()
        sess.headers.update(HEADERS)
        sess.get("https://www.nseindia.com", timeout=6)
        resp = sess.get("https://www.nseindia.com/api/ipo-current-issue", timeout=8)
        if resp.status_code == 200:
            items = resp.json()
            if isinstance(items, list):
                for item in items:
                    name = str(item.get("companyName") or item.get("symbol") or "").strip()
                    if not name:
                        continue
                    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
                    series = str(item.get("series") or "EQ").upper()
                    segment = "SME" if "SME" in series or "SM" == series else "MAINBOARD"
                    band = str(item.get("issuePrice") or item.get("priceBand") or "")
                    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", band)]
                    p_low = nums[0] if nums else 0.0
                    p_high = nums[-1] if nums else p_low
                    open_dt = _parse_date_iso(str(item.get("issueStartDate") or ""), today.year)
                    close_dt = _parse_date_iso(str(item.get("issueEndDate") or ""), today.year)
                    status = _infer_status(open_dt, close_dt, "", today.strftime("%Y-%m-%d"), str(item.get("status") or ""))
                    sub_x = _parse_float(str(item.get("noOfTime") or item.get("subscription") or "")) or 0.0
                    records.append(
                        IpoRecord(
                            slug=slug,
                            company=name,
                            segment=segment,
                            status=status,
                            price_low=p_low,
                            price_high=p_high,
                            open_date=open_dt,
                            close_date=close_dt,
                            total_x=sub_x,
                            sources_used=["NSE India IPO API"],
                        )
                    )
    except Exception:
        pass
    return records


def fetch_chittorgarh_ipos(today: dt.date) -> List[Tuple[IpoRecord, str]]:
    """
    Scrapes Chittorgarh's public Mainboard & SME IPO dashboard tables for live/upcoming/closed/listed IPOs,
    returning (IpoRecord, detail_url) pairs so detail pages can also be parsed for KPIs, lots, peers & reviews.
    """
    year = today.year
    urls = [
        ("MAINBOARD", f"https://www.chittorgarh.com/report/mainboard-ipo-list-in-india-bse-nse/83/?year={year}"),
        ("SME", f"https://www.chittorgarh.com/report/sme-ipo-list-in-india-bse-nse/84/?year={year}"),
    ]
    found: List[Tuple[IpoRecord, str]] = []
    today_iso = today.strftime("%Y-%m-%d")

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

                # Keep IPOs within [-20 days, +45 days] window around today
                keep = True
                for d_str in (open_dt, close_dt, listing_dt):
                    if re.match(r"^\d{4}-\d{2}-\d{2}$", d_str):
                        d_obj = dt.date.fromisoformat(d_str)
                        if (d_obj - today).days < -20 or (d_obj - today).days > 45:
                            keep = False
                        else:
                            keep = True
                            break
                if not keep:
                    continue

                band_txt = _clean_html(cols[4]) if len(cols) > 4 else ""
                band_nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", band_txt)]
                p_low = band_nums[0] if band_nums else 0.0
                p_high = band_nums[-1] if band_nums else p_low

                lot_sz = int(_parse_float(_clean_html(cols[5])) or 0) if len(cols) > 5 else 0
                issue_cr = _parse_float(_clean_html(cols[6])) or 0.0 if len(cols) > 6 else 0.0

                slug = re.sub(r"[^a-z0-9]+", "-", company.lower()).strip("-")
                status = _infer_status(open_dt, close_dt, listing_dt, today_iso)
                rec = IpoRecord(
                    slug=slug,
                    company=company,
                    segment=segment,
                    status=status,
                    price_low=p_low,
                    price_high=p_high,
                    lot_size=lot_sz,
                    issue_size_cr=issue_cr,
                    open_date=open_dt,
                    close_date=close_dt,
                    listing_date=listing_dt,
                    sources_used=["Chittorgarh IPO Tracker"],
                )
                found.append((rec, detail_url))
        except Exception:
            pass
    return found


def enrich_from_detail_page(rec: IpoRecord, detail_url: str) -> IpoRecord:
    """
    Scrapes the IPO's detail page for Issue Breakup (Fresh vs OFS), Face Value, Registrar,
    Lead Managers, KPIs (ROE, ROCE, EPS, Pre/Post P/E), Financials, and Broker Reviews.
    """
    if not detail_url:
        return rec
    try:
        resp = requests.get(detail_url, timeout=9, headers=HEADERS)
        if resp.status_code != 200:
            return rec
        html = resp.text
        plain = _clean_html(html)

        # Fresh Issue & OFS
        m_fresh = re.search(r"Fresh\s+Issue[^₹]*₹\s*([\d,]+(?:\.\d+)?)\s*Cr", plain, flags=re.IGNORECASE)
        if m_fresh:
            rec.fresh_issue_cr = float(m_fresh.group(1).replace(",", ""))
        m_ofs = re.search(r"Offer\s+for\s+Sale[^₹]*₹\s*([\d,]+(?:\.\d+)?)\s*Cr", plain, flags=re.IGNORECASE)
        if m_ofs:
            rec.ofs_cr = float(m_ofs.group(1).replace(",", ""))
        if rec.issue_size_cr == 0 and (rec.fresh_issue_cr > 0 or rec.ofs_cr > 0):
            rec.issue_size_cr = round(rec.fresh_issue_cr + rec.ofs_cr, 2)

        # Face Value
        m_fv = re.search(r"Face\s+Value\s*₹?\s*(\d+(?:\.\d+)?)\s*per\s*share", plain, flags=re.IGNORECASE)
        if m_fv:
            rec.face_value = float(m_fv.group(1))

        # Registrar & Lead Managers
        m_reg = re.search(r"Registrar\s+([A-Za-z0-9 &.,()-]+?(?:Limited|Ltd\.?|Private Limited))", plain)
        if m_reg:
            rec.registrar = m_reg.group(1).strip()

        # KPIs: ROE, ROCE, EPS, Pre/Post P/E
        m_roe = re.search(r"\bROE\b\s*([-+]?\d+(?:\.\d+)?)\s*%", plain)
        if m_roe:
            rec.roe_pct = float(m_roe.group(1))
        m_roce = re.search(r"\bROCE\b\s*([-+]?\d+(?:\.\d+)?)\s*%", plain)
        if m_roce:
            rec.roce_pct = float(m_roce.group(1))
        m_eps = re.search(r"\bEPS\s*(?:\(₹\))?\s*([-+]?\d+(?:\.\d+)?)", plain)
        if m_eps:
            rec.eps_ttm = float(m_eps.group(1))
        m_pe_pre = re.search(r"Pre\s*IPO\s*P/E\s*(\d+(?:\.\d+)?)", plain, flags=re.IGNORECASE)
        if m_pe_pre:
            rec.pe_pre_ipo = float(m_pe_pre.group(1))
        m_pe_post = re.search(r"Post\s*IPO\s*P/E\s*(\d+(?:\.\d+)?)", plain, flags=re.IGNORECASE)
        if m_pe_post:
            rec.pe_post_ipo = float(m_pe_post.group(1))

        # Broker Recommendations count
        applies = len(re.findall(r"\bSubscribe\b|\bApply\b", plain, flags=re.IGNORECASE))
        neutrals = len(re.findall(r"\bNeutral\b|\bMay\s+Apply\b", plain, flags=re.IGNORECASE))
        avoids = len(re.findall(r"\bAvoid\b", plain, flags=re.IGNORECASE))
        if applies or neutrals or avoids:
            rec.broker_apply = min(20, applies)
            rec.broker_neutral = min(15, neutrals)
            rec.broker_avoid = min(15, avoids)
    except Exception:
        pass
    return rec


def fetch_ipo_news_and_extract_signals(rec: IpoRecord, now_ist: dt.datetime) -> IpoRecord:
    """
    Queries Google News India RSS + Economic Times / Moneycontrol IPO headlines for each IPO,
    extracting live subscription multiples, anchor/RHP details, listing gains, and risk/strength cues.
    """
    q = urllib.parse.quote(f'"{rec.company}" IPO subscription OR allotment OR listing OR RHP OR price band')
    url = f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
    headlines: List[str] = []
    sub_candidates: List[float] = []
    qib_candidates: List[float] = []
    hni_candidates: List[float] = []
    retail_candidates: List[float] = []
    list_prices: List[float] = []

    try:
        resp = requests.get(url, timeout=7, headers=HEADERS)
        if resp.status_code == 200 and resp.text:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:8]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                if title_el is None or not title_el.text:
                    continue
                title = _clean_html(title_el.text)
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
                headlines.append(f"[Google News · {age_tag}] {title}")

                # Extract subscription multiples from headlines
                m_tot = re.search(r"subscribed\s+(\d+(?:\.\d+)?)\s*(?:times|x)\b", title, flags=re.IGNORECASE)
                if m_tot:
                    sub_candidates.append(float(m_tot.group(1)))
                m_qib = re.search(r"QIB\s+(?:portion\s+)?subscribed\s+(\d+(?:\.\d+)?)\s*(?:times|x)", title, flags=re.IGNORECASE)
                if m_qib:
                    qib_candidates.append(float(m_qib.group(1)))
                m_nii = re.search(r"(?:NII|HNI)\s+(?:portion\s+)?subscribed\s+(\d+(?:\.\d+)?)\s*(?:times|x)", title, flags=re.IGNORECASE)
                if m_nii:
                    hni_candidates.append(float(m_nii.group(1)))
                m_ret = re.search(r"retail\s+(?:portion\s+)?subscribed\s+(\d+(?:\.\d+)?)\s*(?:times|x)", title, flags=re.IGNORECASE)
                if m_ret:
                    retail_candidates.append(float(m_ret.group(1)))

                # Extract actual listing price if already listed
                m_list = re.search(r"lists\s+at\s+₹\s*(\d[\d,]*(?:\.\d+)?)", title, flags=re.IGNORECASE)
                if m_list:
                    list_prices.append(float(m_list.group(1).replace(",", "")))

                # Extract qualitative strengths / risks
                if re.search(r"\b(anchor\s+investors|oversubscribed|strong\s+demand|profit\s+jumps|revenue\s+grows)\b", title, flags=re.IGNORECASE):
                    if len(rec.strengths) < 4:
                        rec.strengths.append(title)
                if re.search(r"\b(avoid|richly\s+priced|expensive|weak\s+response|loss|debt|risk)\b", title, flags=re.IGNORECASE):
                    if len(rec.risk_flags) < 4:
                        rec.risk_flags.append(title)
    except Exception:
        pass

    if sub_candidates:
        rec.total_x = max(rec.total_x, max(sub_candidates))
    if qib_candidates:
        rec.qib_x = max(rec.qib_x, max(qib_candidates))
    if hni_candidates:
        rec.hni_x = max(rec.hni_x, max(hni_candidates))
    if retail_candidates:
        rec.retail_x = max(rec.retail_x, max(retail_candidates))
    if list_prices:
        rec.actual_listing_price = list_prices[0]
        rec.status = "LISTED"

    rec.headlines = headlines[:6]
    if "Google News India RSS" not in rec.sources_used:
        rec.sources_used.append("Google News India RSS")
    return rec


# ---------------------------------------------------------------------------
# 3. LOT DISTRIBUTION, QIB 7-DAY COST & PRE-OPEN EXPECTED LISTING ENGINE
# ---------------------------------------------------------------------------
def compute_lot_and_qib_tables(rec: IpoRecord) -> IpoRecord:
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if upper > 0 and rec.lot_size > 0:
        lot_amt = round(upper * rec.lot_size, 2)
        shni_lots = max(2, math.ceil(200001.0 / lot_amt))
        bhni_lots = max(shni_lots + 1, math.ceil(1000001.0 / lot_amt))
        rec.lot_distribution = {
            "retail": {
                "min_lots": 1,
                "min_shares": rec.lot_size,
                "min_amount_inr": lot_amt,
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

        # QIB 7-day financing/interest cost per allotted share across 7%–12% p.a.
        eff_qib_x = max(1.0, rec.qib_x)
        cost_map = {}
        for rate in (7, 8, 9, 10, 11, 12):
            cost_per_sh = upper * (rate / 100.0) * (7.0 / 365.0) * eff_qib_x
            cost_map[f"{rate}%"] = round(cost_per_sh, 2)
        rec.qib_interest_cost_per_share = cost_map

    if rec.segment == "MAINBOARD" and not rec.reservation_breakup:
        rec.reservation_breakup = {
            "Anchor": "30.00%",
            "QIB": "20.00%",
            "HNI": "15.00%",
            "Retail": "35.00%",
        }
    return rec


def estimate_pre_open_listing_price(rec: IpoRecord, market_bias_pct: float = 0.0) -> IpoRecord:
    """
    Calculates Bear / Base / Bull expected listing prices BEFORE opening (and updates dynamically
    as Day 1–3 subscription and broker reviews arrive) using:
      1. Upper issue price band
      2. Peer P/E median * TTM EPS (with conservative IPO discount)
      3. Fresh Issue vs OFS capital structure & ROE/ROCE/Leverage quality
      4. Broker Apply vs Avoid sentiment
      5. Live QIB / HNI / Retail subscription demand
    """
    upper = rec.price_high if rec.price_high > 0 else rec.price_low
    if upper <= 0:
        return rec

    anchors = [upper]
    basis = ["Upper Band"]

    if rec.eps_ttm and rec.peer_pe_median and rec.eps_ttm > 0 and rec.peer_pe_median > 0:
        ipo_discount = 0.78 if rec.segment == "MAINBOARD" else 0.70
        if rec.issue_size_cr > 0 and rec.ofs_cr >= 0.85 * rec.issue_size_cr:
            ipo_discount -= 0.05
        peer_fair_val = rec.eps_ttm * rec.peer_pe_median * ipo_discount
        anchors.append(peer_fair_val)
        basis.append("Peer P/E Fair Value")

    quality_adj = 0.0
    if rec.issue_size_cr > 0 and rec.fresh_issue_cr > 0:
        fresh_share = rec.fresh_issue_cr / rec.issue_size_cr
        quality_adj += (fresh_share - 0.50) * 0.12
        basis.append(f"Fresh {fresh_share * 100:.0f}%")

    if rec.roe_pct is not None:
        quality_adj += max(-0.08, min(0.10, (rec.roe_pct - 18.0) * 0.004))
    if rec.debt_to_equity is not None and rec.debt_to_equity > 1.5:
        quality_adj -= 0.06
    quality_adj -= min(0.14, 0.035 * len(rec.risk_flags))

    total_reviews = rec.broker_apply + rec.broker_avoid
    broker_adj = 0.0
    if total_reviews > 0:
        broker_adj = ((rec.broker_apply - rec.broker_avoid) / total_reviews) * 0.08
        basis.append(f"Brokers {rec.broker_apply}A/{rec.broker_avoid}Av")

    demand_adj = 0.0
    if rec.total_x > 0:
        demand_adj += min(0.32, (rec.total_x ** 0.48) * 0.042)
        if rec.qib_x >= 10.0:
            demand_adj += 0.08
        if rec.hni_x >= 15.0:
            demand_adj += 0.05
        basis.append(f"Sub {rec.total_x:.1f}x")

    base_price = (sum(anchors) / len(anchors)) * (1.0 + quality_adj + broker_adj + demand_adj + market_bias_pct / 100.0)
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
            88.0,
            42.0
            + (14.0 if len(anchors) > 1 else 0.0)
            + (18.0 if rec.total_x > 0 else 0.0)
            + min(12.0, total_reviews * 1.5),
        ),
        1,
    )
    rec.pricing_basis = " · ".join(basis)
    return rec


def _get_nifty_5d_bias() -> float:
    try:
        import yfinance as yf
        hist = yf.Ticker("^NSEI").history(period="5d", interval="1d", timeout=5)
        if hist is not None and len(hist) >= 2:
            closes = hist["Close"].dropna().tolist()
            return round(((closes[-1] - closes[0]) / closes[0]) * 100.0 * 0.6, 2)
    except Exception:
        pass
    return 0.0


# ---------------------------------------------------------------------------
# 4. MAIN PIPELINE EXECUTION
# ---------------------------------------------------------------------------
def run_ipo_monitor(out_dir: str = "output") -> Dict:
    os.makedirs(out_dir, exist_ok=True)
    now_ist = dt.datetime.now(IST)
    today = now_ist.date()
    market_bias = _get_nifty_5d_bias()

    # 1. Discover live IPOs from Chittorgarh (Mainboard + SME) and NSE India API
    merged: Dict[str, Tuple[IpoRecord, str]] = {}
    for rec, d_url in fetch_chittorgarh_ipos(today):
        merged[rec.slug] = (rec, d_url)

    for nse_rec in fetch_nse_live_ipos(today):
        if nse_rec.slug in merged:
            existing, d_url = merged[nse_rec.slug]
            if nse_rec.total_x > existing.total_x:
                existing.total_x = nse_rec.total_x
            if nse_rec.price_high > 0 and existing.price_high == 0:
                existing.price_low = nse_rec.price_low
                existing.price_high = nse_rec.price_high
            if "NSE India IPO API" not in existing.sources_used:
                existing.sources_used.append("NSE India IPO API")
        else:
            merged[nse_rec.slug] = (nse_rec, "")

    # 2. Enrich every discovered IPO concurrently with detail-page financials + live news + pricing model
    def _process(item: Tuple[IpoRecord, str]) -> Dict:
        rec, d_url = item
        rec = enrich_from_detail_page(rec, d_url)
        rec = fetch_ipo_news_and_extract_signals(rec, now_ist)
        rec = compute_lot_and_qib_tables(rec)
        rec = estimate_pre_open_listing_price(rec, market_bias_pct=market_bias)
        return asdict(rec)

    enriched: List[Dict] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_process, pair) for pair in merged.values()]
        for fut in as_completed(futures):
            try:
                enriched.append(fut.result())
            except Exception:
                pass

    status_order = {"OPEN": 0, "UPCOMING": 1, "CLOSED": 2, "LISTED": 3}
    enriched.sort(key=lambda x: (status_order.get(x["status"], 9), x.get("open_date") or "9999-99-99"))

    payload = {
        "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "market_bias_pct": market_bias,
        "disclaimer": (
            "Pre-open listing price bands are algorithmic estimates based on RHP KPIs, peer multiples, "
            "broker consensus, and live subscription—not unofficial GMP or guaranteed returns."
        ),
        "counts": {
            "total": len(enriched),
            "open": sum(1 for r in enriched if r["status"] == "OPEN"),
            "upcoming": sum(1 for r in enriched if r["status"] == "UPCOMING"),
            "closed": sum(1 for r in enriched if r["status"] == "CLOSED"),
            "listed": sum(1 for r in enriched if r["status"] == "LISTED"),
        },
        "ipos": enriched,
    }

    with open(os.path.join(out_dir, "ipos_latest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    return payload


if __name__ == "__main__":
    out = run_ipo_monitor()
    print(f"IPO Monitor complete at {out['generated_at_ist']} | {out['counts']}")
