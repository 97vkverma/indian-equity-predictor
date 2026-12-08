import argparse
import datetime as dt
import email.utils
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import requests

IST = ZoneInfo("Asia/Kolkata")
MAX_SELECTED_STOCKS = 5

HORIZONS = {
    "1W": {"days": 5,   "event_w": 0.42, "mom_w": 0.28, "fund_w": 0.15, "regime_w": 0.15, "scale": 0.045},
    "1M": {"days": 21,  "event_w": 0.34, "mom_w": 0.22, "fund_w": 0.26, "regime_w": 0.18, "scale": 0.095},
    "3M": {"days": 63,  "event_w": 0.25, "mom_w": 0.15, "fund_w": 0.38, "regime_w": 0.22, "scale": 0.175},
    "6M": {"days": 126, "event_w": 0.20, "mom_w": 0.10, "fund_w": 0.46, "regime_w": 0.24, "scale": 0.260},
}

# Pre-fall news/report catalyst patterns (regex -> (weight, label))
NEGATIVE_CATALYST_PATTERNS: List[Tuple[str, float, str]] = [
    (r"\b(sebi\s+order|interim\s+order|show\s+cause|forensic\s+audit|fund\s+diversion|fraud)\b", 0.95, "Regulatory/SEBI enforcement risk"),
    (r"\b(auditor\s+resign|cfo\s+resign|ceo\s+resign|independent\s+director\s+resign)\b", 0.90, "Key governance/auditor exit"),
    (r"\b(default|insolvency|nclt|ibc|moratorium|rating\s+downgrade|credit\s+watch\s+negative)\b", 0.90, "Debt/credit downgrade stress"),
    (r"\b(pledge\s+invok|margin\s+call|promoter\s+pledge)\b", 0.85, "Promoter pledge invocation risk"),
    (r"\b(market\s+coupling|cerc\s+order|windfall\s+tax|stt\s+hike|anti-profiteering)\b", 0.80, "Adverse regulatory/tax policy"),
    (r"\b(ed\s+raid|cbi\s+raid|income\s+tax\s+raid|doj|indictment|subpoena)\b", 0.85, "Investigation/legal overhang"),
    (r"\b(loss\s+widens|net\s+loss|pat\s+falls|profit\s+drops|earnings\s+miss|weak\s+q[1-4]|guidance\s+cut)\b", 0.72, "Earnings/guidance deterioration"),
    (r"\b(margin\s+compress|margin\s+pressure|cost\s+surge|order\s+cancel|plant\s+shutdown|usfda\s+warning)\b", 0.68, "Operational/margin headwind"),
    (r"\b(promoter\s+sell|stake\s+sale|block\s+deal\s+discount|downgrades\s+to\s+sell|target\s+cut)\b", 0.60, "Institutional/promoter supply overhang"),
]

POSITIVE_CATALYST_PATTERNS: List[Tuple[str, float, str]] = [
    (r"\b(order\s+win|bags\s+order|loa\s+received|guidance\s+hiked|raises\s+guidance|record\s+pat)\b", 0.55, "Order/guidance upgrade"),
    (r"\b(debt\s+free|rating\s+upgrade|buyback|bonus\s+issue|dividend)\b", 0.45, "Balance-sheet/shareholder positive"),
]


@dataclass
class HistoricalEvent:
    year: int
    window: str
    title: str
    category: str
    sentiment: float
    impact_weight: float
    sectors: List[str]
    tickers: List[str]
    summary: str


@dataclass
class StockProfile:
    symbol: str
    yf_ticker: str
    name: str
    sector: str
    cohort: str
    ref_price: float
    mcap_cr: float
    roce_pct: Optional[float]
    rev_growth_pct: float
    pat_growth_pct: float
    margin_signal: float
    debt_health: float
    governance_score: float
    regulatory_risk: float
    near_10y_low: bool = False
    key_2026_events: List[str] = field(default_factory=list)
    key_historical_events: List[str] = field(default_factory=list)


