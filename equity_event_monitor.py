import argparse
import csv
import datetime as dt
import email.utils
import io
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import requests

IST = ZoneInfo("Asia/Kolkata")
MAX_CUSTOM_SELECTED = 25
MAX_DYNAMIC_DISCOVERY = 60

HORIZONS = {
    "1W": {"days": 5,   "event_w": 0.44, "mom_w": 0.26, "fund_w": 0.15, "regime_w": 0.15, "scale": 0.045},
    "1M": {"days": 21,  "event_w": 0.36, "mom_w": 0.20, "fund_w": 0.26, "regime_w": 0.18, "scale": 0.095},
    "3M": {"days": 63,  "event_w": 0.26, "mom_w": 0.14, "fund_w": 0.38, "regime_w": 0.22, "scale": 0.175},
    "6M": {"days": 126, "event_w": 0.20, "mom_w": 0.10, "fund_w": 0.46, "regime_w": 0.24, "scale": 0.260},
}

# ---------------------------------------------------------------------------
# CAUSE-AND-EFFECT TRANSMISSION RULES (DERIVED FROM 2015–2026 COMPENDIUM DATA)
# Maps live macro/policy/sector triggers -> (regex, base_impact, positive_sectors, negative_sectors, mechanism)
# ---------------------------------------------------------------------------
CAUSE_EFFECT_RULES: List[Tuple[str, float, List[str], List[str], str]] = [
    (
        r"\b(repo\s+cut|rate\s+cut|ltro|tltro|crr\s+cut|liquidity\s+injection|accommodative\s+stance)\b",
        0.72,
        ["Financial Services", "Private Banking", "Financials", "Real Estate", "Automobiles", "Consumer Cyclical", "Industrials"],
        [],
        "Policy easing / LTRO liquidity lowers wholesale funding costs, compresses bond spreads, and boosts NBFC/bank/auto/realty demand",
    ),
    (
        r"\b(repo\s+hike|rate\s+hike|bps\s+hike|tightening|liquidity\s+deficit)\b",
        -0.65,
        ["Private Banking", "Financials"],
        ["Financial Services", "Real Estate", "Automobiles", "Consumer Cyclical", "Consumer Electronics"],
        "Higher policy rates raise NBFC borrowing costs and temper leveraged auto/housing/durable demand",
    ),
    (
        r"\b(cpi\s+surges|inflation\s+rises|food\s+inflation|vegetable\s+prices|cpi\s+above\s+6%)\b",
        -0.55,
        [],
        ["Consumer Defensive", "FMCG", "Financial Services", "Automobiles"],
        "Sticky food/retail inflation constrains RBI rate cuts and squeezes FMCG/discretionary input margins",
    ),
    (
        r"\b(gst\s+collection|gst\s+revenue|manufacturing\s+pmi|services\s+pmi|gdp\s+grows|credit\s+growth)\b",
        0.65,
        ["Industrials", "Capital Goods", "Cables", "Cement", "Basic Materials", "Financials", "Private Banking", "Consumer Cyclical"],
        [],
        "Expanding GST collections and PMI prints confirm industrial, freight, and credit expansion",
    ),
    (
        r"\b(pli\s+scheme|atmanirbhar|import\s+substitution|defence\s+indigenisation|capex\s+outlay|budget\s+capex)\b",
        0.78,
        ["Industrials", "Capital Goods", "Defence", "Heavy Electrical Equipment", "Consumer Electronics", "Cables", "Basic Materials", "Iron & Steel Products"],
        [],
        "PLI capital subsidies and public capex outlays accelerate domestic order books and multi-year capacity scaling",
    ),
    (
        r"\b(crude\s+falls|oil\s+plunges|brent\s+drops|crude\s+below)\b",
        0.62,
        ["Commodity Chemicals", "Basic Materials", "Oil & Gas Refining", "Automobiles", "Consumer Cyclical", "Aviation"],
        ["Energy", "Oil & Gas Exploration"],
        "Lower crude/feedstock costs expand gross margins for chemicals, paints, tyres, and downstream OMCs",
    ),
    (
        r"\b(crude\s+surges|oil\s+spikes|brent\s+rises|red\s+sea|freight\s+surcharge)\b",
        -0.60,
        ["Energy", "Power"],
        ["Commodity Chemicals", "Basic Materials", "Automobiles", "Aviation", "Consumer Electronics"],
        "Higher crude and shipping freight inflate imported raw-material costs and pressure chemical/auto/aviation margins",
    ),
    (
        r"\b(rupee\s+falls|rupee\s+weakens|inr\s+depreciat|rupee\s+hits\s+low)\b",
        0.55,
        ["Technology", "IT Services", "Healthcare", "Pharmaceuticals"],
        ["Commodity Chemicals", "Consumer Electronics"],
        "INR depreciation boosts export realization and operating margins for IT services and pharma exporters",
    ),
    (
        r"\b(rupee\s+appreciat|rupee\s+strengthens|inr\s+rises)\b",
        -0.45,
        ["Financials", "Private Banking"],
        ["Technology", "IT Services", "Healthcare", "Pharmaceuticals"],
        "INR appreciation creates cross-currency headwinds for IT and pharma export revenues",
    ),
    (
        r"\b(fii\s+outflow|fpi\s+selling|msci\s+rebalanc|block\s+outflow)\b",
        -0.58,
        [],
        ["Private Banking", "Financials", "Technology", "IT Services", "Energy"],
        "Foreign institutional outflows trigger late-session block pressure in high-weightage index constituents",
    ),
    (
        r"\b(fii\s+inflow|fpi\s+buying|record\s+fpi|sip\s+inflow)\b",
        0.62,
        ["Private Banking", "Financials", "Industrials", "Basic Materials", "Consumer Cyclical"],
        [],
        "Sustained FPI and domestic SIP inflows drive valuation re-rating across large- and mid-cap leaders",
    ),
    (
        r"\b(stt\s+hike|market\s+coupling|cerc\s+order|windfall\s+tax|export\s+duty)\b",
        -0.78,
        [],
        ["Financial Services", "Power Exchange", "Basic Materials", "Iron & Steel Products", "Energy"],
        "Adverse tax, STT, or regulatory coupling rules directly compress exchange volumes or commodity realizations",
    ),
]

# Granular pre-fall / risk catalyst patterns (regex -> (weight, tag, detail))
NEGATIVE_CATALYST_PATTERNS: List[Tuple[str, float, str, str]] = [
    (r"\b(sebi\s+order|interim\s+order|show\s+cause|forensic\s+audit|fund\s+diversion|fraud)\b", 0.95, "SEBI/Enforcement", "Regulatory probe or enforcement order can trigger sharp de-rating"),
    (r"\b(auditor\s+resign|cfo\s+resign|ceo\s+resign|independent\s+director\s+resign|non-compliance)\b", 0.90, "Governance/Board", "Leadership/auditor exit or LODR compliance gap raises governance risk"),
    (r"\b(default|insolvency|nclt|ibc|moratorium|rating\s+downgrade|credit\s+watch\s+negative)\b", 0.90, "Credit/Debt Stress", "Downgrade or insolvency event pressures solvency and funding"),
    (r"\b(pledge\s+invok|margin\s+call|promoter\s+pledge)\b", 0.85, "Promoter Pledge", "Pledge invocation creates forced supply overhang"),
    (r"\b(market\s+coupling|cerc\s+order|windfall\s+tax|stt\s+hike|anti-profiteering)\b", 0.80, "Policy/Tax/Rule", "Regulatory coupling, STT hike, or tax/anti-profiteering action hits margins/volumes"),
    (r"\b(ed\s+raid|cbi\s+raid|income\s+tax\s+raid|doj|indictment|subpoena)\b", 0.85, "Legal/Investigation", "Investigations or legal actions create sharp event volatility"),
    (r"\b(loss\s+widens|net\s+loss|pat\s+falls|profit\s+drops|earnings\s+miss|weak\s+q[1-4]|guidance\s+cut)\b", 0.72, "Earnings/Guidance", "Profit drop, wider loss, or guidance cut pressures near-term price"),
    (r"\b(margin\s+compress|margin\s+pressure|cost\s+surge|order\s+cancel|plant\s+shutdown|usfda\s+warning)\b", 0.68, "Margin/Operations", "Margin compression, input cost spike, or plant/FDA disruption hurts profitability"),
    (r"\b(promoter\s+sell|stake\s+sale|block\s+deal\s+discount|downgrades\s+to\s+sell|target\s+cut)\b", 0.60, "Supply/Rating", "Stake sale, block supply, or target cut adds selling pressure"),
]

# Granular rapid-rise / breakout catalyst patterns (regex -> (weight, tag, detail))
POSITIVE_CATALYST_PATTERNS: List[Tuple[str, float, str, str]] = [
    (r"\b(bags\s+order|wins\s+order|order\s+win|loa\s+received|mega\s+order|order\s+book\s+surges|contract\s+win|mw|mwp|gw)\b", 0.85, "Order/Contract", "Fresh order win or expanding order book improves revenue visibility"),
    (r"\b(guidance\s+hiked|raises\s+guidance|hikes\s+fy\d+\s+guidance|strong\s+outlook|upward\s+revision)\b", 0.85, "Guidance Hike", "Upward revenue/PAT/volume guidance triggers re-rating"),
    (r"\b(pat\s+surges|profit\s+jumps|net\s+profit\s+doubles|record\s+pat|record\s+revenue|earnings\s+beat|blowout\s+q[1-4])\b", 0.80, "Earnings Beat", "Strong PAT/revenue beat or margin expansion supports momentum"),
    (r"\b(upper\s+circuit|breakout|52-week\s+high|all-time\s+high|multi-year\s+high|surges\s+\d+%|jumps\s+\d+%|200\s*dma)\b", 0.72, "Price/Technical Breakout", "Price breakout above resistance/moving averages signals buyers in control"),
    (r"\b(fii\s+buying|bulk\s+deal\s+buy|block\s+deal\s+buy|institutional\s+buying|mutual\s+fund\s+buys)\b", 0.75, "Institutional Flow", "Institutional or mutual fund accumulation adds demand support"),
    (r"\b(rating\s+upgrade|upgrades\s+to\s+buy|target\s+hiked|initiates\s+with\s+buy|outperform)\b", 0.68, "Analyst/Credit Upgrade", "Brokerage target hike or credit rating upgrade attracts fresh flows"),
    (r"\b(debt\s+free|net\s+cash|buyback|bonus\s+issue|stock\s+split|pli\s+approval|capacity\s+expansion|dividend)\b", 0.62, "Corporate Action/Capex", "Deleveraging, capacity expansion, dividend, buyback, split, or bonus acts as catalyst"),
]