HISTORICAL_EVENTS: List[HistoricalEvent] = [
    HistoricalEvent(2016, "11 May 2016", "Insolvency and Bankruptcy Code (IBC) Enacted", "REGULATORY_TAX", -0.65, 0.85, ["Financial Services", "Telecom"], ["IDEA"], "Time-bound insolvency resolution extinguishes distressed equity."),
    HistoricalEvent(2016, "5 Sep 2016", "Reliance Jio Commercial Launch & Tariff War", "MACRO_SHOCK", -0.85, 0.95, ["Telecom"], ["IDEA"], "Sharp ARPU collapse hits incumbent telecoms."),
    HistoricalEvent(2017, "1 Jul 2017", "Nationwide GST Rollout", "REGULATORY_TAX", 0.65, 0.85, ["Cables", "Metals & Mining", "Consumer Electronics"], ["KEI", "GRAVITA", "PGEL"], "Formalization shifts share from unorganized to organized players."),
    HistoricalEvent(2018, "Sep 2018", "IL&FS Liquidity Freeze & YES Bank CEO Exit", "GOVERNANCE_DEBT", -0.85, 0.90, ["Financial Services", "Private Banking"], ["YESBANK", "CHOLAFIN"], "NBFC funding crunch & bank NPA/governance crisis."),
    HistoricalEvent(2019, "24 Oct 2019", "Supreme Court AGR Verdict on Telecom", "REGULATORY_TAX", -0.90, 0.95, ["Telecom"], ["IDEA"], "Massive statutory dues burden telecom balance sheets."),
    HistoricalEvent(2020, "5-25 Mar 2020", "YES Bank Moratorium & COVID-19 Lockdown", "MACRO_SHOCK", -0.75, 0.90, ["Media & Multiplexes", "Private Banking"], ["PVRINOX", "YESBANK"], "Lockdowns halt multiplexes/retail; YES Bank diluted in rescue."),
    HistoricalEvent(2023, "Jun 2023", "Power Ministry Market Coupling Directive for IEX", "REGULATORY_TAX", -0.75, 0.85, ["Power Exchange"], ["IEX"], "Threatens exchange market share and valuation multiple."),
    HistoricalEvent(2024, "22 Jan 2024", "Sony Terminates $10 Bn ZEEL Merger", "GOVERNANCE_DEBT", -0.85, 0.85, ["Media & Broadcasting"], ["ZEEL"], "Merger collapse triggers sharp drop and de-rating."),
    HistoricalEvent(2025, "Apr 2025", "SEBI Interim Order on Gensol Engineering", "GOVERNANCE_DEBT", -0.95, 0.90, ["Renewable EPC"], [], "Fund-diversion & rating-letter probes cause severe drawdown."),
    HistoricalEvent(2025, "Jul 2025", "CERC Market Coupling Order Hits IEX", "REGULATORY_TAX", -0.80, 0.85, ["Power Exchange"], ["IEX"], "Regulatory coupling overhang pressures exchange valuation."),
    HistoricalEvent(2026, "1 Feb & 1 Apr 2026", "Budget 2026-27 Capex vs STT Hike", "REGULATORY_TAX", -0.10, 0.85, ["Financial Services", "Heavy Electrical Equipment", "Cables", "Power"], ["MCX", "CHOICEIN", "GVT&D", "KEI", "ADANIENSOL", "PTCIL"], "Higher F&O STT pressures trading volumes; public capex aids T&D/defence."),
    HistoricalEvent(2026, "27 Feb-8 Apr 2026", "West Asia Conflict Drawdown & Ceasefire Rebound", "MACRO_SHOCK", -0.15, 0.85, ["All"], [], "Geopolitical shock spikes volatility and energy/trade risk."),
    HistoricalEvent(2026, "Sep-Oct 2026", "Crude Rebound, 4.8% CPI & Rupee >88.5/USD", "MACRO_SHOCK", -0.20, 0.75, ["IT Services", "Commodity Chemicals"], ["TCS", "INFY", "DEEPAKNTR", "TANFACIND"], "INR depreciation aids IT translation; crude/input costs pressure chemicals."),
]


KNOWN_PROFILES: Dict[str, StockProfile] = {
    "PTCIL": StockProfile("PTCIL", "PTCIL.NS", "PTC Industries", "Castings & Forgings", "TOP_25_WINNER", 24100.0, 36000.0, 22.0, 80.0, 80.8, 0.65, 0.75, 0.90, 0.10, False,
                        ["Q2 FY27 rev ₹224.32 Cr (+80% YoY), PAT ₹33.28 Cr", "Scaling aerospace titanium casting in Lucknow"],
                        ["277.7x 10Y multiple & Safran/Dassault OEM deals"]),
    "CUPID": StockProfile("CUPID", "CUPID.NS", "Cupid", "Personal Care", "TOP_25_WINNER", 384.8, 60600.0, 28.0, 122.5, 135.1, 0.85, 0.80, 0.75, 0.10, False,
                        ["Q2 FY27 rev ₹188 Cr (+122.5% YoY), PAT ₹56.2 Cr (+135.1% YoY)", "Hiked FY27 guidance +47%"],
                        ["152.1x 10Y multiple & capacity expansion"]),
    "WAAREERTL": StockProfile("WAAREERTL", "WAAREERTL.NS", "Waaree Renewable Technologies", "Electrical Equipment", "TOP_25_WINNER", 753.1, 7850.0, 48.0, 36.5, -30.0, -0.25, 0.70, 0.80, 0.20, False,
                            ["Q2 FY27 rev ₹1,057.84 Cr (+36.5% YoY), PAT ₹81.48 Cr (-30% YoY)", "120-MWp solar EPC win"],
                            ["171.2x 10Y multiple & 3.48+ GWp solar EPC book"]),
    "IDEA": StockProfile("IDEA", "IDEA.NS", "Vodafone Idea", "Telecom", "WEALTH_DESTROYER", 8.5, 61000.0, -15.0, 6.15, -59.2, -0.35, -0.85, 0.35, 0.70, True,
                       ["Q2 FY27 net loss widened to -₹5,975 Cr", "Heavy AGR & debt restructuring overhang"],
                       ["GoI equity conversion & 2019 AGR verdict"]),
    "IEX": StockProfile("IEX", "IEX.NS", "Indian Energy Exchange", "Power Exchange", "LAGGARD_10Y_LOW", 111.0, 9871.0, 32.0, 10.7, 12.9, 0.20, 0.90, 0.80, 0.85, True,
                      ["Q2 FY27 PAT ₹139.2 Cr (+12.9% YoY)", "DAM market coupling regulatory overhang"],
                      ["CERC market coupling orders (2023 & 2025)"]),
    "YESBANK": StockProfile("YESBANK", "YESBANK.NS", "YES Bank", "Private Banking", "WEALTH_DESTROYER", 21.5, 67500.0, 6.0, 22.7, 65.0, 0.45, 0.45, 0.60, 0.25, False,
                          ["Q2 FY27 PAT ₹1,080 Cr (+65% YoY), GNPA 1.2%", "SMBC 20% strategic stake & deposit growth"],
                          ["2018-20 crisis & 2022 ARC stressed-loan cleanup"]),
    "MCX": StockProfile("MCX", "MCX.NS", "Multi Commodity Exchange", "Financial Services", "HIGH_CAGR_WINNER", 4112.0, 104860.0, 71.0, 113.7, 130.2, 0.80, 0.90, 0.80, 0.55, False,
                      ["Q2 FY27 PAT ₹454.57 Cr (+130.2% YoY)", "F&O STT hike & bullion/energy volume surge"],
                      ["Oct 2023 TCS platform migration"]),
    "GVT&D": StockProfile("GVT&D", "GVT&D.NS", "GE Vernova T&D India", "Heavy Electrical Equipment", "TOP_25_WINNER", 4150.0, 106249.0, 77.0, 31.8, 44.0, 0.75, 0.90, 0.85, 0.15, False,
                        ["Q2 FY27 rev ₹2,027 Cr (+31.8% YoY), PAT ₹431.4 Cr (+44% YoY)", "Backlog ₹21,440 Cr & HVDC/T&D demand"],
                        ["765-kV/HVDC grid boom & net-cash balance sheet"]),
}