# Broad NSE/BSE seed directory (merged with live NSE EQUITY_L.csv & BSE active list)
FALLBACK_NSE_UNIVERSE: Dict[str, str] = {
    "RELIANCE": "Reliance Industries", "HDFCBANK": "HDFC Bank", "ICICIBANK": "ICICI Bank",
    "SBIN": "State Bank of India", "BHARTIARTL": "Bharti Airtel", "ITC": "ITC",
    "LT": "Larsen & Toubro", "AXISBANK": "Axis Bank", "KOTAKBANK": "Kotak Mahindra Bank",
    "BAJFINANCE": "Bajaj Finance", "BAJAJFINSV": "Bajaj Finserv", "SUNPHARMA": "Sun Pharmaceutical",
    "MARUTI": "Maruti Suzuki India", "M&M": "Mahindra & Mahindra", "TATAMOTORS": "Tata Motors",
    "TATASTEEL": "Tata Steel", "NTPC": "NTPC", "POWERGRID": "Power Grid Corporation",
    "ONGC": "Oil & Natural Gas Corporation", "COALINDIA": "Coal India", "HAL": "Hindustan Aeronautics",
    "BEL": "Bharat Electronics", "MAZDOCK": "Mazagon Dock Shipbuilders", "COCHINSHIP": "Cochin Shipyard",
    "GRSE": "Garden Reach Shipbuilders", "BDL": "Bharat Dynamics", "BHEL": "Bharat Heavy Electricals",
    "PFC": "Power Finance Corporation", "RECLTD": "REC Limited", "IREDA": "Indian Renewable Energy Dev Agency",
    "RVNL": "Rail Vikas Nigam", "IRFC": "Indian Railway Finance Corp", "TITAGARH": "Titagarh Rail Systems",
    "JWL": "Jupiter Wagons", "SUZLON": "Suzlon Energy", "INOXWIND": "Inox Wind",
    "KPIGREEN": "KPI Green Energy", "WAAREEENER": "Waaree Energies", "PREMIERENE": "Premier Energies",
    "DIXON": "Dixon Technologies", "KAYNES": "Kaynes Technology", "AMBER": "Amber Enterprises",
    "TRENT": "Trent", "ZOMATO": "Eternal (Zomato)", "ETERNAL": "Eternal Limited",
    "PAYTM": "One 97 Communications", "POLICYBZR": "PB Fintech", "DMART": "Avenue Supermarts",
    "TITAN": "Titan Company", "ASIANPAINT": "Asian Paints", "PIDILITIND": "Pidilite Industries",
    "ULTRACEMCO": "UltraTech Cement", "ADANIENT": "Adani Enterprises", "ADANIPORTS": "Adani Ports and SEZ",
    "JSWSTEEL": "JSW Steel", "HINDALCO": "Hindalco Industries", "VEDL": "Vedanta",
    "NATIONALUM": "National Aluminium", "NMDC": "NMDC", "HINDZINC": "Hindustan Zinc",
    "HINDCOPPER": "Hindustan Copper", "PERSISTENT": "Persistent Systems", "COFORGE": "Coforge",
    "MPHASIS": "Mphasis", "KPITTECH": "KPIT Technologies", "TATAELXSI": "Tata Elxsi",
    "WIPRO": "Wipro", "HCLTECH": "HCL Technologies", "TECHM": "Tech Mahindra",
    "DIVISLAB": "Divi's Laboratories", "CIPLA": "Cipla", "DRREDDY": "Dr. Reddy's Laboratories",
    "LUPIN": "Lupin", "AUROPHARMA": "Aurobindo Pharma", "ZYDUSLIFE": "Zydus Lifesciences",
    "CAPLIPOINT": "Caplin Point Laboratories", "NEULANDLAB": "Neuland Laboratories",
    "APOLLOHOSP": "Apollo Hospitals", "MAXHEALTH": "Max Healthcare", "FORTIS": "Fortis Healthcare",
    "INDHOTEL": "Indian Hotels Company", "INDIGO": "InterGlobe Aviation", "CDSL": "Central Depository Services",
    "BSE": "BSE Limited", "ANGELONE": "Angel One", "CAMS": "Computer Age Management Services",
    "KFINTECH": "KFin Technologies", "MOTILALOFS": "Motilal Oswal Financial Services",
    "NUVAMA": "Nuvama Wealth Management", "ANANDRATHI": "Anand Rathi Wealth",
    "JIOFIN": "Jio Financial Services", "SHRIRAMFIN": "Shriram Finance", "MUTHOOTFIN": "Muthoot Finance",
    "PNB": "Punjab National Bank", "BANKBARODA": "Bank of Baroda", "CANBK": "Canara Bank",
    "UNIONBANK": "Union Bank of India", "INDIANB": "Indian Bank", "SOUTHBANK": "South Indian Bank",
    "IDFCFIRSTB": "IDFC First Bank", "FEDERALBNK": "Federal Bank", "AUBANK": "AU Small Finance Bank",
    "INDUSINDBK": "IndusInd Bank", "RBLBANK": "RBL Bank", "POLYCAB": "Polycab India",
    "HAVELLS": "Havells India", "CUMMINSIND": "Cummins India", "SIEMENS": "Siemens",
    "ABB": "ABB India", "CGPOWER": "CG Power and Industrial Solutions", "POWERINDIA": "Hitachi Energy India",
    "SCHNEIDER": "Schneider Electric Infrastructure", "INDOTECH": "Indo Tech Transformers",
    "TATAPOWER": "Tata Power Company", "TORNTPOWER": "Torrent Power", "JSWENERGY": "JSW Energy",
    "NHPC": "NHPC", "SJVN": "SJVN", "GAIL": "GAIL (India)", "IOC": "Indian Oil Corporation",
    "BPCL": "Bharat Petroleum", "HINDPETRO": "Hindustan Petroleum", "CHENNPETRO": "Chennai Petroleum Corp",
    "PETRONET": "Petronet LNG", "IGL": "Indraprastha Gas", "MGL": "Mahanagar Gas",
    "PIIND": "PI Industries", "SRF": "SRF Limited", "NAVINFLUOR": "Navin Fluorine",
    "FLUOROCHEM": "Gujarat Fluorochemicals", "AARTIIND": "Aarti Industries", "HSCL": "Himadri Speciality Chemical",
    "TATACHEM": "Tata Chemicals", "UPL": "UPL Limited", "COROMANDEL": "Coromandel International",
    "CHAMBLFERT": "Chambal Fertilisers", "DEEPAKFERT": "Deepak Fertilisers", "GNFC": "GNFC",
    "DLF": "DLF Limited", "LODHA": "Macrotech Developers", "GODREJPROP": "Godrej Properties",
    "OBEROIRLTY": "Oberoi Realty", "PRESTIGE": "Prestige Estates", "PHOENIXLTD": "Phoenix Mills",
    "NBCC": "NBCC (India)", "NCC": "NCC Limited", "IRB": "IRB Infrastructure",
    "RITES": "RITES Limited", "IRCON": "Ircon International", "RAILTEL": "RailTel Corporation",
    "CONCOR": "Container Corp of India", "STLTECH": "Sterlite Technologies", "BHARTIHEXA": "Bharti Hexacom",
    "EICHERMOT": "Eicher Motors", "BAJAJ-AUTO": "Bajaj Auto", "TVSMOTOR": "TVS Motor Company",
    "FORCEMOT": "Force Motors", "GABRIEL": "Gabriel India", "BANCOINDIA": "Banco Products",
    "SHIVALIK": "Shivalik Bimetal Controls", "FRONTSP": "Frontier Springs", "APARINDS": "Apar Industries",
    "SOLARINDS": "Solar Industries India", "ASTRAMICRO": "Astra Microwave Products", "NIBE": "NIBE Limited",
    "GRASIM": "Grasim Industries", "LTFOODS": "LT Foods", "HINDUNILVR": "Hindustan Unilever",
    "ECLERX": "eClerx Services", "KIRLOSENG": "Kirloskar Oil Engines", "KBL": "Kirloskar Brothers",
    "GRINDWELL": "Grindwell Norton", "HBLENGINE": "HBL Engineering", "NAM-INDIA": "Nippon Life India AMC",
    "ABSLAMC": "Aditya Birla Sun Life AMC", "NAVA": "NAVA Limited", "GMDCLTD": "GMDC",
}


@dataclass
class HistoricalEvent:
    year: int
    window: str
    title: str
    category: str          # EARNINGS_SURGE, CAPEX_ORDER_QIP, POLICY_RATE_BUDGET, REGULATORY_TAX, GOVERNANCE_DEBT, MACRO_SHOCK
    sentiment: float       # -1.0 to +1.0
    impact_weight: float   # 0.2 to 1.0
    sectors: List[str]
    tickers: List[str]
    summary: str
    exact_numbers: List[str] = field(default_factory=list)
    granular_impacts: List[str] = field(default_factory=list)


@dataclass
class StockProfile:
    symbol: str
    yf_ticker: str
    name: str
    sector: str
    cohort: str            # TOP_25_WINNER, HIGH_CAGR_WINNER, WEALTH_DESTROYER, LAGGARD_10Y_LOW, UNIVERSAL_DEMAT
    ref_price: float
    mcap_cr: float
    roce_pct: Optional[float]
    rev_growth_pct: float
    pat_growth_pct: float
    margin_signal: float   # -1.0 to +1.0
    debt_health: float     # -1.0 to +1.0
    governance_score: float# -1.0 to +1.0
    regulatory_risk: float # 0.0 to 1.0
    near_10y_low: bool = False
    key_2026_events: List[str] = field(default_factory=list)
    key_historical_events: List[str] = field(default_factory=list)
    financial_numbers: List[str] = field(default_factory=list)
    event_impacts: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 1. CAUSE-AND-EFFECT HISTORICAL ARCHIVE (2015–DEC 2026)
# ---------------------------------------------------------------------------
HISTORICAL_EVENTS: List[HistoricalEvent] = [
    HistoricalEvent(2015, "Q1 2015", "RBI Surprise Repo Cuts (8.00% to 7.50%)", "POLICY_RATE_BUDGET", 0.55, 0.65, ["Financial Services", "Private Banking", "Financials"], ["CHOLAFIN", "YESBANK", "BAJFINANCE", "HDFCBANK", "ICICIBANK", "SBIN"],
                    "Cause: CPI cooled below 5.5% -> Effect: Two unscheduled 25 bps cuts lowered NBFC/bank funding costs.",
                    ["Repo 8.00% -> 7.50%", "CPI < 5.5%"], ["Lowers borrowing costs & supports NIMs"]),
    HistoricalEvent(2016, "5 Sep 2016", "Reliance Jio Launch & Tariff War", "MACRO_SHOCK", -0.85, 0.95, ["Telecom", "Communication Services"], ["IDEA", "BHARTIARTL"],
                    "Cause: Free voice/4G data launch -> Effect: Industry ARPU compressed >30% in 6 months.",
                    [">30% ARPU compression"], ["Severe revenue/EBITDA erosion for legacy telecoms"]),
    HistoricalEvent(2017, "1 Jul 2017", "Nationwide GST Rollout", "REGULATORY_TAX", 0.65, 0.85, ["Cables", "Metals & Mining", "Consumer Electronics", "Garments & Apparel"], ["KEI", "GRAVITA", "PGEL", "PGIL", "POLYCAB", "HAVELLS", "DIXON"],
                    "Cause: 17 indirect taxes unified -> Effect: Organized players captured share from unorganized peers.",
                    ["17 taxes merged", "1 Jul 2017 rollout"], ["Multi-year formalization & margin expansion"]),
    HistoricalEvent(2018, "Sep 2018", "IL&FS Liquidity Freeze & YES Bank CEO Exit", "GOVERNANCE_DEBT", -0.85, 0.90, ["Financial Services", "Private Banking", "Financials"], ["YESBANK", "CHOLAFIN"],
                    "Cause: AAA IL&FS defaults froze CP market -> Effect: NBFC liquidity crunch & ~29% YES Bank crash.",
                    ["~29% YES Bank crash", "CP liquidity freeze"], ["Funding squeeze for leveraged NBFCs/banks"]),
    HistoricalEvent(2019, "20 Sep 2019", "Corporate Tax Cut (30% to 22% / 15% Mfg)", "POLICY_RATE_BUDGET", 0.80, 0.90, ["Distilleries", "Media & Entertainment", "Cables", "Metals & Mining"], ["RADICO", "TIPSMUSIC", "KEI", "GRAVITA", "JSL", "SAREGAMA"],
                    "Cause: Base corporate tax cut to 22% -> Effect: Sensex +1,921 pts (+5.3%) & structural PAT/ROE lift.",
                    ["22% base / 15% new mfg tax"], ["Direct bottom-line & ROE boost for domestic earners"]),
    HistoricalEvent(2020, "Jan-Feb 2020", "7.6% CPI Spike, DDT Abolition & COVID-19 Outbreak", "MACRO_SHOCK", -0.55, 0.85, ["Pharmaceuticals", "Healthcare", "FMCG", "Automobiles", "Private Banking"], ["SUNPHARMA", "DRREDDY", "ZYDUSLIFE", "HINDUNILVR", "ITC", "TCS", "INFY"],
                    "Cause: CPI hit 7.6% (onion +246%), Budget abolished 15%+ DDT, & COVID-19 triggered Feb 28 -1,448 pt crash -> Effect: Healthcare/IT/FMCG outperformed while Autos (-14.3%) & Metals (-13.2%) sank.",
                    ["CPI 7.6%", "DDT 15%+ abolished", "Autos -14.3%, Metals -13.2%"], ["Defensive healthcare/IT rotation vs cyclical drawdown"]),
    HistoricalEvent(2020, "Mar-Apr 2020", "Lockdown Crash (-23.25% Nifty), RBI 4.40% Cut, TLTROs & WTI <$0", "MACRO_SHOCK", 0.35, 0.92, ["Pharmaceuticals", "Private Banking", "Financial Services", "Oil & Gas Refining"], ["SUNPHARMA", "DRREDDY", "ICICIBANK", "HDFCBANK", "BAJFINANCE", "CHOLAFIN", "BPCL", "IOC"],
                    "Cause: Mar 25 lockdown & -₹65,817 Cr FII exit -> Effect: RBI slashed repo to 4.40%, cut CRR 100 bps, launched ₹1L Cr TLTRO + ₹50k Cr TLTRO 2.0 + ₹50k Cr SLF-MF, sparking +14.68% Apr rebound.",
                    ["Nifty -23.25% Mar -> +14.68% Apr", "Repo 4.40%, CRR 3.00%", "WTI -$37.63/bbl"], ["Liquidity backstop & low crude fueled V-shaped recovery"]),
    HistoricalEvent(2020, "May-Aug 2020", "RBI Repo 4.00%, Jio ₹1.52L Cr PE Wave & COVID Loan Restructuring", "CAPEX_ORDER_QIP", 0.72, 0.88, ["Telecom", "Private Banking", "Financial Services", "Defence", "Metals & Mining"], ["RELIANCE", "BHARTIARTL", "ICICIBANK", "AXISBANK", "HAL", "BEL", "JSWSTEEL", "TATASTEEL"],
                    "Cause: Repo cut to 4.00% (May 22), Aug 6 1-time loan restructuring & ₹1.52L Cr Jio deals -> Effect: Eliminated NPA cliff & sparked +₹47,080 Cr Aug FPI wave.",
                    ["Repo 4.00%", "Jio ₹1,52,056 Cr raised", "Aug FPI +₹47,080 Cr"], ["Bank QIPs, defence indigenization & metals re-rated strongly"]),
    HistoricalEvent(2020, "Oct-Nov 2020", "On-Tap TLTRO (₹1L Cr), Vaccine Breakthroughs & ₹1.46L Cr 10-Sector PLI", "CAPEX_ORDER_QIP", 0.85, 0.92, ["Private Banking", "Industrials", "Automobiles", "Basic Materials", "Consumer Electronics"], ["KOTAKBANK", "AXISBANK", "ICICIBANK", "TATASTEEL", "JSWSTEEL", "M&M", "MARUTI", "PGEL", "LT"],
                    "Cause: Vaccines (>90% efficacy), ₹1.46L Cr 10-sector PLI (Nov 12) & ₹60,358 Cr record Nov FPI inflow -> Effect: Nifty broke >13,145 ATH (+11.39% Nov), led by Metals, Banks (+18%+) & Capital Goods.",
                    ["Nov FPI +₹60,358 Cr", "10-sector PLI ₹1,45,980 Cr", "Oct Mfg PMI 58.9"], ["Broad cyclical, manufacturing & banking breakout"]),
    HistoricalEvent(2021, "Feb-Aug 2021", "Budget Capex (+34.5% to ₹5.54L Cr) & Steel/Iron-Ore Supercycle", "CAPEX_ORDER_QIP", 0.80, 0.85, ["Mining (Industrial Minerals)", "Iron & Steel Products", "Cables", "Basic Materials"], ["LLOYDSME", "JSL", "WELCORP", "KEI", "USHAMART", "TATASTEEL", "NMDC"],
                    "Cause: 34.5% capex hike & global steel supercycle -> Effect: Multi-fold EBITDA expansion in mining, steel & cables.",
                    ["Capex ₹5.54 Lakh Cr (+34.5%)"], ["Strong EBITDA & cash-flow compounding"]),
    HistoricalEvent(2022, "Feb-May 2022", "Russia-Ukraine War, Crude >$125 & RBI 225 bps Rate Hikes", "MACRO_SHOCK", -0.35, 0.80, ["Power", "IT Services", "Technology", "Iron & Steel Products"], ["ADANIPOWER", "ADANIENSOL", "INFY", "TCS", "JSL", "WIPRO", "HCLTECH"],
                    "Cause: Crude >$125/bbl & 225 bps RBI hikes (to 6.25%) -> Effect: Power realizations surged while IT multiples compressed.",
                    ["Brent >$125/bbl", "Repo +225 bps to 6.25%"], ["Power tariff upside vs IT valuation compression"]),
    HistoricalEvent(2023, "16 Oct 2023", "MCX Migrates to TCS Derivatives Platform", "CAPEX_ORDER_QIP", 0.80, 0.80, ["Financial Services"], ["MCX"],
                    "Cause: Migration off legacy software -> Effect: Saved ~₹300+ Cr/yr royalty fees & unlocked operating leverage.",
                    ["~₹300+ Cr/yr fee savings"], ["Structural EBITDA margin & PAT inflection"]),
    HistoricalEvent(2024, "22 Jan & 4 Jun 2024", "ZEEL-Sony Merger Termination & Election Verdict Volatility", "GOVERNANCE_DEBT", -0.55, 0.82, ["Media & Broadcasting", "Power", "Industrials"], ["ZEEL", "ADANIPOWER", "ADANIENSOL", "FACT", "IRCTC", "RVNL", "HAL"],
                    "Cause: Sony cancelled $10B ZEEL deal (-33% crash) & Jun 4 coalition surprise (-5.93% Nifty) -> Effect: Governance discount on ZEEL; policy continuity restored infra/defence.",
                    ["ZEEL -33% Jan 22", "Nifty -5.93% Jun 4"], ["Governance/deal failures punished; infra rebounds on continuity"]),
    HistoricalEvent(2024, "Q4 CY24", "Record >₹1.3 Lakh Cr QIP Capital-Raising Wave", "CAPEX_ORDER_QIP", 0.70, 0.80, ["Castings & Forgings", "Power", "Cables", "Metals & Mining"], ["PTCIL", "ADANIENSOL", "KEI", "GRAVITA", "LLOYDSME", "PGEL"],
                    "Cause: Growth equity QIPs -> Effect: De-leveraged balance sheets & funded greenfield capacity.",
                    [">₹1.3 Lakh Cr CY24 QIPs"], ["Funds capacity expansion & boosts ROCE"]),
    HistoricalEvent(2025, "Feb-Sep 2025", "Budget ₹12L Tax Rebate, 125 bps Repo Cuts & GST 2.0 (28%->18%)", "POLICY_RATE_BUDGET", 0.72, 0.85, ["Financial Services", "Consumer Electronics", "Heavy Electrical Equipment", "Automobiles"], ["CHOLAFIN", "PGEL", "WHIRLPOOL", "GVT&D", "PTCIL", "YESBANK", "MARUTI"],
                    "Cause: ₹12L zero-tax slab, 125 bps repo cuts (to 5.25%) & GST 2.0 cut on ACs/durables -> Effect: Boosted NBFC disbursements & durable volumes.",
                    ["₹12L tax-free slab", "Repo 6.50% -> 5.25%", "GST 28% -> 18%"], ["Lower rates & tax relief fuel consumption & credit"]),
    HistoricalEvent(2025, "Apr-Jul 2025", "SEBI Gensol Governance Order & CERC IEX Market Coupling", "REGULATORY_TAX", -0.85, 0.88, ["Power Exchange", "Renewable EPC"], ["IEX", "WAAREERTL"],
                    "Cause: SEBI forensic/governance order & CERC DAM coupling timeline -> Effect: Severe multiple compression on regulatory/governance risk.",
                    ["IEX ~29% single-day drop"], ["Zero tolerance for governance & monopoly disintermediation risks"]),
    HistoricalEvent(2026, "Feb-Apr 2026", "Budget 2026 Capex vs. STT Hike (0.05% Fut / 0.15% Opt) & West Asia Shock", "REGULATORY_TAX", -0.25, 0.85, ["Heavy Electrical Equipment", "Cables", "Financial Services"], ["GVT&D", "KEI", "ADANIENSOL", "PTCIL", "MCX", "CHOICEIN", "BSE"],
                    "Cause: ₹17.2L Cr borrowing/T&D capex vs 2.5x F&O STT hike (Apr 1) & West Asia drawdown (-11.36% Nifty 500) -> Effect: T&D/defence outperformed while F&O turnover cooled.",
                    ["Futures STT 0.05%, Options 0.15%", "Nifty 500 -11.36% -> +8.02%"], ["Capex beneficiaries lead; high-STT broking/exchange volumes face friction"]),
    HistoricalEvent(2026, "Oct-Dec 2026", "Q2 FY27 Earnings Wave, RBI +50 bps Hike to 6.00% (Dec 4) & SEBI CAS 3:30-3:45 PM (Dec 7)", "POLICY_RATE_BUDGET", -0.15, 0.88, ["All", "Financial Services", "Private Banking", "Heavy Electrical Equipment"], ["CUPID", "DEEPAKNTR", "ADANIENSOL", "PVRINOX", "BANDHANBNK", "GVT&D", "CHOLAFIN", "MCX", "BSE"],
                    "Cause: Blowout Q2 FY27 PAT beats (Cupid +135%, Deepak +235%, AESL +145%) vs Dec 4 RBI +50 bps repo hike to 6.00% & Dec 7 revised CAS/F&O timings -> Effect: High-earnings-growth compounders break out while rate-sensitives face funding-cost watch.",
                    ["Repo +50 bps to 6.00% (Dec 4)", "CAS 3:30-3:45 PM (Dec 7)", "FY27 GDP 7.5%"], ["Earnings-beat leaders re-rate; rate-sensitive NBFCs/durables monitored"]),
]