def load_five_selected_symbols(cli_symbols: Optional[str], out_dir: str) -> List[str]:
    """
    Reads up to 5 stock symbols chosen in the app (from selected_stocks.json in repo root
    or out_dir, SELECTED_STOCKS env var, or --symbols CLI arg).
    """
    raw_list: List[str] = []

    if cli_symbols and cli_symbols.strip():
        raw_list = [s.strip().upper() for s in cli_symbols.split(",") if s.strip()]
    elif os.environ.get("SELECTED_STOCKS", "").strip():
        raw_list = [s.strip().upper() for s in os.environ["SELECTED_STOCKS"].split(",") if s.strip()]
    else:
        candidate_paths = [
            "selected_stocks.json",
            os.path.join(out_dir, "selected_stocks.json"),
            os.path.join(out_dir, "app_selected_stocks.json"),
        ]
        for path in candidate_paths:
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and isinstance(data.get("symbols"), list):
                        raw_list = [str(s).strip().upper() for s in data["symbols"] if str(s).strip()]
                        break
                    if isinstance(data, list):
                        raw_list = [str(s).strip().upper() for s in data if str(s).strip()]
                        break
                except Exception:
                    pass

    if not raw_list:
        raw_list = ["PTCIL", "CUPID", "WAAREERTL", "IDEA", "IEX"]

    # Normalize (strip .NS/.BO suffix if user typed it), deduplicate preserving order, and cap at 5
    cleaned: List[str] = []
    for sym in raw_list:
        base = re.sub(r"\.(NS|BO)$", "", sym, flags=re.IGNORECASE).strip()
        if base and base not in cleaned:
            cleaned.append(base)
        if len(cleaned) >= MAX_SELECTED_STOCKS:
            break
    return cleaned


def build_profile_for_demat_symbol(symbol: str) -> StockProfile:
    if symbol in KNOWN_PROFILES:
        return KNOWN_PROFILES[symbol]
    return StockProfile(
        symbol=symbol,
        yf_ticker=f"{symbol}.NS",
        name=symbol,
        sector="Indian Equity",
        cohort="DEMAT_WATCH",
        ref_price=100.0,
        mcap_cr=0.0,
        roce_pct=15.0,
        rev_growth_pct=10.0,
        pat_growth_pct=10.0,
        margin_signal=0.0,
        debt_health=0.3,
        governance_score=0.5,
        regulatory_risk=0.25,
        near_10y_low=False,
        key_2026_events=["Live demat ticker monitored via news/reports & technical pre-fall radar"],
        key_historical_events=[],
    )


def fetch_live_market_snapshot(stock: StockProfile) -> Tuple[Dict, str]:
    """
    Fetches live market data from Yahoo Finance, trying <SYMBOL>.NS first and <SYMBOL>.BO
    as fallback so any NSE or BSE demat stock works.
    """
    fallback_ret_1m = max(-0.22, min(0.28, (stock.pat_growth_pct / 400.0) * (0.6 + 0.4 * stock.margin_signal)))
    data = {
        "ltp": stock.ref_price,
        "day_change_pct": 0.0,
        "ret_1m_pct": round(fallback_ret_1m * 100.0, 2),
        "vol_ratio": 1.0,
        "below_20dma": False,
        "broke_10d_low": False,
        "distribution_warning": False,
        "tech_warning_reasons": [],
        "source": "baseline_fallback",
    }
    resolved_yf = stock.yf_ticker

    try:
        import yfinance as yf
        candidates = [stock.yf_ticker]
        if stock.yf_ticker.endswith(".NS"):
            candidates.append(f"{stock.symbol}.BO")
        elif stock.yf_ticker.endswith(".BO"):
            candidates.append(f"{stock.symbol}.NS")

        for yf_sym in candidates:
            hist = yf.Ticker(yf_sym).history(period="1mo", interval="1d", timeout=6)
            if hist is not None and len(hist) >= 2:
                closes = hist["Close"].dropna().tolist()
                lows = hist["Low"].dropna().tolist()
                vols = hist["Volume"].dropna().tolist()
                if len(closes) >= 2:
                    resolved_yf = yf_sym
                    ltp = float(closes[-1])
                    prev = float(closes[-2])
                    base_1m = float(closes[0])
                    day_chg = ((ltp - prev) / prev) * 100.0 if prev else 0.0
                    ret_1m = ((ltp - base_1m) / base_1m) * 100.0 if base_1m else 0.0

                    vol_ratio = 1.0
                    if len(vols) >= 5 and np.mean(vols[:-1]) > 0:
                        vol_ratio = float(vols[-1] / np.mean(vols[:-1]))

                    sma_20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else float(np.mean(closes))
                    prior_10d_low = float(min(lows[-11:-1])) if len(lows) >= 11 else float(min(lows[:-1]))

                    below_20dma = ltp < (sma_20 * 0.985)
                    broke_10d_low = ltp < prior_10d_low
                    distribution_warning = (day_chg <= -1.5 and vol_ratio >= 1.55)

                    tech_reasons = []
                    if distribution_warning:
                        tech_reasons.append(f"Stealth distribution: {day_chg:+.2f}% on {vol_ratio:.2f}x volume before major breakdown")
                    if broke_10d_low:
                        tech_reasons.append(f"Broke 10-day support low (₹{prior_10d_low:.2f})")
                    if below_20dma and day_chg < 0:
                        tech_reasons.append(f"Trading below 20-DMA (₹{sma_20:.2f})")

                    data = {
                        "ltp": round(ltp, 2),
                        "day_change_pct": round(day_chg, 2),
                        "ret_1m_pct": round(ret_1m, 2),
                        "vol_ratio": round(vol_ratio, 2),
                        "below_20dma": below_20dma,
                        "broke_10d_low": broke_10d_low,
                        "distribution_warning": distribution_warning,
                        "tech_warning_reasons": tech_reasons,
                        "source": "yfinance_live",
                    }
                    break
    except Exception:
        pass

    return data, resolved_yf