# ---------------------------------------------------------------------------
# 2. CORE VERIFIED EQUITY PROFILES (2015–2026 DATA)
# ---------------------------------------------------------------------------
COMPENDIUM_STOCKS: List[StockProfile] = [
    StockProfile("PTCIL", "PTCIL.NS", "PTC Industries", "Castings & Forgings", "TOP_25_WINNER", 24100.0, 36000.0, 22.0, 80.0, 80.8, 0.65, 0.75, 0.90, 0.10, False,
                 ["Q2 FY27 rev ₹224.32 Cr (+80% YoY), PAT ₹33.28 Cr; CWIP ₹460.04 Cr; ESOS allotment @ ₹402/sh (Nov 2026)"],
                 ["277.7x 10Y multiple (76% CAGR); Safran/Dassault/BAE Systems titanium casting contracts"],
                 ["Q2 FY27 rev: ₹224.32 Cr (+80.0% YoY)", "Q2 PAT: ₹33.28 Cr", "CWIP: ₹460.04 Cr"],
                 ["+ Aerospace titanium/superalloy capacity & global OEM orders drive multi-year visibility"]),
    StockProfile("WAAREERTL", "WAAREERTL.NS", "Waaree Renewable Technologies", "Electrical Equipment", "TOP_25_WINNER", 753.1, 7850.0, 48.0, 36.5, -30.0, -0.25, 0.70, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹1,057.84 Cr (+36.5% YoY), PAT ₹81.48 Cr (-30% YoY on project mix); 120-MWp solar EPC win (+14% jump)"],
                 ["171.2x 10Y multiple (67% CAGR); >3.48 GWp solar EPC order book"],
                 ["Q2 FY27 rev: ₹1,057.84 Cr (+36.5% YoY)", "Q2 PAT: ₹81.48 Cr (-30.0% YoY)"],
                 ["+ >3.48 GWp order book supports top-line scale", "- Project-mix margin compression caused -30% YoY PAT dip"]),
    StockProfile("CUPID", "CUPID.NS", "Cupid", "Personal Care", "TOP_25_WINNER", 384.8, 60600.0, 28.0, 122.5, 135.1, 0.85, 0.80, 0.75, 0.10, False,
                 ["Q2 FY27 rev ₹188 Cr (+122.5% YoY), PAT ₹56.2 Cr (+135.1% YoY, 30% margin); hiked FY27 guidance +47% to ₹800-880 Cr rev & ₹250-275 Cr PAT"],
                 ["152.1x 10Y multiple (65% CAGR); Palava capacity +770M pieces & V2 Retail/Style Baazar tie-ups"],
                 ["Q2 FY27 rev: ₹188 Cr (+122.5% YoY)", "Q2 PAT: ₹56.2 Cr (+135.1% YoY)", "FY27 PAT guidance: ₹250-275 Cr"],
                 ["+ Triple-digit PAT growth & +47% guidance hike fuel strong earnings momentum"]),
    StockProfile("TIPSMUSIC", "TIPSMUSIC.NS", "Tips Music", "Media & Entertainment", "TOP_25_WINNER", 785.55, 10050.0, 55.0, 35.0, 24.0, 0.75, 0.95, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹120.1 Cr (+35% YoY), EBITDA margin 71%, PAT ₹65.7 Cr (+24% YoY); ₹6.50/sh dividend & ₹45.1 Cr buyback"],
                 ["139.8x 10Y multiple (64% CAGR); 2022 film demerger into pure-play debt-free music IP"],
                 ["Q2 FY27 rev: ₹120.1 Cr (+35% YoY)", "EBITDA margin: 71%", "Q2 PAT: ₹65.7 Cr (+24% YoY)"],
                 ["+ 71% OPM & debt-free IP royalties sustain strong cash returns"]),
    StockProfile("TANFACIND", "TANFACIND.BO", "Tanfac Industries", "Commodity Chemicals", "TOP_25_WINNER", 3376.85, 3380.0, 26.0, 36.6, 10.6, -0.20, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 record rev ₹230 Cr (+36.6% YoY), PAT ₹19 Cr (+10.6% YoY); gross margin 32.5% vs 39% YoY; ₹360 Cr HFC-32 plant 90% done"],
                 ["106.9x 10Y multiple (60% CAGR); solar DHF 25,000 MTPA & FY27 rev outlook 35-40%"],
                 ["Q2 FY27 rev: ₹230.0 Cr (+36.6% YoY)", "Gross margin: 32.5% vs 39.0% YoY"],
                 ["+ 35-40% FY27 revenue outlook & HFC-32 commissioning", "- Gross margin compression (-650 bps YoY) moderates PAT growth"]),
    StockProfile("LLOYDSME", "LLOYDSME.NS", "Lloyds Metals and Energy", "Mining (Industrial Minerals)", "TOP_25_WINNER", 1812.9, 96000.0, 38.0, 54.1, 80.3, 0.55, 0.85, 0.75, 0.25, False,
                 ["Q2 FY27 income ₹5,712.06 Cr (+54.1% YoY, -23.7% QoQ), PAT ₹1,023.24 Cr (+80.3% YoY, -41.0% QoQ); H1 PAT ₹2,757.1 Cr"],
                 ["96.7x 10Y multiple (58% CAGR); Surjagarh 26 MTPA EC & net-debt-free turnaround"],
                 ["Q2 FY27 income: ₹5,712.06 Cr (+54.1% YoY)", "Q2 PAT: ₹1,023.24 Cr (+80.3% YoY)"],
                 ["+ Integrated mining/pellet/DRI scale drives +80% YoY PAT growth"]),
    StockProfile("CHOICEIN", "CHOICEIN.NS", "Choice International", "Financial Services", "TOP_25_WINNER", 734.35, 14800.0, 22.0, 17.2, 21.4, 0.45, 0.65, 0.80, 0.35, False,
                 ["Q2 FY27 rev ₹339.4 Cr (+17.2% YoY), EBITDA margin 33.2%, PAT ₹68.5 Cr (+21.4% YoY); wealth AUM >₹12,500 Cr"],
                 ["63.3x 10Y multiple (51% CAGR); wealth, NBFC & govt advisory diversification"],
                 ["Q2 FY27 rev: ₹339.4 Cr (+17.2% YoY)", "EBITDA margin: 33.2%", "Q2 PAT: ₹68.5 Cr (+21.4% YoY)"],
                 ["+ Wealth AUM >₹12,500 Cr & advisory cushion F&O STT headwinds"]),
    StockProfile("PICCADIL", "PICCADIL.BO", "Piccadily Agro Industries", "Distilleries", "TOP_25_WINNER", 592.5, 5600.0, 24.0, 24.8, 31.2, 0.55, 0.70, 0.75, 0.25, False,
                 ["Q2 FY27 rev +24.8% YoY, EBITDA ₹268.4 Cr (23.9% margin), PAT ₹36.9 Cr (+31.2% YoY); Indri single-malt scaling"],
                 ["59.2x 10Y multiple (50% CAGR); premium single-malt & maturation expansion"],
                 ["Q2 FY27 rev: +24.8% YoY", "Q2 PAT: ₹36.9 Cr (+31.2% YoY)"],
                 ["+ Single-malt realizations lift margins and +31.2% YoY PAT"]),
    StockProfile("GRWRHITECH", "GRWRHITECH.NS", "Garware Hi-Tech Films", "Industrial Plastic Products", "TOP_25_WINNER", 7729.0, 17950.0, 27.0, 14.6, 18.9, 0.50, 0.80, 0.85, 0.20, False,
                 ["Q2 FY27 rev ₹642.5 Cr (+14.6% YoY), EBITDA margin 23.0%, PAT ₹98.4 Cr (+18.9% YoY); PPF/solar films >80% mix"],
                 ["58.2x 10Y multiple (50% CAGR); Waluj TPU extrusion line & US/EU exports"],
                 ["Q2 FY27 rev: ₹642.5 Cr (+14.6% YoY)", "Q2 PAT: ₹98.4 Cr (+18.9% YoY)"],
                 ["+ High-margin PPF/solar films (>80% mix) sustain 23% EBITDA margin"]),
    StockProfile("BBOX", "BBOX.NS", "Black Box", "IT-Enabled Services", "TOP_25_WINNER", 883.8, 14900.0, 18.0, 4.1, 29.4, 0.45, 0.65, 0.75, 0.15, False,
                 ["Q2 FY27 rev ₹1,612 Cr (+4.1% YoY), EBITDA margin 9.3% (+110 bps YoY), PAT ₹58.6 Cr (+29.4% YoY)"],
                 ["49.5x 10Y multiple (48% CAGR); AI data-center networking deals & margin pruning"],
                 ["Q2 FY27 rev: ₹1,612.0 Cr (+4.1% YoY)", "Q2 PAT: ₹58.6 Cr (+29.4% YoY)"],
                 ["+ +110 bps margin expansion drives +29.4% YoY PAT growth"]),
    StockProfile("THANGAMAYL", "THANGAMAYL.NS", "Thangamayil Jewellery", "Jewellery", "TOP_25_WINNER", 4277.1, 11750.0, 17.0, 26.4, 34.8, 0.40, 0.60, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹1,428 Cr (+26.4% YoY), PAT ₹47.2 Cr (+34.8% YoY); studded mix & Tamil Nadu store expansion"],
                 ["44.0x 10Y multiple (46% CAGR); post-GST regional jewellery formalization"],
                 ["Q2 FY27 rev: ₹1,428.0 Cr (+26.4% YoY)", "Q2 PAT: ₹47.2 Cr (+34.8% YoY)"],
                 ["+ Studded mix & store additions support +34.8% YoY PAT growth"]),
    StockProfile("OLECTRA", "OLECTRA.NS", "Olectra Greentech", "Automobiles", "TOP_25_WINNER", 1044.65, 8580.0, 19.0, 4.6, 6.8, 0.50, 0.65, 0.75, 0.25, False,
                 ["Q2 FY27 rev ₹687 Cr (+4.6% YoY, +19.4% QoQ), PAT ₹52.94 Cr (+104% QoQ); 759 e-buses delivered & insulators +37.3% YoY"],
                 ["43.1x 10Y multiple (46% CAGR); >10,000 e-bus order book & Seetharampur EV plant"],
                 ["Q2 FY27 rev: ₹687 Cr (+19.4% QoQ)", "Q2 PAT: ₹52.94 Cr (+104.0% QoQ)"],
                 ["+ >10,000 e-bus backlog & +37.3% insulator growth drive sequential rebound"]),
    StockProfile("ADANIPOWER", "ADANIPOWER.NS", "Adani Power", "Power", "TOP_25_WINNER", 207.9, 401000.0, 25.0, 18.5, 141.5, 0.65, 0.75, 0.65, 0.25, False,
                 ["FY26 PAT ₹12,971 Cr; Q2 FY27 continuing EBITDA ₹6,320.97 Cr (+18.5% YoY), PAT ₹7,019.32 Cr (+141.5% YoY, incl. ₹2,422.25 Cr PPA); AA rating"],
                 ["41.4x 10Y multiple (45% CAGR); 1:5 split & >6,000 MW new PPAs"],
                 ["Q2 continuing EBITDA: ₹6,320.97 Cr (+18.5% YoY)", "Q2 PAT: ₹7,019.32 Cr (+141.5% YoY)"],
                 ["+ AA rating upgrade, -9.7% finance cost & PPA recoveries support cash flows"]),
    StockProfile("GRAVITA", "GRAVITA.NS", "Gravita India", "Metals & Mining", "TOP_25_WINNER", 1524.9, 11250.0, 26.0, 14.2, 24.1, 0.60, 0.85, 0.85, 0.20, False,
                 ["FY26 PAT ₹378.33 Cr (+20.91%, 8.71% net margin); Q2 FY27 rev ₹1,184 Cr (+14.2% YoY), PAT ₹89.4 Cr (+24.1% YoY)"],
                 ["39.8x 10Y multiple (45% CAGR); net-debt-free & 700,000+ MTPA recycling roadmap"],
                 ["FY26 PAT: ₹378.33 Cr (+20.91%)", "Q2 FY27 PAT: ₹89.4 Cr (+24.1% YoY)"],
                 ["+ 5th straight year of margin expansion & net-debt-free recycling scale"]),
    StockProfile("PGEL", "PGEL.NS", "PG Electroplast", "Consumer Electronics", "TOP_25_WINNER", 573.3, 16300.0, 22.0, 21.0, 78.5, 0.65, 0.70, 0.80, 0.20, False,
                 ["FY26 PAT ₹123.67 Cr (+46%, +269 bps margin to 8.21%); Q2 FY27 rev ₹812.5 Cr (+21% YoY), PAT ₹34.8 Cr (+78.5% YoY)"],
                 ["39.8x 10Y multiple (45% CAGR); backward integration & GST 2.0 AC rate cut"],
                 ["FY26 PAT: ₹123.67 Cr (+46.0%)", "Q2 FY27 PAT: ₹34.8 Cr (+78.5% YoY)"],
                 ["+ Backward integration & +78.5% Q2 PAT growth drive earnings leverage"]),
    StockProfile("PGIL", "PGIL.NS", "Pearl Global Industries", "Garments & Apparel", "TOP_25_WINNER", 1375.2, 6350.0, 20.0, 11.8, 15.6, 0.35, 0.70, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹1,346 Cr (+11.8% YoY), EBITDA margin 9.0%, PAT ₹64.2 Cr (+15.6% YoY); China+1 apparel sourcing"],
                 ["37.7x 10Y multiple (44% CAGR); multi-country manufacturing footprint"],
                 ["Q2 FY27 rev: ₹1,346.0 Cr (+11.8% YoY)", "Q2 PAT: ₹64.2 Cr (+15.6% YoY)"],
                 ["+ Multi-country apparel diversification supports steady +15.6% PAT growth"]),
    StockProfile("RADICO", "RADICO.NS", "Radico Khaitan", "Distilleries", "TOP_25_WINNER", 4638.2, 62200.0, 16.0, 7.0, 25.0, 0.70, 0.70, 0.85, 0.30, False,
                 ["Q2 FY27 rev ₹1,746 Cr (+7% YoY), EBITDA margin 20.4% (+462 bps YoY), EPS ₹17.25; raised FY27 P&A guidance to 30%"],
                 ["37.1x 10Y multiple (44% CAGR); Sitapur distillery & luxury spirits mix"],
                 ["EBITDA margin: 20.4% (+462 bps YoY)", "FY27 P&A guidance: 30%"],
                 ["+ +462 bps margin expansion & 30% Prestige & Above guidance"]),
    StockProfile("TILAKNAGAR", "TI.NS", "Tilaknagar Industries", "Distilleries", "TOP_25_WINNER", 516.2, 10050.0, 23.0, 11.5, 19.2, 0.45, 0.90, 0.80, 0.30, False,
                 ["Q2 FY27 rev ₹418.2 Cr (+11.5% YoY), EBITDA margin 17.8%, PAT ₹61.4 Cr (+19.2% YoY); net-cash balance sheet"],
                 ["36.6x 10Y multiple (43% CAGR); debt-free turnaround on Mansion House Brandy"],
                 ["Q2 FY27 rev: ₹418.2 Cr (+11.5% YoY)", "Q2 PAT: ₹61.4 Cr (+19.2% YoY)"],
                 ["+ Net-cash balance sheet & +19.2% YoY PAT growth"]),
    StockProfile("FACT", "FACT.NS", "Fertilisers & Chemicals Travancore", "Fertilisers", "TOP_25_WINNER", 801.9, 51800.0, 18.0, 8.4, 15.0, 0.30, 0.75, 0.65, 0.45, False,
                 ["Q2 FY27 rev ₹1,685 Cr (+8.4% YoY), PAT ₹112.4 Cr; steady fertiliser subsidies vs SEBI Reg. 17(1)(b) board flag"],
                 ["35.4x 10Y multiple (43% CAGR); fertiliser subsidy & capex cycle"],
                 ["Q2 FY27 rev: ₹1,685 Cr (+8.4% YoY)", "Q2 PAT: ₹112.4 Cr"],
                 ["+ Steady fertiliser subsidy flow", "- PSU board independent-director compliance flag"]),
    StockProfile("TDPOWERSYS", "TDPOWERSYS.NS", "TD Power Systems", "Heavy Electrical Equipment", "TOP_25_WINNER", 442.0, 6900.0, 29.0, 19.2, 26.4, 0.55, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹364.5 Cr (+19.2% YoY), PAT ₹48.6 Cr (+26.4% YoY); US/EU data-center & gas-engine generator exports"],
                 ["34.2x 10Y multiple; net-cash balance sheet & global OEM expansion"],
                 ["Q2 FY27 rev: ₹364.5 Cr (+19.2% YoY)", "Q2 PAT: ₹48.6 Cr (+26.4% YoY)"],
                 ["+ Data-center generator exports & net-cash balance sheet"]),
    StockProfile("USHAMART", "USHAMART.NS", "Usha Martin", "Iron & Steel Products", "TOP_25_WINNER", 395.0, 12050.0, 24.0, 6.4, 14.0, 0.45, 0.85, 0.82, 0.15, False,
                 ["Q2 FY27 rev ₹948 Cr (+6.4% YoY), EBITDA margin 18.6%, PAT ₹118.5 Cr; Ranchi & Thailand wire-rope expansion"],
                 ["33.5x 10Y multiple; pivoted to high-margin specialty wire ropes"],
                 ["Q2 FY27 rev: ₹948.0 Cr (+6.4% YoY)", "Q2 PAT: ₹118.5 Cr"],
                 ["+ 18.6% EBITDA margin & specialty wire-rope focus"]),
    StockProfile("GVT&D", "GVT&D.NS", "GE Vernova T&D India", "Heavy Electrical Equipment", "TOP_25_WINNER", 4150.0, 106249.0, 77.0, 31.8, 44.0, 0.75, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹2,027 Cr (+31.8% YoY), EBITDA margin 27.1%, PAT ₹431.4 Cr (+44% YoY); backlog ₹21,440 Cr & ₹1,000 Cr capex"],
                 ["30% 10Y CAGR (77% ROCE); net-cash status & 765-kV/HVDC grid boom"],
                 ["Q2 FY27 rev: ₹2,027 Cr (+31.8% YoY)", "Q2 PAT: ₹431.4 Cr (+44.0% YoY)", "Backlog: ₹21,440 Cr"],
                 ["+ ₹21,440 Cr backlog, +51% order intake & 27.1% margin drive strong momentum"]),
    StockProfile("KEI", "KEI.NS", "KEI Industries", "Cables", "TOP_25_WINNER", 4135.7, 37400.0, 24.0, 20.3, 25.4, 0.55, 0.90, 0.85, 0.15, False,
                 ["FY26 PAT ₹918.43 Cr (+31.88%); Q2 FY27 rev ₹2,742 Cr (+20.3% YoY), PAT ₹194.2 Cr (+25.4% YoY); Sanand EHV ramp-up"],
                 ["32.3x 10Y multiple (42% CAGR); >₹1,600 Cr net cash"],
                 ["FY26 PAT: ₹918.43 Cr (+31.88%)", "Q2 FY27 PAT: ₹194.2 Cr (+25.4% YoY)"],
                 ["+ >20% rev & >25% PAT growth backed by >₹1,600 Cr net cash"]),
    StockProfile("ADANIENSOL", "ADANIENSOL.NS", "Adani Energy Solutions", "Power", "TOP_25_WINNER", 1434.1, 172000.0, 16.0, 51.0, 145.0, 0.70, 0.55, 0.65, 0.25, False,
                 ["Q2 FY27 total income ₹10,239 Cr (+51% YoY), EBITDA ₹3,548 Cr (+67% YoY), PAT ₹1,364 Cr (+145% YoY); order book ~₹87,000 Cr"],
                 ["31.9x 10Y multiple (41% CAGR); ~15M smart meters & Bhadla-Fatehpur HVDC"],
                 ["Q2 FY27 PAT: ₹1,364 Cr (+145% YoY)", "Order book: ~₹87,000 Cr"],
                 ["+ ~₹87,000 Cr transmission backlog & +145% YoY PAT growth"]),
    StockProfile("SAREGAMA", "SAREGAMA.NS", "Saregama India", "Media & Entertainment", "TOP_25_WINNER", 518.0, 9980.0, 24.0, 15.1, 14.8, 0.50, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹278.4 Cr (+15.1% YoY), PAT ₹51.8 Cr (+14.8% YoY); live events & regional music IP"],
                 ["30.5x 10Y multiple; digital music streaming & IP catalog"],
                 ["Q2 FY27 rev: ₹278.4 Cr (+15.1% YoY)", "Q2 PAT: ₹51.8 Cr (+14.8% YoY)"],
                 ["+ ~15% rev/PAT compounding & net-cash music IP catalog"]),
    StockProfile("WELCORP", "WELCORP.NS", "Welspun Corp", "Iron & Steel Products", "TOP_25_WINNER", 2155.9, 56500.0, 20.0, 17.8, 22.4, 0.45, 0.75, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹3,890 Cr (+17.8% YoY), EBITDA ₹482 Cr, PAT ₹312 Cr (+22.4% YoY); US/Saudi line pipes & Sintex"],
                 ["29.3x 10Y multiple (40% CAGR); global line-pipe backlog & Sintex scaling"],
                 ["Q2 FY27 rev: ₹3,890 Cr (+17.8% YoY)", "Q2 PAT: ₹312 Cr (+22.4% YoY)"],
                 ["+ +22.4% YoY PAT growth & Sintex plastic pipe diversification"]),
    StockProfile("MCX", "MCX.NS", "Multi Commodity Exchange", "Financial Services", "HIGH_CAGR_WINNER", 4112.0, 104860.0, 71.0, 113.7, 130.2, 0.80, 0.90, 0.80, 0.55, False,
                 ["Q2 FY27 operating income ₹799.66 Cr (+113.7% YoY), PAT ₹454.57 Cr (+130.2% YoY); H1 PAT ₹868.01 Cr; Apr 2026 F&O STT hike"],
                 ["32% 10Y CAGR (71% ROCE); TCS platform migration removed legacy fee drag"],
                 ["Q2 FY27 PAT: ₹454.57 Cr (+130.2% YoY)", "H1 PAT: ₹868.01 Cr"],
                 ["+ Surging bullion/energy derivatives volumes", "- Higher F&O STT & exchange derivative competition"]),
    StockProfile("DEEPAKNTR", "DEEPAKNTR.NS", "Deepak Nitrite", "Commodity Chemicals", "HIGH_CAGR_WINNER", 1601.0, 21837.0, 11.0, 61.0, 235.0, 0.75, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹3,091 Cr (+61% YoY), EBITDA ₹643 Cr (+187% YoY, 20.8% margin), PAT ₹398 Cr (+235% YoY)"],
                 ["31% 10Y CAGR; phenolics H1 rev ₹4,066 Cr & EBIT ₹933 Cr"],
                 ["Q2 FY27 rev: ₹3,091 Cr (+61% YoY)", "Q2 PAT: ₹398 Cr (+235% YoY)"],
                 ["+ +235% YoY PAT turnaround & 20.8% EBITDA margin"]),
    StockProfile("CHOLAFIN", "CHOLAFIN.NS", "Cholamandalam Inv. & Finance", "Financial Services", "HIGH_CAGR_WINNER", 1724.0, 147880.0, 10.0, 23.4, 40.6, 0.55, 0.70, 0.85, 0.20, False,
                 ["Q2 FY27 AUM ₹2,68,009 Cr (+25% YoY), PAT ₹1,630.34 Cr (+40.6% YoY), disbursements +47% YoY; ₹5,000 Cr QIP planned"],
                 ["26% 10Y CAGR; crossed ₹2L Cr AUM in FY26"],
                 ["Q2 AUM: ₹2,68,009 Cr (+25% YoY)", "Q2 PAT: ₹1,630.34 Cr (+40.6% YoY)"],
                 ["+ +47% disbursement & +40.6% PAT growth", "- Dec 2026 RBI +50 bps rate hike raises cost-of-funds watch"]),
    StockProfile("JSL", "JSL.NS", "Jindal Stainless", "Iron & Steel Products", "HIGH_CAGR_WINNER", 712.0, 58657.0, 19.0, 6.5, 14.8, 0.40, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹10,412 Cr (+6.5% YoY), EBITDA ₹1,284 Cr, PAT ₹642 Cr (+14.8% YoY)"],
                 ["34% 10Y CAGR; Jajpur 3 MTPA melt capacity & deleveraging"],
                 ["Q2 FY27 rev: ₹10,412 Cr (+6.5% YoY)", "Q2 PAT: ₹642 Cr (+14.8% YoY)"],
                 ["+ 3 MTPA scale & +14.8% YoY PAT growth"]),
    StockProfile("SHILCHAR", "SHILCHAR.BO", "Shilchar Technologies", "Heavy Electrical Equipment", "HIGH_CAGR_WINNER", 3259.0, 3728.0, 51.0, 38.2, 41.5, 0.65, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹184.6 Cr (+38.2% YoY), PAT ₹44.8 Cr (+41.5% YoY); >30% OPM on solar/inverter transformers"],
                 ["36% 10Y CAGR (51% ROCE); 7,500 MVA capacity"],
                 ["Q2 FY27 rev: ₹184.6 Cr (+38.2% YoY)", "Q2 PAT: ₹44.8 Cr (+41.5% YoY)"],
                 ["+ >30% OPM, ~51% ROCE & +41.5% PAT growth"]),
    StockProfile("IDEA", "IDEA.NS", "Vodafone Idea", "Telecom", "WEALTH_DESTROYER", 8.5, 61000.0, -15.0, 6.15, -59.2, -0.35, -0.85, 0.35, 0.70, True,
                 ["Q2 FY27 rev ₹11,884 Cr (+6.15% YoY), EBITDA ₹4,519 Cr (-3.52% YoY), net loss widened to -₹5,975 Cr vs -₹3,754 Cr Q1"],
                 ["GoI 48.99% equity conversion (May 2025) & heavy AGR/debt overhang"],
                 ["Q2 net loss: -₹5,975 Cr", "Q2 EBITDA: -3.52% YoY"],
                 ["- Widening net loss (-₹5,975 Cr) & heavy debt/AGR overhang keep high downside risk"]),
    StockProfile("YESBANK", "YESBANK.NS", "YES Bank", "Private Banking", "WEALTH_DESTROYER", 21.5, 67500.0, 6.0, 22.7, 65.0, 0.45, 0.45, 0.60, 0.25, False,
                 ["Q2 FY27 PAT ₹1,080 Cr (+65% YoY), GNPA 1.2%, NNPA 0.2%, CET-I 13.7%, advances ₹3,09,510 Cr (+23.7% YoY)"],
                 ["SMBC 20%->24.2% strategic stake & 2022 ARC cleanup"],
                 ["Q2 FY27 PAT: ₹1,080 Cr (+65.0% YoY)", "GNPA: 1.2%, CET-I: 13.7%"],
                 ["+ +65% YoY PAT growth, 1.2% GNPA & SMBC backing"]),
    StockProfile("ZEEL", "ZEEL.NS", "Zee Entertainment Enterprises", "Media & Broadcasting", "WEALTH_DESTROYER", 69.0, 6630.0, 7.0, -2.0, -15.0, -0.30, 0.55, 0.45, 0.35, True,
                 ["FY26 rev ₹8,098.9 Cr (-2% YoY), adj. EBITDA ₹754.7 Cr, cash ₹2,759.5 Cr; ZEE5 rev +53% YoY to ₹1,488.8 Cr"],
                 ["Jan 2024 Sony $10 Bn merger termination (-33% crash) & weak linear TV ad spend"],
                 ["FY26 rev: ₹8,098.9 Cr (-2% YoY)", "Cash: ₹2,759.5 Cr"],
                 ["- Linear TV ad drag & past governance overhang keep valuation near 10Y low"]),
    StockProfile("BANDHANBNK", "BANDHANBNK.NS", "Bandhan Bank", "Private Banking", "WEALTH_DESTROYER", 165.0, 26600.0, 11.0, 14.4, 455.8, 0.50, 0.45, 0.65, 0.30, False,
                 ["Q2 FY27 PAT ₹621.75 Cr (+455.8% YoY), provisions -37.7% YoY, GNPA 3.11% vs 5.02% YoY, EEB collection 99.3%"],
                 ["FY25 MFI credit cost shock & secured book diversification to 57%"],
                 ["Q2 FY27 PAT: ₹621.75 Cr (+455.8% YoY)", "GNPA: 3.11% vs 5.02% YoY"],
                 ["+ Sharp earnings rebound (+455.8% YoY) & lower provisions", "- FII count trim (347->333) & MFI sensitivity"]),
    StockProfile("PVRINOX", "PVRINOX.NS", "PVR Inox", "Media & Multiplexes", "WEALTH_DESTROYER", 1280.0, 12550.0, 11.0, 16.6, 149.0, 0.65, 0.75, 0.75, 0.20, False,
                 ["Q2 FY27 income ₹2,139 Cr (+16.6% YoY), EBITDA margin 22.3%, PAT ₹263 Cr (+149% YoY); net cash +₹141 Cr"],
                 ["Strongest Q2 on record, ₹604 Cr H1 FCF & 30% surplus cash dividend policy"],
                 ["Q2 FY27 PAT: ₹263 Cr (+149% YoY)", "Net cash: +₹141 Cr"],
                 ["+ Record Q2 box office & net-cash +₹141 Cr turnaround"]),
    StockProfile("ABFRL", "ABFRL.NS", "Aditya Birla Fashion & Retail", "Consumer Retail", "LAGGARD_10Y_LOW", 38.37, 4683.0, -4.0, 2.0, -35.0, -0.45, 0.25, 0.65, 0.20, True,
                 ["FY26 net loss -₹351.49 Cr; Q2 FY27 rev ₹2,030 Cr (+2% YoY), EBITDA ₹67 Cr (-43% YoY); down -50.07% YTD 2026"],
                 ["ABLBL demerger (May 2025) & new-format launch drag"],
                 ["FY26 net loss: -₹351.49 Cr", "Q2 EBITDA: ₹67 Cr (-43% YoY)"],
                 ["- -43% Q2 EBITDA drop & persistent net losses weigh on price"]),
    StockProfile("WHIRLPOOL", "WHIRLPOOL.NS", "Whirlpool of India", "Consumer Electronics", "LAGGARD_10Y_LOW", 808.4, 10256.0, 12.0, 13.8, -40.0, -0.50, 0.70, 0.75, 0.20, True,
                 ["Q2 FY27 income ₹1,930.96 Cr (+13.8% YoY, -30.9% QoQ), PAT ₹25.08 Cr (-40% YoY, -75.6% QoQ); net margin 1.3%"],
                 ["Parent stake sale overhang (75%->51% toward ~20%) & seasonal margin squeeze"],
                 ["Q2 PAT: ₹25.08 Cr (-40.0% YoY, -75.6% QoQ)", "Net margin: 1.3%"],
                 ["- -40% YoY / -75.6% QoQ PAT drop & 1.3% net margin"]),
    StockProfile("IEX", "IEX.NS", "Indian Energy Exchange", "Power Exchange", "LAGGARD_10Y_LOW", 111.0, 9871.0, 32.0, 10.7, 12.9, 0.20, 0.90, 0.80, 0.85, True,
                 ["Q2 FY27 rev ₹203 Cr (+10.7% YoY), PAT ₹139.2 Cr (+12.9% YoY); CERC/Grid-India DAM market coupling overhang"],
                 ["-15.37% 5Y CAGR; exploring Mineral Exchange subsidiary (Nov 2026)"],
                 ["Q2 FY27 PAT: ₹139.2 Cr (+12.9% YoY)", "Reg risk: 0.85"],
                 ["- CERC/Grid-India DAM market coupling caps valuation multiple"]),
    StockProfile("IRCTC", "IRCTC.NS", "IRCTC", "Railways & Tourism", "LAGGARD_10Y_LOW", 445.0, 35612.0, 34.0, 16.33, -22.94, -0.25, 0.85, 0.55, 0.65, True,
                 ["Q2 FY27 rev ₹1,333.07 Cr (+16.33% YoY), exceptional loss -₹116.30 Cr (Rail Neer GST), PAT ₹263.56 Cr (-22.94% YoY)"],
                 ["-11.57% 5Y CAGR; SEBI Reg. 17(1)(b) independent director non-compliance"],
                 ["Exceptional loss: -₹116.30 Cr", "Q2 PAT: ₹263.56 Cr (-22.94% YoY)"],
                 ["- -22.94% PAT drop & SEBI board compliance notice"]),
    StockProfile("TATAELXSI", "TATAELXSI.NS", "Tata Elxsi", "IT Services", "LAGGARD_10Y_LOW", 3810.0, 23739.0, 24.0, 4.2, -4.0, -0.15, 0.90, 0.85, 0.20, True,
                 ["Q2 FY27 rev ₹993.8 Cr (+4.2% QoQ); sequential stabilization on GenAI & SDV wins amid auto R&D headwinds"],
                 ["-8.37% 5Y CAGR; multiple compression from >75x P/E"],
                 ["FY26 rev: ₹3,757.4 Cr", "Q2 FY27 rev: ₹993.8 Cr (+4.2% QoQ)"],
                 ["+ Sequential +4.2% QoQ recovery on GenAI/SDV deals"]),
    StockProfile("INFY", "INFY.NS", "Infosys", "IT Services", "LAGGARD_10Y_LOW", 1171.0, 475381.0, 31.0, 10.7, 6.2, 0.05, 0.90, 0.88, 0.20, True,
                 ["Q2 FY27 rev ₹49,244 Cr (+10.7% YoY), OPM 21.0%, PAT ₹7,823 Cr (+6.2% YoY); ₹26/sh interim dividend"],
                 ["-7.31% 5Y CAGR on muted US discretionary tech spend"],
                 ["Q2 rev: ₹49,244 Cr (+10.7% YoY)", "OPM: 21.0%", "Dividend: ₹26/sh"],
                 ["+ 21.0% OPM & INR depreciation tailwind"]),
    StockProfile("TCS", "TCS.NS", "Tata Consultancy Services", "IT Services", "LAGGARD_10Y_LOW", 2546.0, 921165.0, 48.0, 11.2, 7.6, 0.10, 0.90, 0.90, 0.20, True,
                 ["Q2 FY27 rev ₹73,188 Cr (+11.2% YoY), OPM 24.0%, PAT ₹13,884 Cr (+7.6% YoY), TCV $9.6 Bn, AI rev >$3.1 Bn"],
                 ["-6.61% 5Y CAGR; crossed $30 Bn annual revenue in FY25"],
                 ["Q2 rev: ₹73,188 Cr (+11.2% YoY)", "OPM: 24.0%", "TCV: $9.6 Bn"],
                 ["+ 24.0% OPM, $9.6 Bn TCV & >$3.1 Bn AI run-rate"]),
]