def _parse_pub_age_hours(pub_str: str, now_ist: dt.datetime) -> Optional[float]:
    if not pub_str:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(pub_str)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        delta = now_ist - parsed.astimezone(IST)
        return max(0.0, delta.total_seconds() / 3600.0)
    except Exception:
        return None


def fetch_live_news_risk(stock: StockProfile, resolved_yf: str) -> Dict:
    """
    Scans recent news, corporate reports, and regulatory events (last 72h) for the selected stock
    to detect pre-fall catalysts before a major price drop happens.
    """
    result = {
        "scanned": False,
        "news_shock_score": 0.0,
        "negative_triggers": [],
        "recent_headlines": [],
    }
    now_ist = dt.datetime.now(IST)
    raw_items: List[Tuple[str, Optional[float]]] = []

    try:
        import yfinance as yf
        yf_news = getattr(yf.Ticker(resolved_yf), "news", None) or []
        for item in yf_news[:8]:
            content = item.get("content") if isinstance(item.get("content"), dict) else item
            title = (content.get("title") or "").strip()
            pub_date = content.get("pubDate") or ""
            age_h = None
            if pub_date:
                try:
                    ts = dt.datetime.fromisoformat(pub_date.replace("Z", "+00:00"))
                    age_h = max(0.0, (now_ist - ts.astimezone(IST)).total_seconds() / 3600.0)
                except Exception:
                    age_h = None
            if title:
                raw_items.append((title, age_h))
    except Exception:
        pass

    try:
        name_part = f'"{stock.name}" OR ' if stock.name and stock.name != stock.symbol else ""
        query = urllib.parse.quote(f'{name_part}"{stock.symbol}" NSE OR BSE OR SEBI')
        rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"
        resp = requests.get(rss_url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code == 200 and resp.text:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:8]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                title = (title_el.text or "").strip() if title_el is not None else ""
                age_h = _parse_pub_age_hours(pub_el.text if pub_el is not None else "", now_ist)
                if title:
                    raw_items.append((title, age_h))
    except Exception:
        pass

    result["scanned"] = True
    seen_titles = set()
    neg_scores: List[float] = []
    pos_scores: List[float] = []
    triggers: List[str] = []
    headlines_out: List[str] = []

    for title, age_h in raw_items:
        norm = re.sub(r"\s+", " ", title).strip()
        key = norm.lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)

        if age_h is not None and age_h > 72.0:
            continue

        recency_mult = 1.0 if (age_h is None or age_h <= 24.0) else (0.80 if age_h <= 48.0 else 0.65)
        headlines_out.append(norm)

        for pattern, weight, label in NEGATIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                score = round(weight * recency_mult, 3)
                neg_scores.append(score)
                triggers.append(f"{label}: \"{norm}\"")
                break

        for pattern, weight, _ in POSITIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                pos_scores.append(round(weight * recency_mult, 3))
                break

    net_news = 0.0
    if neg_scores:
        net_news -= min(1.0, max(neg_scores) + 0.12 * (len(neg_scores) - 1))
    if pos_scores and not neg_scores:
        net_news += min(0.5, max(pos_scores))

    result["news_shock_score"] = round(net_news, 3)
    result["negative_triggers"] = triggers[:4]
    result["recent_headlines"] = headlines_out[:5]
    return result