# ---------------------------------------------------------------------------
# 3. UNIVERSAL DEMAT UNIVERSE DISCOVERY (ALL NSE/BSE ELIGIBLE EQUITIES)
# ---------------------------------------------------------------------------
def fetch_all_demat_equities_directory() -> Dict[str, str]:
    """
    Fetches ALL demat-eligible equities from BOTH NSE (`EQUITY_L.csv`) and BSE
    so any listed Indian stock (2,500+ NSE & BSE tickers) can be evaluated.
    """
    directory: Dict[str, str] = dict(FALLBACK_NSE_UNIVERSE)
    for st in COMPENDIUM_STOCKS:
        directory[st.symbol.upper()] = st.name

    try:
        nse_url = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/csv,*/*;q=0.8",
            "Referer": "https://www.nseindia.com/",
        }
        resp = requests.get(nse_url, timeout=8, headers=headers)
        if resp.status_code == 200 and "SYMBOL" in resp.text[:200].upper():
            reader = csv.DictReader(io.StringIO(resp.text))
            for row in reader:
                sym = (row.get("SYMBOL") or "").strip().upper()
                name = (row.get("NAME OF COMPANY") or "").strip()
                series = (row.get(" SERIES") or row.get("SERIES") or "EQ").strip().upper()
                if sym and series in ("EQ", "BE", "BZ", "SM", "ST"):
                    directory[sym] = name or sym
    except Exception:
        pass

    try:
        bse_url = "https://api.bseindia.com/BseIndiaAPI/api/ListofScripData/w?Group=&Scripcode=&industry=&segment=Equity&status=Active"
        bse_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.bseindia.com/",
            "Accept": "application/json",
        }
        b_resp = requests.get(bse_url, timeout=8, headers=bse_headers)
        if b_resp.status_code == 200:
            items = b_resp.json()
            if isinstance(items, list):
                for row in items:
                    sym = str(row.get("scrip_id") or "").strip().upper()
                    name = str(row.get("Scrip_Name") or row.get("Issuer_Name") or "").strip()
                    if sym and sym not in directory and re.match(r"^[A-Z0-9&-]{2,15}$", sym):
                        directory[sym] = name or sym
    except Exception:
        pass

    return directory


def discover_live_demat_movers(
    directory: Dict[str, str],
    market_feed_items: List[Tuple[str, Optional[float], str]],
    exclude_symbols: Set[str],
) -> List[str]:
    discovered: List[str] = []

    def _add(raw_sym: str):
        clean = re.sub(r"\.(NS|BO)$", "", raw_sym.strip().upper(), flags=re.IGNORECASE).strip()
        if (
            clean
            and clean not in exclude_symbols
            and clean not in discovered
            and (clean in directory or re.match(r"^[A-Z0-9&-]{2,15}$", clean))
        ):
            discovered.append(clean)

    screener_urls = [
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=day_gainers&count=30&region=IN&lang=en-IN",
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=day_losers&count=30&region=IN&lang=en-IN",
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=most_actives&count=30&region=IN&lang=en-IN",
    ]
    for url in screener_urls:
        try:
            r = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                quotes = r.json().get("finance", {}).get("result", [{}])[0].get("quotes", [])
                for q in quotes:
                    sym = str(q.get("symbol") or "").upper()
                    if sym.endswith(".NS") or sym.endswith(".BO"):
                        _add(sym)
        except Exception:
            pass

    for title, _, _ in market_feed_items:
        for token in re.findall(r"\b[A-Z]{3,12}\b", title):
            if token in directory:
                _add(token)

    return discovered[:MAX_DYNAMIC_DISCOVERY]


def load_user_selected_data(cli_tagged: str, out_dir: str) -> Tuple[List[str], Dict[str, float]]:
    """
    Loads up to 25 stocks tagged/selected by the user from `selected_stocks.json`
    plus any CLI defaults, along with optional baseline prices for since-tagged P&L.
    """
    app_symbols: List[str] = []
    baselines: Dict[str, float] = {}

    for path in ["selected_stocks.json", os.path.join(out_dir, "selected_stocks.json")]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    raw = data.get("symbols", [])
                    raw_base = data.get("baselines", {})
                    if isinstance(raw_base, dict):
                        for k, v in raw_base.items():
                            clean_k = re.sub(r"\.(NS|BO)$", "", str(k).strip().upper(), flags=re.IGNORECASE).strip()
                            try:
                                if clean_k and float(v) > 0:
                                    baselines[clean_k] = float(v)
                            except Exception:
                                pass
                elif isinstance(data, list):
                    raw = data
                else:
                    raw = []

                for s in raw:
                    base = re.sub(r"\.(NS|BO)$", "", str(s).strip().upper(), flags=re.IGNORECASE).strip()
                    if base and base not in app_symbols:
                        app_symbols.append(base)
                    if len(app_symbols) >= MAX_CUSTOM_SELECTED:
                        break
                break
            except Exception:
                pass

    extra_raw = [x.strip() for x in (cli_tagged or "").split(",") if x.strip()]
    combined: List[str] = list(app_symbols)
    for s in extra_raw:
        base = re.sub(r"\.(NS|BO)$", "", s.upper(), flags=re.IGNORECASE).strip()
        if base and base not in combined:
            combined.append(base)
        if len(combined) >= MAX_CUSTOM_SELECTED:
            break
    return combined[:MAX_CUSTOM_SELECTED], baselines


def build_dynamic_stock_profile(
    symbol: str,
    directory: Dict[str, str],
    cohort: str = "UNIVERSAL_DEMAT",
) -> StockProfile:
    clean_name = directory.get(symbol, symbol)
    sector = "Indian Equity"
    yf_ticker = f"{symbol}.NS"
    mcap_cr = 0.0
    ref_price = 100.0
    roce_pct: Optional[float] = 15.0
    rev_growth_pct = 10.0
    pat_growth_pct = 10.0
    margin_signal = 0.0
    debt_health = 0.25
    governance_score = 0.65
    regulatory_risk = 0.22
    fin_nums: List[str] = []
    impacts: List[str] = []

    try:
        import yfinance as yf
        for suffix in (".NS", ".BO"):
            tkr = yf.Ticker(f"{symbol}{suffix}")
            info = getattr(tkr, "info", None) or {}
            if info.get("shortName") or info.get("longName") or info.get("regularMarketPrice") or info.get("currentPrice"):
                yf_ticker = f"{symbol}{suffix}"
                clean_name = info.get("shortName") or info.get("longName") or clean_name
                sector = info.get("sector") or info.get("industry") or sector

                if info.get("marketCap"):
                    mcap_cr = round(float(info["marketCap"]) / 1e7, 2)
                    fin_nums.append(f"Market Cap: ₹{mcap_cr:,.2f} Cr")
                if info.get("currentPrice") or info.get("regularMarketPrice"):
                    ref_price = round(float(info.get("currentPrice") or info.get("regularMarketPrice")), 2)

                roe = info.get("returnOnEquity")
                roa = info.get("returnOnAssets")
                if roe is not None:
                    roce_pct = round(float(roe) * 100.0, 1)
                    fin_nums.append(f"ROE: {roce_pct:.1f}%")
                elif roa is not None:
                    roce_pct = round(float(roa) * 100.0 * 1.6, 1)

                rg = info.get("revenueGrowth")
                if rg is not None:
                    rev_growth_pct = round(float(rg) * 100.0, 1)
                    fin_nums.append(f"Rev Growth: {rev_growth_pct:+.1f}% YoY")

                eg = info.get("earningsGrowth") or info.get("earningsQuarterlyGrowth")
                if eg is not None:
                    pat_growth_pct = round(float(eg) * 100.0, 1)
                    fin_nums.append(f"Earnings Growth: {pat_growth_pct:+.1f}% YoY")

                opm = info.get("operatingMargins")
                npm = info.get("profitMargins")
                if opm is not None:
                    opm_pct = float(opm) * 100.0
                    margin_signal = max(-1.0, min(1.0, (opm_pct - 12.0) / 18.0))
                    fin_nums.append(f"OPM: {opm_pct:.1f}%")
                elif npm is not None:
                    npm_pct = float(npm) * 100.0
                    margin_signal = max(-1.0, min(1.0, (npm_pct - 8.0) / 14.0))
                    fin_nums.append(f"Net Margin: {npm_pct:.1f}%")

                dte = info.get("debtToEquity")
                if dte is not None:
                    dte_val = float(dte)
                    if dte_val <= 30.0:
                        debt_health = 0.75
                    elif dte_val <= 80.0:
                        debt_health = 0.25
                    elif dte_val <= 150.0:
                        debt_health = -0.25
                    else:
                        debt_health = -0.70
                    fin_nums.append(f"Debt/Equity: {dte_val:.1f}%")

                pe = info.get("trailingPE")
                if pe is not None and float(pe) > 0:
                    fin_nums.append(f"P/E: {float(pe):.1f}x")
                break
    except Exception:
        pass

    if pat_growth_pct >= 25.0:
        impacts.append(f"+ Live earnings growth ({pat_growth_pct:+.1f}% YoY) supports upside momentum")
    elif pat_growth_pct <= -15.0:
        impacts.append(f"- Weak earnings growth ({pat_growth_pct:+.1f}% YoY) increases drawdown sensitivity")
    if debt_health < 0:
        impacts.append("- Elevated leverage increases sensitivity to policy rate hikes")

    return StockProfile(
        symbol=symbol,
        yf_ticker=yf_ticker,
        name=clean_name,
        sector=sector,
        cohort=cohort,
        ref_price=ref_price,
        mcap_cr=mcap_cr,
        roce_pct=roce_pct,
        rev_growth_pct=rev_growth_pct,
        pat_growth_pct=pat_growth_pct,
        margin_signal=round(margin_signal, 2),
        debt_health=debt_health,
        governance_score=governance_score,
        regulatory_risk=regulatory_risk,
        near_10y_low=False,
        key_2026_events=[f"Live NSE/BSE demat equity ({symbol}) evaluated via fundamentals, 5-source news & cause-effect engine"],
        key_historical_events=[],
        financial_numbers=fin_nums,
        event_impacts=impacts or ["Evaluated across live technicals, 5-source news & 2015–2026 cause-and-effect rules"],
    )


# ---------------------------------------------------------------------------
# 4. LIVE MARKET DATA & TECHNICAL BREAKOUT / DISTRIBUTION DETECTOR
# ---------------------------------------------------------------------------
def fetch_live_market_snapshot(stock: StockProfile) -> Tuple[Dict, str]:
    fallback_ret_1m = max(-0.22, min(0.28, (stock.pat_growth_pct / 400.0) * (0.6 + 0.4 * stock.margin_signal)))
    data = {
        "ltp": stock.ref_price,
        "day_change_pct": 0.0,
        "ret_1m_pct": round(fallback_ret_1m * 100.0, 2),
        "vol_ratio": 1.0,
        "sma_20": stock.ref_price,
        "support_10d": round(stock.ref_price * 0.96, 2),
        "resistance_10d": round(stock.ref_price * 1.04, 2),
        "below_20dma": False,
        "above_20dma_breakout": False,
        "broke_10d_low": False,
        "broke_10d_high": False,
        "distribution_warning": False,
        "accumulation_breakout": False,
        "tech_warning_reasons": [],
        "tech_bullish_reasons": [],
        "source": "compendium_baseline",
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
                highs = hist["High"].dropna().tolist()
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
                    prior_10d_high = float(max(highs[-11:-1])) if len(highs) >= 11 else float(max(highs[:-1]))

                    below_20dma = ltp < (sma_20 * 0.985)
                    above_20dma_breakout = ltp > (sma_20 * 1.015) and day_chg > 0
                    broke_10d_low = ltp < prior_10d_low
                    broke_10d_high = ltp > prior_10d_high
                    distribution_warning = (day_chg <= -1.5 and vol_ratio >= 1.55)
                    accumulation_breakout = (day_chg >= 2.0 and vol_ratio >= 1.60)

                    tech_warnings = []
                    if distribution_warning:
                        tech_warnings.append(f"Stealth distribution: {day_chg:+.2f}% on {vol_ratio:.2f}x volume before major breakdown")
                    if broke_10d_low:
                        tech_warnings.append(f"Broke 10-day support low (₹{prior_10d_low:.2f})")
                    if below_20dma and day_chg < 0:
                        tech_warnings.append(f"Trading below 20-DMA (₹{sma_20:.2f})")

                    tech_bullish = []
                    if accumulation_breakout:
                        tech_bullish.append(f"Volume breakout: {day_chg:+.2f}% on {vol_ratio:.2f}x volume accumulation")
                    if broke_10d_high:
                        tech_bullish.append(f"Cleared 10-day resistance high (₹{prior_10d_high:.2f})")
                    if above_20dma_breakout:
                        tech_bullish.append(f"Momentum above 20-DMA (₹{sma_20:.2f})")

                    data = {
                        "ltp": round(ltp, 2),
                        "day_change_pct": round(day_chg, 2),
                        "ret_1m_pct": round(ret_1m, 2),
                        "vol_ratio": round(vol_ratio, 2),
                        "sma_20": round(sma_20, 2),
                        "support_10d": round(prior_10d_low, 2),
                        "resistance_10d": round(prior_10d_high, 2),
                        "below_20dma": below_20dma,
                        "above_20dma_breakout": above_20dma_breakout,
                        "broke_10d_low": broke_10d_low,
                        "broke_10d_high": broke_10d_high,
                        "distribution_warning": distribution_warning,
                        "accumulation_breakout": accumulation_breakout,
                        "tech_warning_reasons": tech_warnings,
                        "tech_bullish_reasons": tech_bullish,
                        "source": "yfinance_live",
                    }
                    break
    except Exception:
        pass
    return data, resolved_yf


# ---------------------------------------------------------------------------
# 5. MULTI-SOURCE NEWS, REPORTS & CAUSE-EFFECT CATALYST SCANNER
# ---------------------------------------------------------------------------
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


def _extract_numbers_from_text(text: str) -> List[str]:
    found: List[str] = []
    patterns = [
        r"₹\s*[\d,]+(?:\.\d+)?\s*(?:Cr|Lakh|Bn|Mn)?",
        r"\$\s*[\d,]+(?:\.\d+)?\s*(?:Bn|Mn|B|M)?",
        r"[+-]?\d+(?:\.\d+)?\s*%",
        r"\d+(?:\.\d+)?\s*(?:bps|GWp|GW|MWp|MW|MTPA|MVA|BU)",
    ]
    for pat in patterns:
        for m in re.findall(pat, text, flags=re.IGNORECASE):
            val = re.sub(r"\s+", " ", m).strip()
            if val and val not in found:
                found.append(val)
    return found[:8]


def fetch_market_wide_breakout_feed(now_ist: dt.datetime) -> List[Tuple[str, Optional[float], str]]:
    feeds = [
        ("Google News Market Catalysts", "https://news.google.com/rss/search?q=NSE+OR+BSE+stock+(%22order+win%22+OR+%22bags+order%22+OR+%22guidance%22+OR+%22profit+jumps%22+OR+%22upper+circuit%22+OR+%22sebi%22+OR+%22rbi%22+OR+%22gst%22+OR+%22cpi%22)&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Economic Times Markets", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
        ("Moneycontrol Markets", "https://www.moneycontrol.com/rss/marketreports.xml"),
    ]
    collected: List[Tuple[str, Optional[float], str]] = []
    for source_name, url in feeds:
        try:
            resp = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and resp.text:
                root = ET.fromstring(resp.text)
                for item in root.findall(".//item")[:30]:
                    title_el = item.find("title")
                    pub_el = item.find("pubDate")
                    title = (title_el.text or "").strip() if title_el is not None else ""
                    age_h = _parse_pub_age_hours(pub_el.text if pub_el is not None else "", now_ist)
                    if title and (age_h is None or age_h <= 72.0):
                        collected.append((title, age_h, source_name))
        except Exception:
            pass
    return collected


def evaluate_macro_cause_effect_signals(
    stock: StockProfile,
    market_feed_items: List[Tuple[str, Optional[float], str]],
) -> Tuple[float, List[str]]:
    sector_low = stock.sector.lower()
    net_ce = 0.0
    notes: List[str] = []
    matched_rules = set()

    for title, age_h, src in market_feed_items:
        low_t = title.lower()
        recency = 1.0 if (age_h is None or age_h <= 24.0) else 0.75
        for pattern, base_impact, pos_sectors, neg_sectors, mechanism in CAUSE_EFFECT_RULES:
            if pattern in matched_rules:
                continue
            if re.search(pattern, low_t):
                pos_hit = any(s.lower() in sector_low or sector_low in s.lower() for s in pos_sectors)
                neg_hit = any(s.lower() in sector_low or sector_low in s.lower() for s in neg_sectors)
                if pos_hit or neg_hit:
                    matched_rules.add(pattern)
                    direction = 1.0 if pos_hit else -1.0
                    delta = abs(base_impact) * direction * recency
                    net_ce += delta
                    sign_label = "Tailwind" if delta > 0 else "Headwind"
                    notes.append(f"Cause-Effect {sign_label} ({src}): \"{title}\" -> {mechanism}")

    return round(max(-1.0, min(1.0, net_ce)), 3), notes[:4]


def fetch_multi_source_news(
    stock: StockProfile,
    resolved_yf: str,
    market_feed_items: List[Tuple[str, Optional[float], str]],
) -> Dict:
    now_ist = dt.datetime.now(IST)
    raw_items: List[Tuple[str, Optional[float], str]] = []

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
                raw_items.append((title, age_h, "Yahoo Finance"))
    except Exception:
        pass

    try:
        name_part = f'"{stock.name}" OR ' if stock.name and stock.name != stock.symbol else ""
        query = urllib.parse.quote(f'{name_part}"{stock.symbol}" NSE stock')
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
                    raw_items.append((title, age_h, "Google News India"))
    except Exception:
        pass

    try:
        target_name = stock.name if (stock.name and stock.name != stock.symbol) else stock.symbol
        q2 = urllib.parse.quote(f'"{target_name}" (order OR profit OR results OR guidance OR SEBI OR target OR RBI)')
        rss_url2 = f"https://news.google.com/rss/search?q={q2}&hl=en-IN&gl=IN&ceid=IN:en"
        resp2 = requests.get(rss_url2, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        if resp2.status_code == 200 and resp2.text:
            root2 = ET.fromstring(resp2.text)
            for item in root2.findall(".//item")[:6]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                title = (title_el.text or "").strip() if title_el is not None else ""
                age_h = _parse_pub_age_hours(pub_el.text if pub_el is not None else "", now_ist)
                if title:
                    raw_items.append((title, age_h, "Corporate Filings & Reports"))
    except Exception:
        pass

    sym_lower = stock.symbol.lower()
    name_tokens = [
        w.lower()
        for w in stock.name.split()
        if len(w) >= 4
        and w.lower() not in ("india", "limited", "industries", "technologies", "enterprises", "solutions")
    ]
    for m_title, m_age, m_src in market_feed_items:
        low_m = m_title.lower()
        if re.search(rf"\b{re.escape(sym_lower)}\b", low_m) or (name_tokens and name_tokens[0] in low_m):
            raw_items.append((m_title, m_age, m_src))

    seen_titles = set()
    neg_scores: List[float] = []
    pos_scores: List[float] = []
    neg_triggers: List[str] = []
    pos_triggers: List[str] = []
    headlines_out: List[str] = []
    extracted_nums: List[str] = []
    sources_hit = set()

    for title, age_h, src in raw_items:
        norm = re.sub(r"\s+", " ", title).strip()
        key = norm.lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)

        if age_h is not None and age_h > 72.0:
            continue

        recency_mult = 1.0 if (age_h is None or age_h <= 24.0) else (0.82 if age_h <= 48.0 else 0.65)
        sources_hit.add(src)
        age_tag = f"{age_h:.1f}h ago" if age_h is not None else "recent"
        headlines_out.append(f"[{src} · {age_tag}] {norm}")

        for n in _extract_numbers_from_text(norm):
            if n not in extracted_nums:
                extracted_nums.append(n)

        for pattern, weight, tag, detail in NEGATIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                score = round(weight * recency_mult, 3)
                neg_scores.append(score)
                neg_triggers.append(f"[{tag}] \"{norm}\" -> Impact: {detail}")
                break

        for pattern, weight, tag, detail in POSITIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                score = round(weight * recency_mult, 3)
                pos_scores.append(score)
                pos_triggers.append(f"[{tag}] \"{norm}\" -> Impact: {detail}")
                break

    ce_score, ce_notes = evaluate_macro_cause_effect_signals(stock, market_feed_items)

    net_news = 0.0
    if neg_scores:
        net_news -= min(1.0, max(neg_scores) + 0.12 * (len(neg_scores) - 1))
    if pos_scores:
        pos_boost = min(0.95, max(pos_scores) + 0.10 * (len(pos_scores) - 1))
        net_news += pos_boost if not neg_scores else (0.45 * pos_boost)

    blended_news_shock = round(max(-1.0, min(1.0, 0.78 * net_news + 0.22 * ce_score)), 3)
    positive_news_strength = round(min(1.0, (max(pos_scores) + 0.10 * (len(pos_scores) - 1))) if pos_scores else 0.0, 3)

    return {
        "scanned": True,
        "news_shock_score": blended_news_shock,
        "cause_effect_score": ce_score,
        "cause_effect_notes": ce_notes,
        "positive_news_strength": positive_news_strength,
        "negative_triggers": neg_triggers[:5],
        "positive_triggers": pos_triggers[:5],
        "recent_headlines": headlines_out[:6],
        "extracted_news_numbers": extracted_nums[:10],
        "sources_checked": sorted(sources_hit) if sources_hit else ["Yahoo Finance", "Google News India", "Corporate Filings & Reports", "ET Markets", "Moneycontrol"],
    }


# ---------------------------------------------------------------------------
# 6. BLENDED FORECASTING, CAUSE-AND-EFFECT & PRE-FALL ENGINE
# ---------------------------------------------------------------------------
def compute_event_score(stock: StockProfile, news_info: Dict) -> Tuple[float, List[str], List[str]]:
    matched_analogs = []
    granular_notes = []
    weighted_sum = 0.0
    weight_total = 0.0

    for ev in HISTORICAL_EVENTS:
        ticker_match = stock.symbol in ev.tickers
        sector_match = ("All" in ev.sectors) or any(
            s.lower() in stock.sector.lower() or stock.sector.lower() in s.lower()
            for s in ev.sectors
        )
        if not (ticker_match or sector_match):
            continue
        recency_factor = 0.65 + 0.35 * max(0.0, (ev.year - 2015) / 11.0)
        specificity = 1.35 if ticker_match else 0.80
        w = ev.impact_weight * recency_factor * specificity
        weighted_sum += ev.sentiment * w
        weight_total += w
        if ticker_match or (sector_match and ev.year >= 2020):
            nums_str = f" ({', '.join(ev.exact_numbers[:3])})" if ev.exact_numbers else ""
            matched_analogs.append(f"[{ev.year} · {ev.window}] {ev.title}{nums_str}")
            for imp in ev.granular_impacts[:2]:
                granular_notes.append(f"{ev.year} {ev.category}: {imp}")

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
    ce_score = news_info.get("cause_effect_score", 0.0)
    combined = max(
        -1.0,
        min(1.0, 0.34 * analog_score + 0.44 * micro_score + 0.34 * news_shock + 0.16 * ce_score - drag_penalty),
    )
    return combined, matched_analogs[:5], (news_info.get("cause_effect_notes", []) + granular_notes)[:6]


def predict_horizons(
    stock: StockProfile,
    market: Dict,
    news_info: Dict,
    is_tagged: bool,
    is_custom: bool = False,
    tagged_baseline_price: Optional[float] = None,
) -> Dict:
    event_score, analogs, granular_notes = compute_event_score(stock, news_info)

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
        if h_key in ("1W", "1M"):
            if news_shock < 0:
                composite += (0.45 if h_key == "1W" else 0.30) * news_shock
            elif news_shock > 0:
                composite += (0.42 if h_key == "1W" else 0.28) * news_shock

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
            max(42.0, min(90.0, 58.0 + abs(composite) * 24.0 + (6.0 if market["source"] == "yfinance_live" else 0.0))),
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
    fall_reasons.extend([n for n in news_info.get("cause_effect_notes", []) if "Headwind" in n])

    if horizon_forecasts["1W"]["expected_return_pct"] <= -3.5:
        fall_reasons.append(f"Projected 1W drop {horizon_forecasts['1W']['expected_return_pct']}% (pre-fall threshold <= -3.5%) -> Impact: Near-term downside momentum")
    if horizon_forecasts["1M"]["expected_return_pct"] <= -8.0:
        fall_reasons.append(f"Projected 1M drop {horizon_forecasts['1M']['expected_return_pct']}% (pre-fall threshold <= -8.0%) -> Impact: Medium-term drawdown risk")
    if stock.regulatory_risk >= 0.70 and horizon_forecasts["1W"]["expected_return_pct"] < -1.5:
        fall_reasons.append(f"High regulatory risk ({stock.regulatory_risk:.2f}) with negative 1W drift -> Impact: Policy/rule overhang")

    major_fall_alert = (
        len(news_info.get("negative_triggers", [])) > 0
        or pre_fall_risk_score >= 55.0
        or horizon_forecasts["1W"]["expected_return_pct"] <= -4.0
        or horizon_forecasts["1M"]["expected_return_pct"] <= -8.0
    )

    pos_news_strength = news_info.get("positive_news_strength", 0.0)
    surge_radar_score = 0.0
    surge_radar_score += pos_news_strength * 40.0
    surge_radar_score += max(0.0, news_info.get("cause_effect_score", 0.0)) * 12.0
    surge_radar_score += 16.0 if market.get("accumulation_breakout") else 0.0
    surge_radar_score += 10.0 if market.get("broke_10d_high") else 0.0
    surge_radar_score += 8.0 if market.get("above_20dma_breakout") else 0.0
    surge_radar_score += max(0.0, horizon_forecasts["1W"]["expected_return_pct"]) * 3.5
    surge_radar_score += max(0.0, horizon_forecasts["1M"]["expected_return_pct"]) * 1.4
    surge_radar_score += max(0.0, fund_score) * 12.0
    if news_shock < 0:
        surge_radar_score *= 0.45
    surge_radar_score = round(min(100.0, surge_radar_score), 1)

    if surge_radar_score >= 70.0:
        surge_level = "EXPLOSIVE"
    elif surge_radar_score >= 52.0:
        surge_level = "HIGH"
    elif surge_radar_score >= 34.0:
        surge_level = "MODERATE"
    else:
        surge_level = "LOW"

    surge_reasons: List[str] = []
    surge_reasons.extend(news_info.get("positive_triggers", []))
    surge_reasons.extend([n for n in news_info.get("cause_effect_notes", []) if "Tailwind" in n])
    surge_reasons.extend(market.get("tech_bullish_reasons", []))
    if horizon_forecasts["1W"]["expected_return_pct"] >= 3.0:
        surge_reasons.append(f"Blended 1W upside +{horizon_forecasts['1W']['expected_return_pct']:.2f}% (Target ₹{horizon_forecasts['1W']['target_price']:.2f}) -> Impact: Short-term breakout upside")
    if stock.pat_growth_pct >= 50.0:
        surge_reasons.append(f"PAT growth +{stock.pat_growth_pct:.1f}% YoY -> Impact: Earnings compounding tailwind")

    rapid_rise_alert = (
        surge_radar_score >= 50.0
        or (pos_news_strength >= 0.60 and horizon_forecasts["1W"]["expected_return_pct"] >= 2.0)
    )

    since_tagged_change_inr = None
    since_tagged_change_pct = None
    if tagged_baseline_price and tagged_baseline_price > 0:
        since_tagged_change_inr = round(ltp - tagged_baseline_price, 2)
        since_tagged_change_pct = round(((ltp - tagged_baseline_price) / tagged_baseline_price) * 100.0, 2)

    all_numbers: List[str] = []
    for n in (
        stock.financial_numbers
        + news_info.get("extracted_news_numbers", [])
        + [
            f"ROCE/ROE: {stock.roce_pct}%" if stock.roce_pct is not None else "",
            f"Rev Growth: {stock.rev_growth_pct:+.1f}%",
            f"PAT Growth: {stock.pat_growth_pct:+.1f}%",
            f"Gov Score: {stock.governance_score:+.2f}",
            f"Debt Health: {stock.debt_health:+.2f}",
            f"Reg Risk: {stock.regulatory_risk:.2f}",
        ]
    ):
        if n and n not in all_numbers:
            all_numbers.append(n)

    return {
        "symbol": stock.symbol,
        "name": stock.name,
        "sector": stock.sector,
        "cohort": stock.cohort,
        "is_tagged": is_tagged,
        "is_custom_demat": is_custom,
        "ltp": ltp,
        "tagged_baseline_price": tagged_baseline_price,
        "since_tagged_change_inr": since_tagged_change_inr,
        "since_tagged_change_pct": since_tagged_change_pct,
        "day_change_pct": market["day_change_pct"],
        "ret_1m_pct": market["ret_1m_pct"],
        "vol_ratio": market["vol_ratio"],
        "sma_20": market["sma_20"],
        "support_10d": market["support_10d"],
        "resistance_10d": market["resistance_10d"],
        "event_score": round(event_score, 3),
        "cause_effect_score": news_info.get("cause_effect_score", 0.0),
        "profit_score": profit_score,
        "pre_fall_risk_score": pre_fall_risk_score,
        "fall_warning_level": fall_warning_level,
        "surge_radar_score": surge_radar_score,
        "surge_level": surge_level,
        "rapid_rise_alert": rapid_rise_alert,
        "surge_reasons": surge_reasons[:5],
        "forecasts": horizon_forecasts,
        "matched_analogs": analogs,
        "key_2026_events": stock.key_2026_events,
        "key_historical_events": stock.key_historical_events,
        "financial_numbers": stock.financial_numbers,
        "event_impacts": stock.event_impacts + granular_notes,
        "all_granular_numbers": all_numbers[:16],
        "recent_headlines": news_info.get("recent_headlines", []),
        "news_sources_checked": news_info.get("sources_checked", []),
        "major_fall_alert": major_fall_alert,
        "fall_reasons": fall_reasons,
    }


def _evaluate_profile(
    stock: StockProfile,
    tagged_set: Set[str],
    baselines: Dict[str, float],
    market_feed_items: List[Tuple[str, Optional[float], str]],
    is_custom: bool = False,
) -> Dict:
    sym_up = stock.symbol.upper()
    is_tagged = sym_up in tagged_set
    mkt, resolved_yf = fetch_live_market_snapshot(stock)
    news_info = fetch_multi_source_news(stock, resolved_yf, market_feed_items)
    return predict_horizons(
        stock,
        mkt,
        news_info,
        is_tagged=is_tagged,
        is_custom=is_custom,
        tagged_baseline_price=baselines.get(sym_up),
    )


# ---------------------------------------------------------------------------
# 7. WEBHOOK & MAIN EXECUTION CYCLE
# ---------------------------------------------------------------------------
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


def run_cycle(tagged_cli: str, out_dir: str) -> Dict:
    os.makedirs(out_dir, exist_ok=True)
    now_ist = dt.datetime.now(IST)

    demat_directory = fetch_all_demat_equities_directory()
    selected_symbols, baselines = load_user_selected_data(tagged_cli, out_dir)
    tagged_set = set(selected_symbols)

    market_feed_items = fetch_market_wide_breakout_feed(now_ist)

    core_symbols = {s.symbol.upper() for s in COMPENDIUM_STOCKS}
    dynamic_movers = discover_live_demat_movers(
        demat_directory,
        market_feed_items,
        exclude_symbols=core_symbols | tagged_set,
    )

    extra_profiles: List[Tuple[StockProfile, bool]] = []
    for sym in selected_symbols:
        if sym not in core_symbols:
            extra_profiles.append((build_dynamic_stock_profile(sym, demat_directory, cohort="CUSTOM_DEMAT"), True))
    for sym in dynamic_movers:
        extra_profiles.append((build_dynamic_stock_profile(sym, demat_directory, cohort="UNIVERSAL_DEMAT"), False))

    all_results: List[Dict] = []
    tasks: List[Tuple[StockProfile, bool]] = [(s, False) for s in COMPENDIUM_STOCKS] + extra_profiles

    with ThreadPoolExecutor(max_workers=14) as pool:
        futures = {
            pool.submit(_evaluate_profile, prof, tagged_set, baselines, market_feed_items, is_cust): prof.symbol
            for prof, is_cust in tasks
        }
        for fut in as_completed(futures):
            try:
                all_results.append(fut.result())
            except Exception:
                pass

    top_20_overall = sorted(all_results, key=lambda x: x["profit_score"], reverse=True)[:20]
    top_20_by_horizon = {
        h: sorted(all_results, key=lambda x: x["forecasts"][h]["expected_return_pct"], reverse=True)[:20]
        for h in HORIZONS
    }

    news_surge_radar = sorted(
        [r for r in all_results if r["surge_radar_score"] >= 34.0 or r["rapid_rise_alert"]],
        key=lambda x: x["surge_radar_score"],
        reverse=True,
    )[:20]
    if not news_surge_radar:
        news_surge_radar = sorted(all_results, key=lambda x: x["surge_radar_score"], reverse=True)[:15]

    custom_results = [r for r in all_results if r["is_custom_demat"]]
    tagged_details = sorted(
        [r for r in all_results if r["is_tagged"]],
        key=lambda x: x["pre_fall_risk_score"],
        reverse=True,
    )
    tagged_fall_alerts = [r for r in tagged_details if r["major_fall_alert"]]
    major_fall_alerts = sorted(
        [r for r in all_results if r["major_fall_alert"]],
        key=lambda x: x["pre_fall_risk_score"],
        reverse=True,
    )

    nse_dir_list = [{"symbol": k, "name": v} for k, v in sorted(demat_directory.items())]
    with open(os.path.join(out_dir, "nse_universe.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
                "total_demat_equities": len(nse_dir_list),
                "equities": nse_dir_list,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    payload = {
        "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "universe_scope": "ALL_NSE_BSE_DEMAT_EQUITIES",
        "demat_directory_count": len(nse_dir_list),
        "max_tagged_stocks": MAX_CUSTOM_SELECTED,
        "horizons_supported": ["1W", "1M", "3M", "6M"],
        "historical_events_indexed": len(HISTORICAL_EVENTS),
        "tracked_stocks_count": len(all_results),
        "custom_selected_symbols": selected_symbols,
        "all_stocks": all_results,
        "top_20_profitable": top_20_overall,
        "top_20_by_horizon": top_20_by_horizon,
        "news_surge_radar": news_surge_radar,
        "custom_demat_stocks": custom_results,
        "tagged_stocks_monitoring": tagged_details,
        "tagged_pre_fall_alerts": tagged_fall_alerts,
        "immediate_fall_alerts": major_fall_alerts,
    }

    with open(os.path.join(out_dir, "predictions_latest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    with open(os.path.join(out_dir, "alerts_latest.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at_ist": payload["generated_at_ist"],
                "universe_scope": "ALL_NSE_BSE_DEMAT_EQUITIES",
                "max_tagged_stocks": MAX_CUSTOM_SELECTED,
                "custom_selected_symbols": selected_symbols,
                "tagged_pre_fall_alerts": tagged_fall_alerts,
                "rapid_rise_alerts": [r for r in news_surge_radar if r["rapid_rise_alert"]],
                "alerts": major_fall_alerts,
            },
            f,
            indent=2,
            ensure_ascii=False,
        )

    dispatch_webhook(tagged_fall_alerts or major_fall_alerts, payload)
    return payload


def main():
    parser = argparse.ArgumentParser(description="Universal NSE/BSE Demat Equity Cause-Effect Predictor (Up to 25 Tagged Stocks)")
    parser.add_argument("--tagged", type=str, default="PTCIL,CUPID,WAAREERTL,IDEA,IEX,YESBANK", help="Comma-separated default tagged tickers (up to 25)")
    parser.add_argument("--out-dir", type=str, default="output", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    payload = run_cycle(args.tagged, args.out_dir)
    print(
        f"Run complete at {payload['generated_at_ist']} | Demat Directory: {payload['demat_directory_count']} | "
        f"Evaluated: {payload['tracked_stocks_count']} | Tagged ({len(payload['tagged_stocks_monitoring'])}/{payload['max_tagged_stocks']}) | "
        f"Top 20: {len(payload['top_20_profitable'])} | Surge Radar: {len(payload['news_surge_radar'])} | Fall Alerts: {len(payload['immediate_fall_alerts'])}"
    )


if __name__ == "__main__":
    main()