def compute_event_score(stock: StockProfile, news_info: Dict) -> Tuple[float, List[str]]:
    matched_analogs = []
    weighted_sum = 0.0
    weight_total = 0.0

    for ev in HISTORICAL_EVENTS:
        ticker_match = stock.symbol in ev.tickers
        sector_match = ("All" in ev.sectors) or (stock.sector in ev.sectors)
        if not (ticker_match or sector_match):
            continue
        recency_factor = 0.65 + 0.35 * max(0.0, (ev.year - 2015) / 11.0)
        specificity = 1.35 if ticker_match else 0.80
        w = ev.impact_weight * recency_factor * specificity
        weighted_sum += ev.sentiment * w
        weight_total += w
        if ticker_match and ev.year >= 2024:
            matched_analogs.append(f"[{ev.year}] {ev.title}")

    analog_score = (weighted_sum / weight_total) if weight_total > 0 else 0.0

    rev_clamped = max(-0.5, min(1.0, stock.rev_growth_pct / 100.0))
    pat_clamped = max(-0.8, min(1.5, stock.pat_growth_pct / 100.0))
    micro_score = (
        0.35 * pat_clamped
        + 0.25 * rev_clamped
        + 0.25 * stock.margin_signal
        + 0.15 * stock.debt_health
    )
    micro_score = max(-1.0, min(1.0, micro_score))

    drag_penalty = (
        0.22 * max(0.0, -stock.governance_score)
        + 0.18 * max(0.0, -stock.debt_health)
        + 0.15 * stock.regulatory_risk
    )

    news_shock = news_info.get("news_shock_score", 0.0)
    combined = max(-1.0, min(1.0, 0.40 * analog_score + 0.50 * micro_score + 0.35 * news_shock - drag_penalty))
    return combined, matched_analogs[:4]


def predict_horizons(stock: StockProfile, market: Dict, news_info: Dict, resolved_yf: str) -> Dict:
    event_score, analogs = compute_event_score(stock, news_info)

    roce_norm = 0.0
    if stock.roce_pct is not None:
        roce_norm = max(-0.8, min(1.0, (stock.roce_pct - 12.0) / 35.0))
    fund_score = max(-1.0, min(1.0, 0.45 * roce_norm + 0.35 * stock.margin_signal + 0.20 * stock.debt_health))

    mom_raw = (0.65 * (market["ret_1m_pct"] / 15.0)) + (0.35 * (market["day_change_pct"] / 4.0))
    vol_boost = 1.15 if market["vol_ratio"] >= 1.5 else (0.85 if market["vol_ratio"] < 0.6 else 1.0)
    mom_score = max(-1.0, min(1.0, mom_raw * vol_boost))

    regime_score = (0.25 * stock.debt_health) - (0.30 * stock.regulatory_risk) + (0.15 if stock.cohort != "WEALTH_DESTROYER" else -0.25)
    regime_score = max(-1.0, min(1.0, regime_score))

    ltp = market["ltp"]
    horizon_forecasts = {}
    news_shock = news_info.get("news_shock_score", 0.0)

    for h_key, cfg in HORIZONS.items():
        composite = (
            cfg["event_w"] * event_score
            + cfg["mom_w"] * mom_score
            + cfg["fund_w"] * fund_score
            + cfg["regime_w"] * regime_score
        )
        if news_shock < 0 and h_key in ("1W", "1M"):
            composite += (0.45 if h_key == "1W" else 0.30) * news_shock

        if stock.cohort == "WEALTH_DESTROYER" and composite > 0:
            composite *= 0.65

        expected_ret_pct = round(composite * cfg["scale"] * 100.0, 2)
        target_price = round(ltp * (1.0 + expected_ret_pct / 100.0), 2)

        downside_prob = round(
            max(
                8.0,
                min(
                    95.0,
                    50.0
                    - composite * 36.0
                    + stock.regulatory_risk * 14.0
                    + max(0.0, -stock.governance_score) * 18.0
                    + max(0.0, -news_shock) * 22.0,
                ),
            ),
            1,
        )
        confidence = round(
            max(42.0, min(88.0, 58.0 + abs(composite) * 24.0 + (6.0 if market["source"] == "yfinance_live" else 0.0))),
            1,
        )

        horizon_forecasts[h_key] = {
            "trading_days": cfg["days"],
            "expected_return_pct": expected_ret_pct,
            "target_price": target_price,
            "downside_risk_pct": downside_prob,
            "confidence_pct": confidence,
        }

    profit_score = round(
        (0.20 * horizon_forecasts["1W"]["expected_return_pct"]
         + 0.30 * horizon_forecasts["1M"]["expected_return_pct"]
         + 0.30 * horizon_forecasts["3M"]["expected_return_pct"]
         + 0.20 * horizon_forecasts["6M"]["expected_return_pct"])
        * (horizon_forecasts["3M"]["confidence_pct"] / 100.0),
        2,
    )

    pre_fall_risk_score = 0.0
    pre_fall_risk_score += max(0.0, -news_shock) * 48.0
    pre_fall_risk_score += 18.0 if market.get("distribution_warning") else 0.0
    pre_fall_risk_score += 12.0 if market.get("broke_10d_low") else 0.0
    pre_fall_risk_score += 8.0 if (market.get("below_20dma") and market["day_change_pct"] < 0) else 0.0
    pre_fall_risk_score += max(0.0, -horizon_forecasts["1W"]["expected_return_pct"]) * 3.0
    pre_fall_risk_score += stock.regulatory_risk * 14.0
    pre_fall_risk_score += max(0.0, -stock.governance_score) * 16.0
    pre_fall_risk_score += max(0.0, -stock.debt_health) * 12.0
    pre_fall_risk_score = round(min(100.0, pre_fall_risk_score), 1)

    if pre_fall_risk_score >= 75.0:
        fall_warning_level = "CRITICAL"
    elif pre_fall_risk_score >= 55.0:
        fall_warning_level = "ELEVATED"
    elif pre_fall_risk_score >= 35.0:
        fall_warning_level = "WATCH"
    else:
        fall_warning_level = "LOW"

    fall_reasons: List[str] = []
    fall_reasons.extend(news_info.get("negative_triggers", []))
    fall_reasons.extend(market.get("tech_warning_reasons", []))

    if horizon_forecasts["1W"]["expected_return_pct"] <= -3.5:
        fall_reasons.append(f"Projected 1W drop {horizon_forecasts['1W']['expected_return_pct']}% (pre-fall threshold <= -3.5%)")
    if horizon_forecasts["1M"]["expected_return_pct"] <= -8.0:
        fall_reasons.append(f"Projected 1M drop {horizon_forecasts['1M']['expected_return_pct']}% (pre-fall threshold <= -8.0%)")
    if stock.regulatory_risk >= 0.70 and horizon_forecasts["1W"]["expected_return_pct"] < -1.5:
        fall_reasons.append("High regulatory/policy overhang with negative near-term drift")

    major_fall_alert = (
        len(news_info.get("negative_triggers", [])) > 0
        or pre_fall_risk_score >= 55.0
        or horizon_forecasts["1W"]["expected_return_pct"] <= -4.0
        or horizon_forecasts["1M"]["expected_return_pct"] <= -8.0
    )

    return {
        "symbol": stock.symbol,
        "yf_ticker": resolved_yf,
        "name": stock.name,
        "sector": stock.sector,
        "cohort": stock.cohort,
        "is_tagged": True,
        "ltp": ltp,
        "day_change_pct": market["day_change_pct"],
        "ret_1m_pct": market["ret_1m_pct"],
        "vol_ratio": market["vol_ratio"],
        "event_score": round(event_score, 3),
        "profit_score": profit_score,
        "pre_fall_risk_score": pre_fall_risk_score,
        "fall_warning_level": fall_warning_level,
        "forecasts": horizon_forecasts,
        "matched_analogs": analogs,
        "key_2026_events": stock.key_2026_events,
        "key_historical_events": stock.key_historical_events,
        "recent_headlines": news_info.get("recent_headlines", []),
        "major_fall_alert": major_fall_alert,
        "fall_reasons": fall_reasons,
    }


def dispatch_webhook(alerts: List[Dict], payload: Dict) -> None:
    webhook = os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    if webhook and alerts:
        try:
            requests.post(
                webhook,
                json={
                    "generated_at_ist": payload["generated_at_ist"],
                    "alert_count": len(alerts),
                    "alerts": alerts,
                },
                timeout=8,
            )
        except Exception:
            pass


def run_cycle(symbols: Optional[str], out_dir: str) -> Dict:
    os.makedirs(out_dir, exist_ok=True)
    now_ist = dt.datetime.now(IST)
    five_symbols = load_five_selected_symbols(symbols, out_dir)

    all_results = []
    for sym in five_symbols:
        profile = build_profile_for_demat_symbol(sym)
        mkt, resolved_yf = fetch_live_market_snapshot(profile)
        news_info = fetch_live_news_risk(profile, resolved_yf)
        rec = predict_horizons(profile, mkt, news_info, resolved_yf)
        all_results.append(rec)

    top_ranked = sorted(all_results, key=lambda x: x["profit_score"], reverse=True)
    top_20_by_horizon = {
        h: sorted(all_results, key=lambda x: x["forecasts"][h]["expected_return_pct"], reverse=True)
        for h in HORIZONS
    }

    fall_alerts = sorted(
        [r for r in all_results if r["major_fall_alert"]],
        key=lambda x: x["pre_fall_risk_score"],
        reverse=True,
    )

    payload = {
        "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "max_selected_stocks": MAX_SELECTED_STOCKS,
        "selected_symbols": five_symbols,
        "horizons_supported": ["1W", "1M", "3M", "6M"],
        "historical_events_indexed": len(HISTORICAL_EVENTS),
        "tracked_stocks_count": len(all_results),
        "all_stocks": all_results,
        "top_20_profitable": top_ranked,
        "top_20_by_horizon": top_20_by_horizon,
        "tagged_stocks_monitoring": all_results,
        "tagged_pre_fall_alerts": fall_alerts,
        "immediate_fall_alerts": fall_alerts,
    }

    with open(os.path.join(out_dir, "predictions_latest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    with open(os.path.join(out_dir, "alerts_latest.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at_ist": payload["generated_at_ist"],
                "selected_symbols": five_symbols,
                "tagged_pre_fall_alerts": fall_alerts,
                "alerts": fall_alerts,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    dispatch_webhook(fall_alerts, payload)
    return payload


def main():
    parser = argparse.ArgumentParser(description="5-stock demat fall & forecast monitor")
    parser.add_argument("--symbols", "--tagged", dest="symbols", type=str, default="", help="Up to 5 comma-separated NSE/BSE tickers")
    parser.add_argument("--out-dir", type=str, default="output", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    payload = run_cycle(args.symbols, args.out_dir)
    print(
        f"Run complete at {payload['generated_at_ist']} | Selected (max 5): {payload['selected_symbols']} | "
        f"Fall Alerts: {len(payload['immediate_fall_alerts'])}"
    )
    for item in payload["immediate_fall_alerts"]:
        f1w = item["forecasts"]["1W"]["expected_return_pct"]
        print(f"  - {item['symbol']} [{item['fall_warning_level']} | Risk {item['pre_fall_risk_score']}/100 | 1W {f1w:+.2f}%]: {'; '.join(item['fall_reasons'])}")


if __name__ == "__main__":
    main()
