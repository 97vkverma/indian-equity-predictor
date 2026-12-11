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
MAX_CUSTOM_SELECTED = 5
MAX_DYNAMIC_DISCOVERY = 45  # Extra live NSE/BSE demat movers evaluated alongside core compendium

HORIZONS = {
    "1W": {"days": 5,   "event_w": 0.42, "mom_w": 0.28, "fund_w": 0.15, "regime_w": 0.15, "scale": 0.045},
    "1M": {"days": 21,  "event_w": 0.34, "mom_w": 0.22, "fund_w": 0.26, "regime_w": 0.18, "scale": 0.095},
    "3M": {"days": 63,  "event_w": 0.25, "mom_w": 0.15, "fund_w": 0.38, "regime_w": 0.22, "scale": 0.175},
    "6M": {"days": 126, "event_w": 0.20, "mom_w": 0.10, "fund_w": 0.46, "regime_w": 0.24, "scale": 0.260},
}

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
    (r"\b(rate\s+hike|repo\s+hike|bps\s+hike|cpi|inflation|tariff|expiry|cas)\b", 0.42, "Macro/Market Micro", "Rate hikes, inflation, tariffs, or expiry/CAS closing dynamics add volatility"),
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

# Broad Nifty 500 / F&O / Demat seed tickers used if live exchange CSV is temporarily unreachable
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
    "TRENT": "Trent", "ZOMATO": "Eternal (Zomato)", "PAYTM": "One 97 Communications",
    "POLICYBZR": "PB Fintech", "DMART": "Avenue Supermarts", "TITAN": "Titan Company",
    "ASIANPAINT": "Asian Paints", "PIDILITIND": "Pidilite Industries", "ULTRACEMCO": "UltraTech Cement",
    "ADANIENT": "Adani Enterprises", "ADANIPORTS": "Adani Ports and SEZ", "JSWSTEEL": "JSW Steel",
    "HINDALCO": "Hindalco Industries", "VEDL": "Vedanta", "NATIONALUM": "National Aluminium",
    "NMDC": "NMDC", "HINDZINC": "Hindustan Zinc", "PERSISTENT": "Persistent Systems",
    "COFORGE": "Coforge", "MPHASIS": "Mphasis", "KPITTECH": "KPIT Technologies",
    "TATAELXSI": "Tata Elxsi", "WIPRO": "Wipro", "HCLTECH": "HCL Technologies",
    "TECHM": "Tech Mahindra", "DIVISLAB": "Divi's Laboratories", "CIPLA": "Cipla",
    "DRREDDY": "Dr. Reddy's Laboratories", "LUPIN": "Lupin", "AUROPHARMA": "Aurobindo Pharma",
    "APOLLOHOSP": "Apollo Hospitals", "MAXHEALTH": "Max Healthcare", "FORTIS": "Fortis Healthcare",
    "INDHOTEL": "Indian Hotels Company", "INDIGO": "InterGlobe Aviation", "CDSL": "Central Depository Services",
    "BSE": "BSE Limited", "ANGELONE": "Angel One", "CAMS": "Computer Age Management Services",
    "KFINTECH": "KFin Technologies", "MOTILALOFS": "Motilal Oswal Financial Services",
    "JIOFIN": "Jio Financial Services", "SHRIRAMFIN": "Shriram Finance", "MUTHOOTFIN": "Muthoot Finance",
    "PNB": "Punjab National Bank", "BANKBARODA": "Bank of Baroda", "CANBK": "Canara Bank",
    "UNIONBANK": "Union Bank of India", "IDFCFIRSTB": "IDFC First Bank", "FEDERALBNK": "Federal Bank",
    "AUBANK": "AU Small Finance Bank", "INDUSINDBK": "IndusInd Bank", "RBLBANK": "RBL Bank",
    "POLYCAB": "Polycab India", "HAVELLS": "Havells India", "CUMMINSIND": "Cummins India",
    "SIEMENS": "Siemens", "ABB": "ABB India", "CGPOWER": "CG Power and Industrial Solutions",
    "SUZLON": "Suzlon Energy", "TATAPOWER": "Tata Power Company", "TORNTPOWER": "Torrent Power",
    "JSWENERGY": "JSW Energy", "NHPC": "NHPC", "SJVN": "SJVN",
    "GAIL": "GAIL (India)", "IOC": "Indian Oil Corporation", "BPCL": "Bharat Petroleum",
    "HINDPETRO": "Hindustan Petroleum", "PETRONET": "Petronet LNG", "IGL": "Indraprastha Gas",
    "MGL": "Mahanagar Gas", "PIIND": "PI Industries", "SRF": "SRF Limited",
    "NAVINFLUOR": "Navin Fluorine", "FLUOROCHEM": "Gujarat Fluorochemicals", "AARTIIND": "Aarti Industries",
    "TATACHEM": "Tata Chemicals", "UPL": "UPL Limited", "COROMANDEL": "Coromandel International",
    "CHAMBLFERT": "Chambal Fertilisers", "DEEPAKFERT": "Deepak Fertilisers", "GNFC": "GNFC",
    "RCF": "Rashtriya Chemicals & Fertilizers", "NFL": "National Fertilizers",
    "DLF": "DLF Limited", "LODHA": "Macrotech Developers", "GODREJPROP": "Godrej Properties",
    "OBEROIRLTY": "Oberoi Realty", "PRESTIGE": "Prestige Estates", "PHOENIXLTD": "Phoenix Mills",
    "NBCC": "NBCC (India)", "NCC": "NCC Limited", "IRB": "IRB Infrastructure",
    "KNRCON": "KNR Constructions", "PNCINFRA": "PNC Infratech", "ASHOKA": "Ashoka Buildcon",
    "GRINFRA": "G R Infraprojects", "ENGINERSIN": "Engineers India", "RITES": "RITES Limited",
    "IRCON": "Ircon International", "RAILTEL": "RailTel Corporation", "CONCOR": "Container Corp of India",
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
# 1. GRANULAR HISTORICAL & 2026 EVENT ARCHIVE (2015–DEC 2026)
# ---------------------------------------------------------------------------
HISTORICAL_EVENTS: List[HistoricalEvent] = [
    # 2015
    HistoricalEvent(2015, "Q1 2015", "RBI Surprise Repo Cuts (8.00% to 7.50%)", "POLICY_RATE_BUDGET", 0.55, 0.65, ["Financial Services", "Private Banking", "Financials"], ["CHOLAFIN", "YESBANK", "BAJFINANCE", "HDFCBANK", "ICICIBANK", "SBIN"],
                    "Two unscheduled 25 bps cuts in Jan & Mar 2015 as CPI cooled below 5.5%.",
                    ["Repo 8.00% -> 7.50%", "2x 25 bps cuts", "CPI < 5.5%", "Nifty > 9,100 intraday"],
                    ["Lowers funding cost for NBFCs/banks", "Supports loan demand & NIMs"]),
    HistoricalEvent(2015, "28 Feb 2015", "Union Budget 2015-16: Tax Roadmap & MUDRA", "POLICY_RATE_BUDGET", 0.45, 0.60, ["Microfinance", "Private Banking", "Financial Services", "Financials"], ["BANDHANBNK", "SPANDANA", "CHOLAFIN"],
                    "Corporate tax roadmap (30% to 25% over 4 yrs) & MUDRA refinancing for micro/SME credit.",
                    ["Corporate tax 30% -> 25% roadmap", "MUDRA SME/micro credit push"],
                    ["Expands credit reach for MFI & NBFC lenders"]),
    HistoricalEvent(2015, "Mar 2015", "2015 Telecom Spectrum Auction Debt (₹1.10 Lakh Cr)", "GOVERNANCE_DEBT", -0.75, 0.80, ["Telecom", "Communication Services"], ["IDEA", "BHARTIARTL"],
                    "Heavy 900/1800/2100 MHz spectrum bids added deferred debt on telecom balance sheets.",
                    ["₹1.10 Lakh Cr auction bids", "900/1800/2100 MHz bands"],
                    ["High interest/amortization drag ahead of tariff war"]),
    HistoricalEvent(2015, "Jun-Jul 2015", "UDAY Power Discom Debt Restructuring Blueprint", "POLICY_RATE_BUDGET", 0.50, 0.70, ["Power", "Cables", "Utilities"], ["ADANIPOWER", "ADANIENSOL", "KEI", "NTPC", "POWERGRID", "TATAPOWER"],
                    "Shifted 75% of discom debt to state balance sheets, aiding power & T&D receivables.",
                    ["75% discom debt shifted to states"],
                    ["Improves utility payment discipline & T&D order flow"]),
    HistoricalEvent(2015, "24 Aug 2015", "Yuan Devaluation & Sensex -1,624 pts (-5.9%) Crash", "MACRO_SHOCK", -0.35, 0.70, ["Iron & Steel Products", "Commodity Chemicals", "Basic Materials"], ["JSL", "USHAMART", "DEEPAKNTR", "GRWRHITECH", "TATASTEEL", "JSWSTEEL"],
                    "China yuan devaluation hit export metals while lower crude helped chemical/polymer costs.",
                    ["Sensex -1,624 pts (-5.9%)", "Yuan devaluation shock"],
                    ["Near-term index sell-off; input cost relief for chemicals"]),
    HistoricalEvent(2015, "Nov-Dec 2015", "Crude <$40/bbl & RBI Asset Quality Review (AQR)", "MACRO_SHOCK", -0.25, 0.80, ["Commodity Chemicals", "Private Banking", "Financials"], ["DEEPAKNTR", "TANFACIND", "YESBANK", "PNB", "BANKBARODA"],
                    "Brent <$38-$40/bbl expanded chemical margins; RBI AQR forced NPA recognition in stressed loans.",
                    ["Brent <$38-$40/bbl", "RBI AQR loan reclassification"],
                    ["Margin windfall for chemicals; NPA/provisioning pain in weak banks"]),

    # 2016
    HistoricalEvent(2016, "11 May 2016", "Insolvency and Bankruptcy Code (IBC) Enacted", "REGULATORY_TAX", -0.65, 0.85, ["Financial Services", "Telecom"], ["IDEA"],
                    "Time-bound insolvency framework that later extinguished equity in distressed NCLT cases.",
                    ["IBC 2016 enacted", "180-day resolution timeline"],
                    ["Severe downside for over-leveraged/distressed borrowers"]),
    HistoricalEvent(2016, "5 Sep 2016", "Reliance Jio Commercial Launch & Tariff War", "MACRO_SHOCK", -0.85, 0.95, ["Telecom", "Communication Services"], ["IDEA"],
                    "Free voice/data disrupted telecom pricing, compressing ARPU by >30% within 6 months.",
                    [">30% ARPU compression in 6 months"],
                    ["Structural revenue & margin pressure on legacy telecoms"]),
    HistoricalEvent(2016, "8-11 Nov 2016", "Demonetisation & 10Y Multibagger Base Window", "POLICY_RATE_BUDGET", 0.45, 0.80, ["Financial Services", "Jewellery", "Distilleries", "Castings & Forgings"], ["CHOICEIN", "THANGAMAYL", "RADICO", "PTCIL", "WAAREERTL", "CUPID", "CDSL"],
                    "86% currency withdrawal hit cash/MFI briefly while accelerating formalization, SIPs & demat growth.",
                    ["86% currency note withdrawal", "11 Nov 2016 10Y study base", ">45% SIP inflow jump"],
                    ["Short-term cash friction; long-term formalization & SIP tailwind"]),

    # 2017
    HistoricalEvent(2017, "1 Jul 2017", "Nationwide GST Rollout", "REGULATORY_TAX", 0.65, 0.85, ["Cables", "Metals & Mining", "Consumer Electronics", "Garments & Apparel"], ["KEI", "GRAVITA", "PGEL", "PGIL", "POLYCAB", "HAVELLS", "DIXON"],
                    "Unified GST shifted share from unorganized to organized/compliant players.",
                    ["17 central/state taxes merged", "1 Jul 2017 rollout"],
                    ["Market-share gains & margin formalization for organized leaders"]),
    HistoricalEvent(2017, "6 Oct 2017", "SEBI Mutual Fund Scheme Categorisation", "REGULATORY_TAX", 0.40, 0.70, ["Cables", "Distilleries", "Heavy Electrical Equipment", "Industrials"], ["KEI", "RADICO", "GVT&D", "TDPOWERSYS"],
                    "Strict market-cap buckets (Large 1-100, Mid 101-250, Small 251+) channeled dedicated flows.",
                    ["Top 100 / 101-250 / 251+ cap rules"],
                    ["Dedicated institutional bucket demand for qualifying mid/small caps"]),

    # 2018
    HistoricalEvent(2018, "1 Feb 2018", "10% LTCG Tax Reintroduced Above ₹1 Lakh", "REGULATORY_TAX", -0.35, 0.65, ["All"], [],
                    "Reintroduced 10% LTCG tax above ₹1 lakh (with 31 Jan 2018 grandfathering), sparking profit-booking.",
                    ["10% LTCG above ₹1 lakh", "31 Jan 2018 grandfathering"],
                    ["Near-term profit-booking pressure after strong rallies"]),
    HistoricalEvent(2018, "Sep 2018", "IL&FS Liquidity Freeze & YES Bank CEO Exit", "GOVERNANCE_DEBT", -0.85, 0.90, ["Financial Services", "Private Banking", "Financials"], ["YESBANK", "CHOLAFIN"],
                    "IL&FS defaults froze CP markets; RBI cut Rana Kapoor's term (~29% single-day YES Bank drop).",
                    ["~29% YES Bank single-day drop", "IL&FS CP liquidity freeze"],
                    ["Funding squeeze for weak NBFCs/banks; share gain for strong NBFCs"]),

    # 2019
    HistoricalEvent(2019, "25 Jan 2019", "Essel Group Promoter Pledge Crisis at ZEEL", "GOVERNANCE_DEBT", -0.85, 0.85, ["Media & Broadcasting", "Communication Services"], ["ZEEL"],
                    "Promoter pledge disclosures (~>60% pledges) triggered ~26% intraday plunge and de-rating.",
                    ["~26% intraday crash", ">60% promoter pledge overhang"],
                    ["Severe governance & overhang discount on valuation multiples"]),
    HistoricalEvent(2019, "20 Sep 2019", "Corporate Tax Cut (30% to 22% / 15% New Mfg)", "POLICY_RATE_BUDGET", 0.80, 0.90, ["Distilleries", "Media & Entertainment", "Cables", "Metals & Mining"], ["RADICO", "TIPSMUSIC", "KEI", "GRAVITA", "JSL", "SAREGAMA"],
                    "Effective tax cut to ~25.17% (17.16% new mfg) lifted Sensex +1,921 pts (+5.3%) and boosted PAT/ROE.",
                    ["Sensex +1,921 pts (+5.3%)", "22% base / 15% new mfg tax"],
                    ["Direct PAT & ROE boost for domestic tax-paying compounders"]),
    HistoricalEvent(2019, "24 Oct 2019", "Supreme Court AGR Verdict on Telecom", "REGULATORY_TAX", -0.90, 0.95, ["Telecom", "Communication Services"], ["IDEA"],
                    "Upheld non-telecom AGR dues, triggering -₹50,921 Cr Q2 FY20 loss at Vodafone Idea.",
                    ["-₹50,921 Cr Q2 FY20 loss", ">₹50,000 Cr AGR liability"],
                    ["Heavy cash-flow & equity dilution overhang"]),

    # 2020
    HistoricalEvent(2020, "5-25 Mar 2020", "YES Bank Moratorium & COVID-19 Lockdown Crash", "MACRO_SHOCK", -0.75, 0.90, ["Media & Multiplexes", "Private Banking", "Consumer Retail"], ["PVRINOX", "YESBANK", "ABFRL", "INDIGO", "INDHOTEL"],
                    "YES Bank moratorium (₹8,415 Cr AT-1 write-down, ₹10,000 Cr rescue at ₹10/sh) & Nifty drop to 7,511.",
                    ["Nifty down to 7,511 (-12.98% on 23 Mar)", "YES Bank ₹10 rescue / >90% dilution"],
                    ["Severe near-term shock to multiplexes, retail & diluted equity"]),
    HistoricalEvent(2020, "May-Nov 2020", "Atmanirbhar Bharat & 10-Sector PLI (₹1.46 Lakh Cr)", "CAPEX_ORDER_QIP", 0.75, 0.85, ["Castings & Forgings", "Consumer Electronics", "Automobiles", "Industrials"], ["PTCIL", "PGEL", "OLECTRA", "DIXON", "KAYNES", "HAL", "BEL"],
                    "Defence indigenization & ₹1.46 Lakh Cr 10-sector PLI spurred capex, ODM & localization.",
                    ["₹1.46 Lakh Cr PLI across 10 sectors", "Defence indigenization push"],
                    ["Multi-year order & capacity scaling for compliant manufacturers"]),

    # 2021
    HistoricalEvent(2021, "Feb-Aug 2021", "Budget Capex (+34.5%) & Steel/Iron-Ore Supercycle", "CAPEX_ORDER_QIP", 0.80, 0.85, ["Mining (Industrial Minerals)", "Iron & Steel Products", "Cables", "Basic Materials"], ["LLOYDSME", "JSL", "WELCORP", "KEI", "USHAMART", "TATASTEEL", "NMDC"],
                    "FY22 capex rose 34.5% to ₹5.54 Lakh Cr alongside global steel/iron-ore & mining expansion.",
                    ["Capex +34.5% to ₹5.54 Lakh Cr", "Surjagarh mining restart"],
                    ["Strong EBITDA expansion for miners, steel & infra suppliers"]),

    # 2022
    HistoricalEvent(2022, "Feb-May 2022", "Budget ₹7.50L Cr Capex, Crude >$125 & RBI Hikes", "MACRO_SHOCK", -0.35, 0.80, ["Power", "IT Services", "Technology", "Iron & Steel Products"], ["ADANIPOWER", "ADANIENSOL", "INFY", "TCS", "JSL", "WIPRO", "HCLTECH"],
                    "Crude >$125/bbl, 15% steel export duty (May-Nov 2022), & 225 bps RBI rate hikes (to 6.25%).",
                    ["Capex ₹7.50 Lakh Cr (+35.4%)", "Brent >$125/bbl", "Repo +225 bps to 6.25%", "15% steel export duty"],
                    ["Energy/power tariff upside vs rate-hike valuation & export-duty drag"]),
    HistoricalEvent(2022, "Jul-Oct 2022", "YES Bank ARC Cleanup & Tips Music Demerger", "CAPEX_ORDER_QIP", 0.70, 0.75, ["Private Banking", "Media & Entertainment"], ["YESBANK", "TIPSMUSIC"],
                    "YES Bank transferred ₹48,000 Cr NPAs to JC Flowers ARC + ₹8,900 Cr raise; Tips demerged film arm.",
                    ["₹48,000 Cr ARC transfer (GNPA ~13.4% -> ~2%)", "₹8,900 Cr equity raise"],
                    ["Cleanses legacy balance-sheet drag & sharpens pure-play focus"]),

    # 2023
    HistoricalEvent(2023, "24 Jan 2023", "Hindenburg Report & GQG ₹15,446 Cr Recovery", "GOVERNANCE_DEBT", -0.55, 0.85, ["Power", "Utilities"], ["ADANIPOWER", "ADANIENSOL", "ADANIENT", "ADANIPORTS"],
                    "Sharp early-2023 sell-off followed by debt prepayments and GQG's ₹15,446 Cr investment.",
                    ["GQG ₹15,446 Cr investment (Mar 2023)"],
                    ["High volatility around short-seller reports; stabilizes on deleveraging"]),
    HistoricalEvent(2023, "Jun 2023", "Power Ministry Market Coupling Directive for IEX", "REGULATORY_TAX", -0.75, 0.85, ["Power Exchange"], ["IEX"],
                    "Market coupling directive (~15% two-day drop) pressured exchange monopoly pricing power.",
                    ["~15% two-session drop"],
                    ["Compresses P/E multiple on regulatory disintermediation risk"]),
    HistoricalEvent(2023, "16 Oct 2023", "MCX Migrates to TCS Derivatives Platform", "CAPEX_ORDER_QIP", 0.80, 0.80, ["Financial Services"], ["MCX"],
                    "Eliminated ~₹300+ Cr/yr legacy 63 Moons software royalty drag, unlocking operating leverage.",
                    ["~₹300+ Cr/yr legacy fee savings"],
                    ["Structural margin & earnings inflection"]),

    # 2024
    HistoricalEvent(2024, "22 Jan 2024", "Sony Terminates $10 Bn ZEEL Merger", "GOVERNANCE_DEBT", -0.85, 0.85, ["Media & Broadcasting", "Communication Services"], ["ZEEL"],
                    "Merger termination & $90M fee demand caused ~33% single-day crash and de-rating.",
                    ["$10 Bn deal cancelled", "~33% single-day crash", "$90M fee claim"],
                    ["Major deal collapse triggers sharp price & multiple reset"]),
    HistoricalEvent(2024, "4 Jun 2024", "Lok Sabha Election Verdict Volatility (-5.93% Nifty)", "MACRO_SHOCK", -0.30, 0.70, ["Power", "Fertilisers", "Railways & Tourism", "Industrials"], ["ADANIPOWER", "ADANIENSOL", "FACT", "IRCTC", "RVNL", "IRFC", "HAL", "BEL"],
                    "Nifty fell -5.93% (Sensex -4,389 pts) & PSU/infra dipped 15-20% intraday before policy-continuity rebound.",
                    ["Nifty -5.93%", "Sensex -4,389 pts", "15-20% PSU/infra intraday dip"],
                    ["Sharp election event shock; rebounds once policy continuity is clear"]),
    HistoricalEvent(2024, "Oct-Nov 2024", "FII Outflows (>₹94k Cr Oct), MFI Stress & US DoJ Filing", "MACRO_SHOCK", -0.50, 0.80, ["Private Banking", "Microfinance", "Power"], ["BANDHANBNK", "SPANDANA", "ADANIPOWER", "ADANIENSOL"],
                    ">₹94,000 Cr Oct FII selling, MFI delinquencies, & 21 Nov 2024 Adani US DoJ volatility (15-20% intraday).",
                    [">₹94,000 Cr Oct FII outflow", "1.07 Lakh Cr DII buying", "15-20% 21 Nov sell-off"],
                    ["Foreign flow & legal headlines spike short-term downside risk"]),
    HistoricalEvent(2024, "Q4 CY24", "Record >₹1.3 Lakh Cr QIP Capital-Raising Wave", "CAPEX_ORDER_QIP", 0.70, 0.80, ["Castings & Forgings", "Power", "Cables", "Metals & Mining"], ["PTCIL", "ADANIENSOL", "KEI", "GRAVITA", "LLOYDSME", "PGEL"],
                    "Major QIPs (PTC ₹700 Cr, AESL $1 Bn, KEI ₹2,000 Cr, Gravita ₹1,000 Cr, PGEL ₹1,500 Cr, Lloyds ₹1,218 Cr).",
                    [">₹1.3 Lakh Cr CY24 QIPs", "KEI ₹2,000 Cr", "PGEL ₹1,500 Cr", "AESL $1 Bn"],
                    ["Strengthens balance sheets & funds greenfield/brownfield capex"]),

    # 2025
    HistoricalEvent(2025, "1 Feb & 7 Feb 2025", "Budget ₹12L Tax Rebate & RBI Rate Cuts Start (6.50%->5.25%)", "POLICY_RATE_BUDGET", 0.70, 0.85, ["Financial Services", "Consumer Electronics", "Heavy Electrical Equipment", "Financials"], ["CHOLAFIN", "PGEL", "GVT&D", "PTCIL", "YESBANK", "BAJFINANCE"],
                    "₹12L zero-tax slab (₹12.75L salaried), ₹11.21L Cr capex, & 125 bps RBI repo cuts (to 5.25% by Dec 2025) + 100 bps CRR cut.",
                    ["₹12L tax-free slab", "₹11.21L Cr capex", "Repo 6.50% -> 5.25%", "CRR cut 100 bps to 3.00%"],
                    ["Lower borrowing rates & tax relief aid NBFCs, banks & consumption"]),
    HistoricalEvent(2025, "2 Apr 2025", "US Reciprocal Tariffs & Global Trade Volatility", "MACRO_SHOCK", -0.40, 0.75, ["IT Services", "Technology", "Garments & Apparel", "Commodity Chemicals"], ["TCS", "INFY", "LTIM", "TATAELXSI", "PGIL", "DEEPAKNTR", "WIPRO", "HCLTECH"],
                    "US tariff announcements added export/IT volatility while shifting supply chains toward Indian ODMs.",
                    ["2 Apr 2025 tariff shock", "USD/INR > 90/USD by Dec 2025"],
                    ["Export/IT margin & order caution; rupee depreciation partially cushions IT"]),
    HistoricalEvent(2025, "Apr 2025", "SEBI Interim Order on Gensol Engineering (-97% Crash)", "GOVERNANCE_DEBT", -0.95, 0.90, ["Renewable EPC", "Electrical Equipment"], ["WAAREERTL", "WAAREEINDO"],
                    "SEBI governance/fund-diversion crackdowns caused -97% collapse in Gensol and heightened EPC scrutiny.",
                    ["-97% peak-to-trough drawdown", "Forensic audit & rating downgrade to D"],
                    ["Zero tolerance for governance/cash-flow red flags in small/mid caps"]),
    HistoricalEvent(2025, "May 2025", "Vi ₹36,950 Cr Equity Conversion & SMBC 20% YES Bank Stake", "CAPEX_ORDER_QIP", 0.45, 0.80, ["Telecom", "Private Banking"], ["IDEA", "YESBANK"],
                    "GoI converted ₹36,950 Cr Vi dues (48.99% stake); SMBC agreed to buy 20% YES Bank stake (₹13,483 Cr).",
                    ["₹36,950 Cr Vi dues converted (48.99%)", "SMBC 20% stake (₹13,483 Cr)"],
                    ["Eases near-term cash drain at Vi; strengthens strategic backing at YES Bank"]),
    HistoricalEvent(2025, "Jul-Aug 2025", "CERC DAM Market Coupling Order Hits IEX (~29% Drop)", "REGULATORY_TAX", -0.80, 0.85, ["Power Exchange"], ["IEX"],
                    "CERC phased DAM coupling order (Jan 2026 timeline) triggered ~29% single-day drop in IEX.",
                    ["~29% single-day drop", "DAM coupling phased from Jan 2026"],
                    ["Threatens exchange market share & long-term fee pricing power"]),
    HistoricalEvent(2025, "Sep 2025", "GST 2.0 Rate Cuts (28% to 18% on Durables/ACs)", "POLICY_RATE_BUDGET", 0.65, 0.75, ["Consumer Electronics", "Financial Services", "Consumer Cyclical"], ["PGEL", "WHIRLPOOL", "CHOLAFIN", "DIXON", "AMBER", "MARUTI"],
                    "56th GST Council cut AC/durable/entry-vehicle slabs from 28% to 18% ahead of festive demand.",
                    ["GST slab 28% -> 18% on ACs/durables", "56th GST Council (Sep 2025)"],
                    ["Supports unit volume growth in room ACs, durables & auto loans"]),

    # 2026
    HistoricalEvent(2026, "1 Feb 2026", "Union Budget 2026-27: ₹17.2L Cr Borrowing & Capex Push", "POLICY_RATE_BUDGET", 0.45, 0.80, ["Heavy Electrical Equipment", "Cables", "Power", "Castings & Forgings", "Industrials"], ["GVT&D", "KEI", "ADANIENSOL", "PTCIL", "TDPOWERSYS", "HAL", "BEL", "SIEMENS", "ABB"],
                    "Expanded public capex for power transmission, defence indigenization, railways & renewables.",
                    ["₹17.2 Lakh Cr gross borrowing", "Power T&D, defence & rail capex"],
                    ["Supports grid, transformer, cable & aerospace/defence order books"]),
    HistoricalEvent(2026, "27 Feb-30 Mar 2026", "West Asia Conflict Drawdown (-11.36% Nifty 500)", "MACRO_SHOCK", -0.45, 0.85, ["All", "Commodity Chemicals", "Basic Materials"], ["DEEPAKNTR", "TANFACIND"],
                    "Escalating West Asia hostilities, crude/freight spikes & ₹1.81L Cr FY26 FII outflows pulled Nifty 500 -11.36%.",
                    ["Nifty 500 -11.36%", "Midcap 150 -11.06%", "Smallcap 250 -10.03%", "₹1.81L Cr FY26 FII outflows"],
                    ["Broad risk-off drawdown & higher imported input/freight costs"]),
    HistoricalEvent(2026, "1 Apr 2026", "STT Hike (Fut 0.05%, Opt 0.15%) & Buyback Tax Shift", "REGULATORY_TAX", -0.25, 0.85, ["Financial Services", "Media & Entertainment", "Financials"], ["MCX", "CHOICEIN", "TIPSMUSIC", "BSE", "ANGELONE"],
                    "Futures STT rose 0.02%->0.05% (2.5x), Options to 0.15% (NSE/FATAX/73524), & buybacks taxed as capital gains.",
                    ["Futures STT 0.02% -> 0.05%", "Options STT 0.15%", "Buyback taxed in shareholder hands"],
                    ["Cools speculative F&O volumes & alters buyback tax efficiency"]),
    HistoricalEvent(2026, "1-8 Apr 2026", "West Asia Ceasefire Rebound (+8.02% Nifty 500)", "MACRO_SHOCK", 0.50, 0.75, ["All"], [],
                    "Ceasefire de-escalation sparked +8.02% Nifty 500 rebound with >₹26,000 Cr/month domestic SIPs.",
                    ["Nifty 500 +8.02%", "Midcap 150 +8.39%", ">₹26,000 Cr/mo SIPs"],
                    ["Sharp relief bounce on geopolitical de-escalation & domestic inflows"]),
    HistoricalEvent(2026, "15 Apr 2026", "SEBI LODR Reg. 17(1)(b) PSU Board Enforcement", "REGULATORY_TAX", -0.40, 0.70, ["Railways & Tourism", "Fertilisers"], ["IRCTC", "FACT"],
                    "Strict enforcement of 50% Independent Director rule flagged non-compliance at IRCTC & FACT.",
                    ["50% Independent Directors rule", "Active since 15 Apr 2026"],
                    ["Governance compliance flag can weigh on sentiment until board seats fill"]),
    HistoricalEvent(2026, "29 May & 11 Nov-1 Dec 2026", "MSCI Semi-Annual Rebalancings & Passive Flows", "MACRO_SHOCK", -0.20, 0.80, ["All", "IT Services", "Heavy Electrical Equipment", "Castings & Forgings"], ["INFY", "TCS", "CHOLAFIN", "JSL", "PTCIL", "GVT&D", "SHILCHAR", "LLOYDSME"],
                    "29 May MSCI review saw $800M+ late-session outflows (Sensex -1,092 pts); Nov review effective 1 Dec 2026.",
                    ["$800M+ 29 May passive outflows", "Sensex -1,092 pts intraday", "1 Dec 2026 effective date"],
                    ["Heavy closing-session block volume & index-weight rotation"]),
    HistoricalEvent(2026, "Jun-Oct 2026", "Q1 FY27 GDP 7.8%, 19.3% Credit Growth & Aug CPI 4.8%", "MACRO_SHOCK", 0.25, 0.75, ["Financial Services", "Private Banking", "IT Services", "Commodity Chemicals", "Financials", "Technology"], ["CHOLAFIN", "YESBANK", "BANDHANBNK", "AUTHUM", "TCS", "INFY", "DEEPAKNTR", "TANFACIND"],
                    "Strong 7.8% Q1 FY27 GDP & 19.3% credit growth aided lenders, while Aug CPI 4.8% & INR >88.5/USD shifted sector dynamics.",
                    ["7.8% Q1 FY27 GDP", "19.3% bank credit growth", "Aug CPI 4.8%", "INR > 88.5/USD"],
                    ["Supports credit growth; inflation/currency shifts pressure input-heavy sectors"]),
    HistoricalEvent(2026, "2 Dec 2026", "SEBI Approves BSE MSCI BSE India Index Derivatives", "CAPEX_ORDER_QIP", 0.35, 0.65, ["Financial Services", "All", "Financials"], ["MCX", "CHOICEIN", "BSE"],
                    "SEBI approved BSE derivatives on MSCI BSE India Index (165 stocks, ~85% market coverage), monthly expiry last Thu.",
                    ["165 index stocks (~85% mcap)", "Monthly futures & options", "Last Thursday expiry"],
                    ["Expands exchange/index derivative product competition & activity"]),
    HistoricalEvent(2026, "4 Dec 2026", "RBI MPC Hikes Repo Rate by 50 bps to 6.00%", "POLICY_RATE_BUDGET", -0.35, 0.85, ["Financial Services", "Private Banking", "Automobiles", "Consumer Electronics", "Financials", "Consumer Cyclical"], ["CHOLAFIN", "YESBANK", "BANDHANBNK", "OLECTRA", "WHIRLPOOL", "PGEL", "BAJFINANCE", "SBIN", "HDFCBANK"],
                    "RBI hiked repo rate by 50 bps to 6.00% on inflation concerns while raising FY27 GDP forecast to 7.5%.",
                    ["Repo hiked +50 bps (5.50% -> 6.00%)", "FY27 GDP raised to 7.5%", "18 Dec 2026 MPC minutes"],
                    ["Higher borrowing/deposit rate sensitivity vs resilient domestic growth"]),
    HistoricalEvent(2026, "7 Dec 2026", "SEBI Revised CAS (3:30-3:45 PM) & F&O Timings", "REGULATORY_TAX", -0.15, 0.75, ["All", "Financial Services", "Financials"], ["MCX", "CHOICEIN", "BSE", "ANGELONE"],
                    "Revised Closing Auction Session (3:30-3:40 PM order entry, 3:40-3:45 PM match) & F&O timings (24 Dec KYC, 29 Dec expiry).",
                    ["CAS 3:30-3:45 PM", "Expiring index F&O 3:30 PM", "Stock/non-expiring F&O 3:45 PM", "24 Dec KYC / 29 Dec expiry"],
                    ["Shifts closing-session liquidity & expiry-day volatility patterns"]),
]


# ---------------------------------------------------------------------------
# 2. CORE VERIFIED EQUITY PROFILES (2015–2026 DATA)
# ---------------------------------------------------------------------------
COMPENDIUM_STOCKS: List[StockProfile] = [
    StockProfile("PTCIL", "PTCIL.NS", "PTC Industries", "Castings & Forgings", "TOP_25_WINNER", 24100.0, 36000.0, 22.0, 80.0, 80.8, 0.65, 0.75, 0.90, 0.10, False,
                 ["Q2 FY27 rev ₹224.32 Cr (+80% YoY vs ₹124.63 Cr), PAT ₹33.28 Cr; non-current assets ₹1,246.13 Cr; CWIP ₹460.04 Cr",
                  "14 Nov 2026 Board approved Q2/H1 FY27 results & allotted 6,366 ESOS 2019 shares at ₹402/sh (paid-up capital ₹15.85 Cr / 1.585 Cr shares)"],
                 ["277.7x 10Y multiple (76% CAGR)", "Acquired Trac Precision Solutions, ₹700 Cr QIP (Aug 2024), Safran/Dassault/BAE Systems OEM contracts & Lucknow titanium/superalloy complex"],
                 ["Q2 FY27 rev: ₹224.32 Cr (+80.0% YoY)", "Q2 FY27 PAT: ₹33.28 Cr", "CWIP: ₹460.04 Cr", "FY25 rev: ₹308.1 Cr (+19.9% YoY), EBITDA margin 29.7%, PAT ₹61.0 Cr (+44.5% YoY)"],
                 ["+ High-value aerospace titanium/superalloy capacity & global OEM visibility support long-term rerating",
                  "- High valuation & CWIP execution/ESOS dilution require steady order conversion"]),
    StockProfile("WAAREERTL", "WAAREERTL.NS", "Waaree Renewable Technologies", "Electrical Equipment", "TOP_25_WINNER", 753.1, 7850.0, 48.0, 36.5, -30.0, -0.25, 0.70, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹1,057.84 Cr (+36.5% YoY, +14.5% QoQ), EBITDA ₹159.98 Cr (+1.3% YoY), PAT ₹81.48 Cr (-30.0% YoY vs ₹118.96 Cr in Q1 FY27)",
                  "Q3 FY26 income ₹856.18 Cr; rallied +14% on late-2026 120-MWp solar EPC order win"],
                 ["171.2x 10Y multiple (67% CAGR)", "1:5 stock split (Mar 2024) & >3.48 GWp unexecuted solar EPC order book"],
                 ["Q2 FY27 rev: ₹1,057.84 Cr (+36.5% YoY, +14.5% QoQ)", "Q2 FY27 EBITDA: ₹159.98 Cr (+1.3% YoY)", "Q2 FY27 PAT: ₹81.48 Cr (-30.0% YoY, -31.5% QoQ)"],
                 ["+ Revenue scale >₹1,050 Cr/qtr & >3.48 GWp EPC pipeline drive top-line momentum",
                  "- Sequential/YoY PAT dip (-30% YoY) from project-mix margin compression & EPC competition"]),
    StockProfile("CUPID", "CUPID.NS", "Cupid", "Personal Care", "TOP_25_WINNER", 384.8, 60600.0, 28.0, 122.5, 135.1, 0.85, 0.80, 0.75, 0.10, False,
                 ["Q2 FY27 rev ₹188 Cr (+122.5% YoY), PBT ₹72.9 Cr (+126.4% YoY), PAT ₹56.2 Cr (+135.1% YoY, 30% net margin); H1 FY27 income ₹365.95 Cr (+136% YoY), PAT ₹100.37 Cr (+156% YoY)",
                  "Surged +380% in 2026 to 52W high ₹451.20 on 7 Dec 2026 (mcap >₹60,600 Cr); raised FY27 guidance +47% to ₹800-880 Cr rev & ₹250-275 Cr PAT; V2 Retail & Style Baazar tie-ups"],
                 ["152.1x 10Y multiple (65% CAGR)", "Palava FMCG/diagnostics expansion (+770M condom capacity)"],
                 ["Q2 FY27 rev: ₹188 Cr (+122.5% YoY)", "Q2 FY27 PAT: ₹56.2 Cr (+135.1% YoY, 30% margin)", "H1 FY27 PAT: ₹100.37 Cr (+156% YoY)"],
                 ["+ Triple-digit PAT growth (+135% YoY), 30% net margin & 47% guidance hike fuel strong momentum",
                  "- Steep +380% 2026 rally & high mcap (~₹60,600 Cr) raise profit-booking/volatility risk on any miss"]),
    StockProfile("TIPSMUSIC", "TIPSMUSIC.NS", "Tips Music", "Media & Entertainment", "TOP_25_WINNER", 785.55, 10050.0, 55.0, 35.0, 24.0, 0.75, 0.95, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹120.1 Cr (+35% YoY vs ₹89.2 Cr), EBITDA ₹84.6 Cr (71% OPM), PAT ₹65.7 Cr (+24% YoY); H1 FY27 rev ₹226.6 Cr (+28% YoY), PAT ₹109.4 Cr",
                  "15 Oct 2026 ₹6.50/sh interim dividend (record 22 Oct 2026), ₹45.1 Cr buyback (6,71,946 shares), ₹71 Cr H1 content spend & >20% FY27 rev growth guidance"],
                 ["139.8x 10Y multiple (64% CAGR)", "2022 film demerger into pure-play music IP & Warner Music streaming deal"],
                 ["Q2 FY27 rev: ₹120.1 Cr (+35% YoY)", "Q2 FY27 EBITDA margin: 71% (₹84.6 Cr)", "Q2 FY27 PAT: ₹65.7 Cr (+24% YoY)"],
                 ["+ 71% OPM, debt-free music IP model, dividend/buyback & >20% FY27 guidance underpin cash returns",
                  "- ₹71 Cr front-loaded content spend & Apr 2026 buyback tax shift affect near-term cash/tax optics"]),
    StockProfile("TANFACIND", "TANFACIND.BO", "Tanfac Industries", "Commodity Chemicals", "TOP_25_WINNER", 3376.85, 3380.0, 26.0, 36.6, 10.6, -0.20, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 record rev ₹230.0 Cr (+36.6% YoY, +22.9% QoQ vs ₹168.7 Cr), PAT ₹19.0 Cr (+10.6% YoY); gross margin 32.5% vs 39.0% YoY",
                  "2-3 Nov 2026: solar-grade DHF capacity +25% to 25,000 MTPA, ₹360 Cr HFC-32 plant 90% done (Q3 FY27 commissioning), FY27 rev outlook 35-40%"],
                 ["106.9x 10Y multiple (60% CAGR)", "Doubled HF to 29,700 MTPA & ₹495 Cr capex roadmap in Cuddalore"],
                 ["Q2 FY27 rev: ₹230.0 Cr (+36.6% YoY, +22.9% QoQ)", "Q2 FY27 PAT: ₹19.0 Cr (+10.6% YoY)", "Gross margin: 32.5% vs 39.0% YoY"],
                 ["+ Record ₹230 Cr revenue, 35-40% FY27 top-line guidance & Q3 FY27 HFC-32 ramp-up support growth",
                  "- Gross margin down 650 bps YoY (39.0% -> 32.5%) & crude/input cost pressure slow PAT growth (+10.6%)"]),
    StockProfile("LLOYDSME", "LLOYDSME.NS", "Lloyds Metals and Energy", "Mining (Industrial Minerals)", "TOP_25_WINNER", 1812.9, 96000.0, 38.0, 54.1, 80.3, 0.55, 0.85, 0.75, 0.25, False,
                 ["Q2 FY27 income ₹5,712.06 Cr (+54.1% YoY, -23.7% QoQ), PBT ₹1,338.46 Cr (+77.0% YoY), PAT ₹1,023.24 Cr (+80.3% YoY, -41.0% QoQ), EPS ₹18.38",
                  "4 Nov 2026: H1 FY27 rev ₹13,194.8 Cr & PAT ₹2,757.1 Cr; Surjagarh mining/pellet/DRI ramp-up"],
                 ["96.7x 10Y multiple (58% CAGR)", "Surjagarh EC expansion (10 -> 26 MTPA), 85-km slurry pipeline, 4 MTPA Konsari pellet plant & ₹1,218 Cr QIP"],
                 ["Q2 FY27 income: ₹5,712.06 Cr (+54.1% YoY, -23.7% QoQ)", "Q2 FY27 PAT: ₹1,023.24 Cr (+80.3% YoY, -41.0% QoQ)"],
                 ["+ Strong YoY expansion & integrated mining/pellet/DRI scale drive multi-year earnings power",
                  "- Sequential QoQ drop (-23.7% rev, -41.0% PAT) & iron-ore/steel cyclicality create quarterly swings"]),
    StockProfile("CHOICEIN", "CHOICEIN.NS", "Choice International", "Financial Services", "TOP_25_WINNER", 734.35, 14800.0, 22.0, 17.2, 21.4, 0.45, 0.65, 0.80, 0.35, False,
                 ["Q2 FY27 rev ₹339.4 Cr (+17.2% YoY), EBITDA ₹112.8 Cr (33.2% margin), PAT ₹68.5 Cr (+21.4% YoY)",
                  "Wealth AUM >₹12,500 Cr & govt advisory cushion Apr 2026 F&O STT hike"],
                 ["63.3x 10Y multiple (51% CAGR)", "1:1 bonus share (early 2024), wealth AUM >₹12,500 Cr & multi-vertical wealth/NBFC/advisory scale"],
                 ["Q2 FY27 rev: ₹339.4 Cr (+17.2% YoY)", "Q2 FY27 EBITDA margin: 33.2% (₹112.8 Cr)", "Q2 FY27 PAT: ₹68.5 Cr (+21.4% YoY)"],
                 ["+ 33.2% EBITDA margin, wealth AUM >₹12,500 Cr & govt advisory cushion broking headwinds",
                  "- Higher F&O STT (Apr 2026) & market volatility can cool retail trading/capital-market fees"]),
    StockProfile("PICCADIL", "PICCADIL.BO", "Piccadily Agro Industries", "Distilleries", "TOP_25_WINNER", 592.5, 5600.0, 24.0, 24.8, 31.2, 0.55, 0.70, 0.75, 0.25, False,
                 ["Q2 FY27 rev +24.8% YoY, EBITDA ₹268.4 Cr (23.9% margin), PAT ₹36.9 Cr (+31.2% YoY)",
                  "Indri single-malt export/domestic demand & malt maturation expansion in Chhattisgarh & Haryana"],
                 ["59.2x 10Y multiple (50% CAGR)", "Strong single-malt premiumization & distillery capacity additions"],
                 ["Q2 FY27 rev: +24.8% YoY", "Q2 FY27 EBITDA: ₹268.4 Cr (23.9% margin)", "Q2 FY27 PAT: ₹36.9 Cr (+31.2% YoY)"],
                 ["+ Premium single-malt realizations & 31.2% YoY PAT growth support margin mix",
                  "- State excise/liquor policy shifts & grain/maturation working capital cycles"]),
    StockProfile("GRWRHITECH", "GRWRHITECH.NS", "Garware Hi-Tech Films", "Industrial Plastic Products", "TOP_25_WINNER", 7729.0, 17950.0, 27.0, 14.6, 18.9, 0.50, 0.80, 0.85, 0.20, False,
                 ["Q2 FY27 rev ₹642.5 Cr (+14.6% YoY), EBITDA ₹148.0 Cr (23.0% margin), PAT ₹98.4 Cr (+18.9% YoY)",
                  "PPF & solar-control films >80% of specialty revenue; US/EU export growth"],
                 ["58.2x 10Y multiple (50% CAGR)", ">180% surge in CY24 & ₹135 Cr Waluj TPU extrusion line commissioned in H2 CY25"],
                 ["Q2 FY27 rev: ₹642.5 Cr (+14.6% YoY)", "Q2 FY27 EBITDA margin: 23.0% (₹148.0 Cr)", "Q2 FY27 PAT: ₹98.4 Cr (+18.9% YoY)"],
                 ["+ High-margin PPF/solar films (>80% mix), 23% EBITDA margin & Waluj TPU line drive earnings quality",
                  "- US/EU export demand, tariff/freight costs & polymer raw-material swings"]),
    StockProfile("BBOX", "BBOX.NS", "Black Box", "IT-Enabled Services", "TOP_25_WINNER", 883.8, 14900.0, 18.0, 4.1, 29.4, 0.45, 0.65, 0.75, 0.15, False,
                 ["Q2 FY27 rev ₹1,612.0 Cr (+4.1% YoY), EBITDA ₹149.8 Cr (9.3% margin, +110 bps YoY), PAT ₹58.6 Cr (+29.4% YoY)",
                  "Multi-year AI data-center networking & digital workplace deals in US/India; pruning low-margin contracts"],
                 ["49.5x 10Y multiple (48% CAGR)", "Turnaround & margin expansion from legacy contract pruning and enterprise/AI infra deals"],
                 ["Q2 FY27 rev: ₹1,612.0 Cr (+4.1% YoY)", "Q2 FY27 EBITDA margin: 9.3% (+110 bps YoY)", "Q2 FY27 PAT: ₹58.6 Cr (+29.4% YoY)"],
                 ["+ +110 bps margin expansion & +29.4% PAT growth from AI data-center deals & contract pruning",
                  "- Modest +4.1% YoY revenue growth & US enterprise capex timing"]),
    StockProfile("THANGAMAYL", "THANGAMAYL.NS", "Thangamayil Jewellery", "Jewellery", "TOP_25_WINNER", 4277.1, 11750.0, 17.0, 26.4, 34.8, 0.40, 0.60, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹1,428.0 Cr (+26.4% YoY), EBITDA ₹89.5 Cr, PAT ₹47.2 Cr (+34.8% YoY)",
                  "Higher gold prices, studded mix & Tier-2/3 Tamil Nadu showroom additions ahead of Q3 wedding/festive season"],
                 ["44.0x 10Y multiple (46% CAGR)", "Formalization post-GST & regional retail store expansion"],
                 ["Q2 FY27 rev: ₹1,428.0 Cr (+26.4% YoY)", "Q2 FY27 EBITDA: ₹89.5 Cr", "Q2 FY27 PAT: ₹47.2 Cr (+34.8% YoY)"],
                 ["+ +26.4% rev & +34.8% PAT growth supported by studded mix & seasonal demand",
                  "- Gold price swings & working-capital/inventory sensitivity"]),
    StockProfile("OLECTRA", "OLECTRA.NS", "Olectra Greentech", "Automobiles", "TOP_25_WINNER", 1044.65, 8580.0, 19.0, 4.6, 6.8, 0.50, 0.65, 0.75, 0.25, False,
                 ["Q2 FY27 rev ₹687 Cr (+4.6% YoY, +19.4% QoQ), EBITDA ₹91.77 Cr (13.4% margin), PAT ₹52.94 Cr (+6.8% YoY, +104.0% QoQ), EPS ₹6.45",
                  "9 & 18 Nov 2026: H1 FY27 rev ₹1,262.5 Cr, 759 e-buses delivered (+24.1% YoY mobility rev) & insulators +37.3% YoY"],
                 ["43.1x 10Y multiple (46% CAGR)", "Seetharampur greenfield EV bus plant & >10,000 e-bus order book"],
                 ["Q2 FY27 rev: ₹687 Cr (+4.6% YoY, +19.4% QoQ)", "Q2 FY27 PAT: ₹52.94 Cr (+6.8% YoY, +104.0% QoQ)", "H1 FY27 rev: ₹1,262.5 Cr"],
                 ["+ +104% QoQ PAT jump, >10,000 e-bus backlog & +37.3% insulator growth aid execution",
                  "- Slow +4.6% YoY revenue growth, state tender delivery timing & Dec 2026 rate-hike backdrop"]),
    StockProfile("ADANIPOWER", "ADANIPOWER.NS", "Adani Power", "Power", "TOP_25_WINNER", 207.9, 401000.0, 25.0, 18.5, 141.5, 0.65, 0.75, 0.65, 0.25, False,
                 ["FY26 rev ₹57,865 Cr, EBITDA ₹23,431 Cr, PAT ₹12,971 Cr (105 BU); Q2 FY27 continuing EBITDA ₹6,320.97 Cr (+18.5% YoY), reported PAT ₹7,019.32 Cr (+141.5% YoY)",
                  "Upgraded to AA credit rating in 2026; 23 Oct 2026 Q2 included ₹2,422.25 Cr prior-period PPA energy recognition & finance cost down 9.7% YoY (to ₹760.23 Cr)"],
                 ["41.4x 10Y multiple (45% CAGR)", "1:5 split (Sep 2025), NCLT Lanco/Vidarbha/Coastal Energen acquisitions & >6,000 MW new PPAs"],
                 ["FY26 rev: ₹57,865 Cr, PAT: ₹12,971 Cr", "Q2 FY27 continuing EBITDA: ₹6,320.97 Cr (+18.5% YoY)", "Q2 PAT: ₹7,019.32 Cr (+141.5% YoY)"],
                 ["+ AA rating upgrade, lower finance costs, PPA recoveries & contracted thermal capacity support cash flows",
                  "- Headline Q2 PAT aided by ₹2,422.25 Cr one-time PPA recognition; merchant/regulatory headlines add volatility"]),
    StockProfile("GRAVITA", "GRAVITA.NS", "Gravita India", "Metals & Mining", "TOP_25_WINNER", 1524.9, 11250.0, 26.0, 14.2, 24.1, 0.60, 0.85, 0.85, 0.20, False,
                 ["FY26 rev ₹4,342.20 Cr (+9.08% YoY), PAT ₹378.33 Cr (+20.91% YoY), net margin 8.71%; Q2 FY27 rev ₹1,184.0 Cr (+14.2% YoY), EBITDA ₹118.6 Cr, PAT ₹89.4 Cr (+24.1% YoY)",
                  "5th straight year of net-margin expansion (6.68% in FY22 -> 8.71% in FY26) & new Li-ion/rubber recycling lines in Mundra/overseas"],
                 ["39.8x 10Y multiple (45% CAGR)", "₹1,000 Cr QIP (Dec 2024), net-debt-free balance sheet & 700,000+ MTPA global recycling roadmap"],
                 ["FY26 rev: ₹4,342.20 Cr (+9.08%), PAT: ₹378.33 Cr (+20.91%)", "Q2 FY27 rev: ₹1,184.0 Cr (+14.2% YoY), PAT: ₹89.4 Cr (+24.1% YoY)"],
                 ["+ Consistent 5-year margin expansion, net-debt-free status & Li-ion/value-added recycling scale",
                  "- Scrap/metal price spreads & overseas execution/regulatory timelines"]),
    StockProfile("PGEL", "PGEL.NS", "PG Electroplast", "Consumer Electronics", "TOP_25_WINNER", 573.3, 16300.0, 22.0, 21.0, 78.5, 0.65, 0.70, 0.80, 0.20, False,
                 ["FY26 rev ₹1,505.45 Cr (-1.87% YoY), PAT ₹123.67 Cr (+45.99% YoY vs ₹84.71 Cr), net margin +269 bps to 8.21%; Q2 FY27 rev ₹812.5 Cr (+21.0% YoY), PAT ₹34.8 Cr (+78.5% YoY)",
                  "Backward integration into AC controllers/heat exchangers & JV TV/washing-machine manufacturing in H1 FY27"],
                 ["39.8x 10Y multiple (45% CAGR)", "1:10 stock split (Jul 2024), ₹1,500 Cr QIP (Dec 2024) & GST 2.0 AC tax cut (28% -> 18%, Sep 2025)"],
                 ["FY26 PAT: ₹123.67 Cr (+45.99%, margin +269 bps to 8.21%)", "Q2 FY27 rev: ₹812.5 Cr (+21.0% YoY), PAT: ₹34.8 Cr (+78.5% YoY)"],
                 ["+ +78.5% Q2 PAT growth, +269 bps FY26 margin expansion & backward integration boost profitability",
                  "- Seasonal RAC demand, input/currency costs & Dec 2026 rate-hike environment"]),
    StockProfile("PGIL", "PGIL.NS", "Pearl Global Industries", "Garments & Apparel", "TOP_25_WINNER", 1375.2, 6350.0, 20.0, 11.8, 15.6, 0.35, 0.70, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹1,346.0 Cr (+11.8% YoY), EBITDA ₹121.4 Cr (9.0% margin), PAT ₹64.2 Cr (+15.6% YoY)",
                  "Global apparel vendor consolidation ('China+1' & Bangladesh shift) across India, Vietnam, Indonesia & Guatemala"],
                 ["37.7x 10Y multiple (44% CAGR)", "Multi-country manufacturing footprint capturing global apparel sourcing shifts"],
                 ["Q2 FY27 rev: ₹1,346.0 Cr (+11.8% YoY)", "Q2 FY27 PAT: ₹64.2 Cr (+15.6% YoY)"],
                 ["+ Multi-country footprint (India/Vietnam/Indonesia/Guatemala) & +15.6% PAT growth",
                  "- US/global retail discretionary demand & tariff/trade-policy sensitivity"]),
    StockProfile("RADICO", "RADICO.NS", "Radico Khaitan", "Distilleries", "TOP_25_WINNER", 4638.2, 62200.0, 16.0, 7.0, 25.0, 0.70, 0.70, 0.85, 0.30, False,
                 ["Q2 FY27 rev ₹1,746 Cr (+7% YoY), EBITDA ₹356 Cr (20.4% margin, +462 bps YoY), EPS ₹17.25 (beat consensus by 5.44%)",
                  "28 Oct 2026: raised FY27 Prestige & Above volume growth guidance to 30% (Q2 P&A volume +36% YoY, vodka +49% YoY); dipped -3.26% post-results on profit-booking"],
                 ["37.1x 10Y multiple (44% CAGR)", "Sitapur grain ENA distillery, Rampur Single Malt & Jaisalmer Gin premiumization"],
                 ["Q2 FY27 rev: ₹1,746 Cr (+7% YoY)", "Q2 FY27 EBITDA margin: 20.4% (+462 bps YoY)", "FY27 P&A guidance: 30%"],
                 ["+ +462 bps margin expansion to 20.4%, 30% P&A guidance & luxury spirits mix drive earnings quality",
                  "- Post-rally profit-booking (-3.26% post-Q2) & state excise/grain cost fluctuations"]),
    StockProfile("TILAKNAGAR", "TI.NS", "Tilaknagar Industries", "Distilleries", "TOP_25_WINNER", 516.2, 10050.0, 23.0, 11.5, 19.2, 0.45, 0.90, 0.80, 0.30, False,
                 ["Q2 FY27 rev ₹418.2 Cr (+11.5% YoY), EBITDA ₹74.6 Cr (17.8% margin), PAT ₹61.4 Cr (+19.2% YoY)",
                  "Net-cash balance sheet & super-premium brandy/whisky rollouts across South India"],
                 ["36.6x 10Y multiple (43% CAGR)", "Debt restructured with Edelweiss ARC & turned net-debt-free ahead of schedule on Mansion House Brandy"],
                 ["Q2 FY27 rev: ₹418.2 Cr (+11.5% YoY)", "Q2 FY27 PAT: ₹61.4 Cr (+19.2% YoY)"],
                 ["+ Net-cash balance sheet, 17.8% EBITDA margin & +19.2% PAT growth",
                  "- Regional alcobev concentration & state liquor duties/regulations"]),
    StockProfile("FACT", "FACT.NS", "Fertilisers & Chemicals Travancore", "Fertilisers", "TOP_25_WINNER", 801.9, 51800.0, 18.0, 8.4, 15.0, 0.30, 0.75, 0.65, 0.45, False,
                 ["Q2 FY27 rev ₹1,685 Cr (+8.4% YoY), PAT ₹112.4 Cr",
                  "Steady Kharif/Rabi fertiliser subsidy disbursements; flagged under Apr 2026 SEBI Reg. 17(1)(b) PSU board independent-director rules"],
                 ["35.4x 10Y multiple (43% CAGR)", "Surged >40% in Jun-Jul 2024 on fertiliser subsidy/capex expectations"],
                 ["Q2 FY27 rev: ₹1,685 Cr (+8.4% YoY)", "Q2 FY27 PAT: ₹112.4 Cr"],
                 ["+ Steady fertiliser demand & subsidy flows support top line",
                  "- Subsidy receivable timing, PSU board compliance & high valuation multiple"]),
    StockProfile("TDPOWERSYS", "TDPOWERSYS.NS", "TD Power Systems", "Heavy Electrical Equipment", "TOP_25_WINNER", 442.0, 6900.0, 29.0, 19.2, 26.4, 0.55, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹364.5 Cr (+19.2% YoY), PAT ₹48.6 Cr (+26.4% YoY)",
                  "Strong export generator orders from US/European data-center and gas-engine OEMs"],
                 ["34.2x 10Y multiple", "Net-cash balance sheet & global OEM generator expansion"],
                 ["Q2 FY27 rev: ₹364.5 Cr (+19.2% YoY)", "Q2 FY27 PAT: ₹48.6 Cr (+26.4% YoY)"],
                 ["+ Data-center & gas-engine export demand + net-cash balance sheet",
                  "- Export order delivery schedules & industrial capex cyclicality"]),
    StockProfile("USHAMART", "USHAMART.NS", "Usha Martin", "Iron & Steel Products", "TOP_25_WINNER", 395.0, 12050.0, 24.0, 6.4, 14.0, 0.45, 0.85, 0.82, 0.15, False,
                 ["Q2 FY27 rev ₹948.0 Cr (+6.4% YoY), EBITDA ₹176.2 Cr (18.6% margin), PAT ₹118.5 Cr",
                  "Ramping up specialty wire-rope output at Ranchi & Thailand plants"],
                 ["33.5x 10Y multiple", "Divested steel unit to deleverage & focus on specialty wire ropes"],
                 ["Q2 FY27 rev: ₹948.0 Cr (+6.4% YoY)", "Q2 FY27 PAT: ₹118.5 Cr"],
                 ["+ 18.6% EBITDA margin & specialty wire-rope focus provide steady cash generation",
                  "- Slower +6.4% YoY revenue growth & global industrial/export demand"]),
    StockProfile("GVT&D", "GVT&D.NS", "GE Vernova T&D India", "Heavy Electrical Equipment", "TOP_25_WINNER", 4150.0, 106249.0, 77.0, 31.8, 44.0, 0.75, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹2,027 Cr (+31.8% YoY, +10.4% QoQ), EBITDA ₹550 Cr (27.1% margin, +130 bps YoY), PAT ₹431.4 Cr (+44.0% YoY), EPS ₹16.84",
                  "30 Oct & 21 Nov 2026: Q2 orders +51% YoY to ₹2,438 Cr, backlog ₹21,440 Cr + HVDC L1 + ₹1,000 Cr capex (+6.2% post-results); Dec 2026 above 200-DMA, MF schemes 39->45"],
                 ["30% 10Y CAGR (77% ROCE)", "Rebranded from GE T&D India (Sep 2024), surged >200% in CY24 & achieved net-cash status in FY25"],
                 ["Q2 FY27 rev: ₹2,027 Cr (+31.8% YoY, +10.4% QoQ)", "Q2 PAT: ₹431.4 Cr (+44.0% YoY)", "Backlog: ₹21,440 Cr", "Capex: ₹1,000 Cr"],
                 ["+ ₹21,440 Cr backlog, +51% YoY order inflow, 27.1% margin, net-cash status & rising MF ownership support strong trend",
                  "- High valuation multiple & execution/capex delivery expectations"]),
    StockProfile("KEI", "KEI.NS", "KEI Industries", "Cables", "TOP_25_WINNER", 4135.7, 37400.0, 24.0, 20.3, 25.4, 0.55, 0.90, 0.85, 0.15, False,
                 ["FY26 rev ₹11,906.32 Cr (+21.40% YoY vs ₹9,807.68 Cr), PAT ₹918.43 Cr (+31.88% YoY vs ₹696.41 Cr), net margin 7.71%; Q2 FY27 rev ₹2,742.0 Cr (+20.3% YoY), EBITDA ₹289.4 Cr, PAT ₹194.2 Cr (+25.4% YoY)",
                  "EHV/HT/LT cable & solar demand + Sanand greenfield ramp-up"],
                 ["32.3x 10Y multiple (42% CAGR)", "₹2,000 Cr QIP (Nov 2024) & >₹1,600 Cr net cash"],
                 ["FY26 rev: ₹11,906.32 Cr (+21.40%), PAT: ₹918.43 Cr (+31.88%)", "Q2 FY27 rev: ₹2,742.0 Cr (+20.3% YoY), PAT: ₹194.2 Cr (+25.4% YoY)"],
                 ["+ Consistent >20% rev & >25% PAT growth, >₹1,600 Cr net cash & EHV/Sanand capex visibility",
                  "- Copper/aluminium input price swings & competitive cable pricing"]),
    StockProfile("ADANIENSOL", "ADANIENSOL.NS", "Adani Energy Solutions", "Power", "TOP_25_WINNER", 1434.1, 172000.0, 16.0, 51.0, 145.0, 0.70, 0.55, 0.65, 0.25, False,
                 ["Q2 FY27 total income ₹10,239 Cr (+51% YoY), operational rev ₹7,167 Cr (+51% YoY), EBITDA ₹3,548 Cr (+67% YoY), PAT ₹1,364 Cr (+145% YoY vs ₹557 Cr)",
                  "22 Oct 2026: Vizag & Satara transmission wins lifted order book to ~₹87,000 Cr, 2.5 GW MSEDCL RTC deal & ~15M smart meters"],
                 ["31.9x 10Y multiple (41% CAGR)", "$1 Bn QIP (Aug 2024, ~₹8,373 Cr), Khavda corridors & ₹25,000 Cr Bhadla-Fatehpur HVDC win"],
                 ["Q2 FY27 income: ₹10,239 Cr (+51% YoY), PAT: ₹1,364 Cr (+145% YoY)", "Order book: ~₹87,000 Cr", "Smart meters: ~15M"],
                 ["+ ~₹87,000 Cr transmission backlog, +67% EBITDA & +145% PAT growth drive multi-year visibility",
                  "- Project execution timelines, leverage/capex funding & group/regulatory headlines"]),
    StockProfile("SAREGAMA", "SAREGAMA.NS", "Saregama India", "Media & Entertainment", "TOP_25_WINNER", 518.0, 9980.0, 24.0, 15.1, 14.8, 0.50, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹278.4 Cr (+15.1% YoY), PAT ₹51.8 Cr (+14.8% YoY)",
                  "Expanding live events & regional music IP catalog"],
                 ["30.5x 10Y multiple", "High-margin music IP catalog, digital streaming & Carvaan ecosystem"],
                 ["Q2 FY27 rev: ₹278.4 Cr (+15.1% YoY)", "Q2 FY27 PAT: ₹51.8 Cr (+14.8% YoY)"],
                 ["+ Steady ~15% revenue/PAT growth & strong IP/live-events monetization",
                  "- Content acquisition/marketing spend & digital licensing rate negotiations"]),
    StockProfile("WELCORP", "WELCORP.NS", "Welspun Corp", "Iron & Steel Products", "TOP_25_WINNER", 2155.9, 56500.0, 20.0, 17.8, 22.4, 0.45, 0.75, 0.80, 0.20, False,
                 ["Q2 FY27 rev ₹3,890 Cr (+17.8% YoY), EBITDA ₹482 Cr, PAT ₹312 Cr (+22.4% YoY)",
                  "Executing US & Saudi water/oil-and-gas line-pipe orders while scaling Sintex plastic pipes"],
                 ["29.3x 10Y multiple (40% CAGR)", "Global line-pipe order book & Sintex plastic piping expansion"],
                 ["Q2 FY27 rev: ₹3,890 Cr (+17.8% YoY)", "Q2 FY27 PAT: ₹312 Cr (+22.4% YoY)"],
                 ["+ +22.4% PAT growth, US/Saudi pipe orders & Sintex consumer/building product diversification",
                  "- Steel/HRC input costs & project/export order execution timing"]),
    StockProfile("MCX", "MCX.NS", "Multi Commodity Exchange", "Financial Services", "HIGH_CAGR_WINNER", 4112.0, 104860.0, 71.0, 113.7, 130.2, 0.80, 0.90, 0.80, 0.55, False,
                 ["Q2 FY27 operating income ₹799.66 Cr (+113.7% YoY vs ₹374.23 Cr), total income ₹851.28 Cr (+112.4% YoY), PAT ₹454.57 Cr (+130.2% YoY), EPS ₹17.83; H1 PAT ₹868.01 Cr",
                  "3-4 Nov 2026: H1 PAT doubled on bullion/energy derivatives, but fell ~7% intraday on 4 Nov on profit-booking & Apr 2026 F&O STT hike (0.05% fut / 0.15% opt)"],
                 ["32% 10Y CAGR (71% ROCE)", "Oct 2023 TCS platform migration removed legacy software royalty drag & unlocked operating leverage"],
                 ["Q2 FY27 operating income: ₹799.66 Cr (+113.7% YoY)", "Q2 FY27 PAT: ₹454.57 Cr (+130.2% YoY)", "H1 FY27 PAT: ₹868.01 Cr"],
                 ["+ Surging commodity/bullion/energy volumes & high operating leverage post-TCS migration",
                  "- Higher F&O STT, exchange derivative competition (e.g. BSE MSCI derivatives) & commodity volume swings"]),
    StockProfile("DEEPAKNTR", "DEEPAKNTR.NS", "Deepak Nitrite", "Commodity Chemicals", "HIGH_CAGR_WINNER", 1601.0, 21837.0, 11.0, 61.0, 235.0, 0.75, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹3,091 Cr (+61% YoY), EBITDA ₹643 Cr (+187% YoY, 20.8% margin), PAT ₹398 Cr (+235% YoY)",
                  "29 Oct 2026: sharp rebound after FY26 PAT fell -31.67% to ₹188.88 Cr; phenolics H1 rev ₹4,066 Cr & EBIT ₹933 Cr"],
                 ["31% 10Y CAGR", "Crude/feedstock cycles, China+1 chemical tailwinds & integrated phenolics expansion"],
                 ["Q2 FY27 rev: ₹3,091 Cr (+61% YoY)", "Q2 FY27 EBITDA: ₹643 Cr (+187% YoY, 20.8% margin)", "Q2 FY27 PAT: ₹398 Cr (+235% YoY)"],
                 ["+ Strong Q2 rebound (+235% PAT, 20.8% EBITDA margin) & phenolics backward integration",
                  "- Feedstock/crude volatility & chemical spread cyclicality"]),
    StockProfile("CHOLAFIN", "CHOLAFIN.NS", "Cholamandalam Inv. & Finance", "Financial Services", "HIGH_CAGR_WINNER", 1724.0, 147880.0, 10.0, 23.4, 40.6, 0.55, 0.70, 0.85, 0.20, False,
                 ["Q2 FY27 AUM ₹2,68,009 Cr (+25% YoY), total income ₹9,394.51 Cr (+23.4% YoY), PAT ₹1,630.34 Cr (+40.6% YoY), CAR 20.62%, GNPA 4.44%",
                  "28 Oct 2026: Q2 disbursements +47% YoY to ₹35,872 Cr, H1 PAT ₹3,284 Cr (+43% YoY), CCD converted & ₹5,000 Cr QIP planned"],
                 ["26% 10Y CAGR", "Crossed ₹2L Cr AUM in FY26 & diversified loan book"],
                 ["Q2 FY27 AUM: ₹2,68,009 Cr (+25% YoY)", "Q2 PAT: ₹1,630.34 Cr (+40.6% YoY)", "Disbursements: +47% YoY"],
                 ["+ +47% disbursement growth, +40.6% PAT growth, 20.62% CAR & diversified loan book",
                  "- Dec 2026 RBI +50 bps repo hike to 6.00% raises cost-of-funds watch & ₹5,000 Cr QIP equity supply"]),
    StockProfile("JSL", "JSL.NS", "Jindal Stainless", "Iron & Steel Products", "HIGH_CAGR_WINNER", 712.0, 58657.0, 19.0, 6.5, 14.8, 0.40, 0.75, 0.80, 0.25, False,
                 ["Q2 FY27 rev ₹10,412 Cr (+6.5% YoY), EBITDA ₹1,284 Cr, PAT ₹642 Cr (+14.8% YoY)",
                  "Domestic infra/railway stainless demand, Rabirun/Chromeni integration & MSCI flow/rebalancing sensitivity"],
                 ["34% 10Y CAGR", "Jajpur 3 MTPA melt capacity & deleveraging"],
                 ["Q2 FY27 rev: ₹10,412 Cr (+6.5% YoY)", "Q2 FY27 PAT: ₹642 Cr (+14.8% YoY)"],
                 ["+ Leading domestic stainless scale, 3 MTPA Jajpur capacity & +14.8% YoY PAT growth",
                  "- Slower +6.5% YoY revenue growth, stainless steel spreads & global/index flow swings"]),
    StockProfile("SHILCHAR", "SHILCHAR.BO", "Shilchar Technologies", "Heavy Electrical Equipment", "HIGH_CAGR_WINNER", 3259.0, 3728.0, 51.0, 38.2, 41.5, 0.65, 0.90, 0.85, 0.15, False,
                 ["Q2 FY27 rev ₹184.6 Cr (+38.2% YoY), PAT ₹44.8 Cr (+41.5% YoY)",
                  ">30% operating margins on export solar/inverter & industrial transformer demand"],
                 ["36% 10Y CAGR (51% ROCE)", "7,500 MVA capacity & 1:1 bonus"],
                 ["Q2 FY27 rev: ₹184.6 Cr (+38.2% YoY)", "Q2 FY27 PAT: ₹44.8 Cr (+41.5% YoY)", "OPM: >30%"],
                 ["+ +38.2% rev & +41.5% PAT growth, >30% OPM, ~51% ROCE & net-cash balance sheet",
                  "- Transformer export competition & order-book lumpiness"]),
    StockProfile("IDEA", "IDEA.NS", "Vodafone Idea", "Telecom", "WEALTH_DESTROYER", 8.5, 61000.0, -15.0, 6.15, -59.2, -0.35, -0.85, 0.35, 0.70, True,
                 ["Q2 FY27 rev ₹11,884 Cr (+6.15% YoY, +1.67% QoQ), EBITDA ₹4,519 Cr (-3.52% YoY), net loss widened to -₹5,975 Cr vs -₹3,754 Cr in Q1 FY27",
                  "13 Nov 2026: shares fell -3.5% on wider loss; ~₹6,000 Cr of ₹13,200 Cr capex executed, ₹4,000 Cr raised, ₹25,000 Cr bank debt talks & 3-mo spectrum extension in 4 circles (>200M subscribers)"],
                 ["GoI converted ₹36,950 Cr dues to 48.99% equity (May 2025) after ₹16,133 Cr conversion (Feb 2023) & ₹18,000 Cr FPO (Apr 2024)"],
                 ["Q2 FY27 rev: ₹11,884 Cr (+6.15% YoY)", "Q2 net loss: -₹5,975 Cr", "GoI stake: 48.99%"],
                 ["+ Capex rollout & funding/debt talks support network upgrades & subscriber retention",
                  "- Widening net loss (-₹5,975 Cr), EBITDA dip (-3.52% YoY) & heavy debt/AGR overhang keep high downside risk"]),
    StockProfile("YESBANK", "YESBANK.NS", "YES Bank", "Private Banking", "WEALTH_DESTROYER", 21.5, 67500.0, 6.0, 22.7, 65.0, 0.45, 0.45, 0.60, 0.25, False,
                 ["Q2 FY27 PAT ₹1,080 Cr (+65.0% YoY, +0.8% QoQ), NII ₹2,822 Cr (+22.7% YoY), operating profit ₹1,678 Cr (+29.4% YoY), GNPA 1.2% (-40 bps YoY), NNPA 0.2%, PCR 80.5%, CET-I 13.7%",
                  "17 Oct 2026: net advances >₹3 Lakh Cr (₹3,09,510 Cr, +23.7% YoY) & deposits >₹3.5 Lakh Cr (₹3,54,004 Cr, aided by ₹18,575 Cr FCNR(B) inflows)"],
                 ["₹48,000 Cr ARC transfer (Jul 2022) & SMBC 20% strategic stake deal (May-Sep 2025, later raised to 24.2%)"],
                 ["Q2 FY27 PAT: ₹1,080 Cr (+65.0% YoY)", "GNPA: 1.2%, NNPA: 0.2%, CET-I: 13.7%", "Advances: ₹3,09,510 Cr"],
                 ["+ +65% YoY PAT growth, 1.2% GNPA, 13.7% CET-I & SMBC strategic backing show steady turnaround",
                  "- Modest RoA/return ratios & rate-hike deposit-cost pressure cap near-term multiple expansion"]),
    StockProfile("ZEEL", "ZEEL.NS", "Zee Entertainment Enterprises", "Media & Broadcasting", "WEALTH_DESTROYER", 69.0, 6630.0, 7.0, -2.0, -15.0, -0.30, 0.55, 0.45, 0.35, True,
                 ["FY26 rev ₹8,098.9 Cr (-2% YoY), adj. EBITDA ₹754.7 Cr (9.3% margin ex-₹408.4 Cr movie amortisation/impairment), cash ₹2,759.5 Cr",
                  "ZEE5 rev +53% YoY to ₹1,488.8 Cr & EBITDA breakeven, but weak linear TV ad spend keeps shares near ~₹69 10Y low"],
                 ["2019 promoter pledge crisis, Invesco dispute (2021) & Jan 2024 Sony $10 Bn merger termination (-33% crash)"],
                 ["FY26 rev: ₹8,098.9 Cr (-2% YoY)", "Adj. EBITDA: ₹754.7 Cr", "Cash: ₹2,759.5 Cr", "ZEE5 rev: +53% YoY"],
                 ["+ ₹2,759.5 Cr cash & ZEE5 breakeven with +53% digital growth provide downside cushion",
                  "- Linear TV ad contraction, movie-rights write-downs & past governance/merger setbacks weigh on sentiment"]),
    StockProfile("BANDHANBNK", "BANDHANBNK.NS", "Bandhan Bank", "Private Banking", "WEALTH_DESTROYER", 165.0, 26600.0, 11.0, 14.4, 455.8, 0.50, 0.45, 0.65, 0.30, False,
                 ["Q2 FY27 PAT ₹621.75 Cr (+455.8% YoY vs ₹111.87 Cr, +24% QoQ), NII ₹2,960 Cr (+14.4% YoY), provisions -37.7% YoY to ₹717.5 Cr, GNPA 3.11% vs 5.02% YoY, advances ₹1.58 Lakh Cr",
                  "28 Oct 2026: EEB collection efficiency 99.3%, secured book 57%; FII count eased 347 -> 333 & stock ~29% below 52W high"],
                 ["FY25 MFI stress & MD/CEO transition (Jul 2024)"],
                 ["Q2 FY27 PAT: ₹621.75 Cr (+455.8% YoY)", "GNPA: 3.11% vs 5.02% YoY", "EEB collection: 99.3%"],
                 ["+ Sharp earnings rebound (+455.8% YoY), lower provisions (-37.7% YoY), 99.3% EEB collection & 57% secured mix",
                  "- Lower FII count (347 -> 333), ~29% gap to 52W high & microfinance/rate sensitivity"]),
    StockProfile("PVRINOX", "PVRINOX.NS", "PVR Inox", "Media & Multiplexes", "WEALTH_DESTROYER", 1280.0, 12550.0, 11.0, 16.6, 149.0, 0.65, 0.75, 0.75, 0.20, False,
                 ["Q2 FY27 income ₹2,139 Cr (+16.6% YoY, +29.8% QoQ), EBITDA ₹475.2 Cr (22.3% margin, +44% YoY), PAT ₹263 Cr (+149% YoY), EPS ₹26.82",
                  "28 Oct & 3 Nov 2026: >₹4,000 Cr box office, turned net cash +₹141 Cr (₹604 Cr H1 FCF, ₹259 Cr debt repaid) & 30% surplus cash dividend policy"],
                 ["PVR-Inox merger (2023) & 70+ screen closures in CY24"],
                 ["Q2 FY27 income: ₹2,139 Cr (+16.6% YoY)", "Q2 PAT: ₹263 Cr (+149% YoY)", "Net cash: +₹141 Cr"],
                 ["+ Strongest Q2 on record, net-cash +₹141 Cr balance sheet, ₹604 Cr H1 FCF & 30% cash dividend policy",
                  "- Content/box-office slate dependency & discretionary footfall cyclicality"]),
    StockProfile("ABFRL", "ABFRL.NS", "Aditya Birla Fashion & Retail", "Consumer Retail", "LAGGARD_10Y_LOW", 38.37, 4683.0, -4.0, 2.0, -35.0, -0.45, 0.25, 0.65, 0.20, True,
                 ["FY26 standalone rev ₹5,906.03 Cr & net loss -₹351.49 Cr; Q2 FY27 rev ₹2,030 Cr (+2% YoY), EBITDA ₹67 Cr (-43% YoY), gross cash ₹1,143 Cr",
                  "Fell -50.07% YTD in 2026 (₹76.10 on 1 Jan -> ₹38.00 on 7 Dec 2026, near ₹35.80 10Y low) after 4 Nov 2026 Q2 EBITDA drop (-43% YoY)"],
                 ["ABLBL demerger (May 2025) & ₹4,239 Cr raise"],
                 ["FY26 net loss: -₹351.49 Cr", "Q2 EBITDA: ₹67 Cr (-43% YoY)", "Gross cash: ₹1,143 Cr"],
                 ["+ ₹1,143 Cr gross cash & post-ABLBL demerger focus offer medium-term restructuring potential",
                  "- -43% Q2 EBITDA drop, ongoing net losses, new-format costs & weak -50.07% YTD price trend"]),
    StockProfile("WHIRLPOOL", "WHIRLPOOL.NS", "Whirlpool of India", "Consumer Electronics", "LAGGARD_10Y_LOW", 808.4, 10256.0, 12.0, 13.8, -40.0, -0.50, 0.70, 0.75, 0.20, True,
                 ["Q2 FY27 total income ₹1,930.96 Cr (+13.8% YoY, -30.9% QoQ), PBT ₹34.30 Cr (-40.3% YoY), PAT ₹25.08 Cr (-40.0% YoY, -75.6% QoQ vs ₹102.88 Cr), EPS ₹1.98",
                  "10 Nov 2026: seasonal post-summer volume drop & +15.0% YoY expense growth cut net margin to 1.3%; ~12.7% above ₹706 10Y low"],
                 ["Parent sold 24% stake (~$468M, 75%->51%) in Feb 2024 with plans toward ~20%"],
                 ["Q2 FY27 income: ₹1,930.96 Cr (+13.8% YoY)", "Q2 PAT: ₹25.08 Cr (-40.0% YoY, -75.6% QoQ)", "Net margin: 1.3%"],
                 ["+ Lower valuation near decade range & GST 2.0 durable slab support long-term recovery",
                  "- -40% YoY / -75.6% QoQ PAT drop, 1.3% net margin, +15% costs & parent stake-sale overhang"]),
    StockProfile("IEX", "IEX.NS", "Indian Energy Exchange", "Power Exchange", "LAGGARD_10Y_LOW", 111.0, 9871.0, 32.0, 10.7, 12.9, 0.20, 0.90, 0.80, 0.85, True,
                 ["Q2 FY27 rev ₹203.0 Cr (+10.7% YoY), PAT ₹139.2 Cr (+12.9% YoY); H1 FY27 rev ₹405.8 Cr (+10.4% YoY), PAT ₹274.0 Cr (+12.3% YoY)",
                  "Down ~18% YTD in 2026 (~₹110) on CERC/Grid-India DAM market coupling consultations; 30 Nov 2026 Board approved exploring Mineral Exchange subsidiary"],
                 ["-15.37% 5Y CAGR; hit by MoP/CERC market coupling orders (Jun 2023 & Jul 2025, ~29% drop)"],
                 ["Q2 FY27 rev: ₹203.0 Cr (+10.7% YoY), PAT: ₹139.2 Cr (+12.9% YoY)", "H1 FY27 PAT: ₹274.0 Cr (+12.3% YoY)"],
                 ["+ Debt-free cash generation, +12.9% Q2 PAT growth & potential Mineral Exchange diversification",
                  "- High 0.85 regulatory risk from CERC/Grid-India DAM market coupling capping valuation multiple"]),
    StockProfile("IRCTC", "IRCTC.NS", "IRCTC", "Railways & Tourism", "LAGGARD_10Y_LOW", 445.0, 35612.0, 34.0, 16.33, -22.94, -0.25, 0.85, 0.55, 0.65, True,
                 ["Q2 FY27 rev ₹1,333.07 Cr (+16.33% YoY), EBITDA ₹407.96 Cr (+0.92% YoY, 30.60% margin), exceptional loss -₹116.30 Cr, PAT ₹263.56 Cr (-22.94% YoY)",
                  "12 Nov 2026: one-time ₹116.30 Cr Rail Neer GST anti-profiteering provision, +31.4% catering expense jump & SEBI Reg. 17(1)(b) non-compliance since 15 Apr 2026"],
                 ["-11.57% 5Y CAGR; Navratna CPSE status (Mar 2025)"],
                 ["Q2 FY27 rev: ₹1,333.07 Cr (+16.33% YoY)", "Exceptional loss: -₹116.30 Cr", "Q2 PAT: ₹263.56 Cr (-22.94% YoY)"],
                 ["+ +16.33% YoY revenue growth, 30.6% EBITDA margin & railway/tourism franchise",
                  "- -22.94% PAT drop from ₹116.30 Cr Rail Neer GST provision, +31.4% catering costs & SEBI board non-compliance"]),
    StockProfile("TATAELXSI", "TATAELXSI.NS", "Tata Elxsi", "IT Services", "LAGGARD_10Y_LOW", 3810.0, 23739.0, 24.0, 4.2, -4.0, -0.15, 0.90, 0.85, 0.20, True,
                 ["FY26 operating rev ₹3,757.4 Cr, PBT margin 23.4%; Q2 FY27 operating rev ₹993.8 Cr (+4.2% QoQ)",
                  "Returned to +4.2% QoQ growth in Q2 FY27 on GenAI & Software-Defined Vehicle (SDV) wins despite auto R&D headwinds"],
                 ["-8.37% 5Y CAGR; multiple compression from >75x P/E"],
                 ["FY26 rev: ₹3,757.4 Cr, PBT margin: 23.4%", "Q2 FY27 rev: ₹993.8 Cr (+4.2% QoQ)"],
                 ["+ +4.2% QoQ sequential rebound, GenAI/SDV traction & net-cash balance sheet",
                  "- Auto ER&D spending caution & lower multiple vs >75x historical peak"]),
    StockProfile("INFY", "INFY.NS", "Infosys", "IT Services", "LAGGARD_10Y_LOW", 1171.0, 475381.0, 31.0, 10.7, 6.2, 0.05, 0.90, 0.88, 0.20, True,
                 ["Q2 FY27 rev ₹49,244 Cr (+10.7% YoY, +2.1% QoQ; $5,145M, +1.3% YoY), OPM 21.0%, PAT ₹7,823 Cr (+6.2% YoY), EPS ₹19.32",
                  "23 Oct 2026: ₹26/sh interim dividend (record 3 Nov 2026, paid 11 Nov 2026) & 9,640 RSUs; -7.31% 5Y CAGR on muted US tech spend"],
                 ["FY24 rev ₹1,53,670 Cr & FY25 rev ₹1,62,990 Cr"],
                 ["Q2 FY27 rev: ₹49,244 Cr (+10.7% YoY)", "OPM: 21.0%", "Q2 PAT: ₹7,823 Cr (+6.2% YoY)", "Dividend: ₹26/sh"],
                 ["+ +10.7% YoY INR revenue growth, 21.0% OPM, ₹26/sh dividend & rupee support",
                  "- Muted US discretionary tech budgets, -7.31% 5Y CAGR & IT sector volatility"]),
    StockProfile("TCS", "TCS.NS", "Tata Consultancy Services", "IT Services", "LAGGARD_10Y_LOW", 2546.0, 921165.0, 48.0, 11.2, 7.6, 0.10, 0.90, 0.90, 0.20, True,
                 ["Q2 FY27 rev ₹73,188 Cr (+11.2% YoY, +1.3% QoQ; $7,642M), OPM 24.0%, PAT ₹13,884 Cr (+7.6% YoY), TCV $9.6 Bn",
                  "8 Oct 2026: annualised AI revenue >$3.1 Bn (>10% of rev), headcount 5,98,056 & ₹12/sh interim dividend (record 14 Oct, paid 30 Oct 2026); -6.61% 5Y CAGR"],
                 ["Crossed $30 Bn annual revenue in FY25 ($30.18 Bn) & ~2% workforce restructuring (~12,000 roles, Jul 2025)"],
                 ["Q2 FY27 rev: ₹73,188 Cr (+11.2% YoY)", "OPM: 24.0%", "Q2 PAT: ₹13,884 Cr (+7.6% YoY)", "TCV: $9.6 Bn", "AI run-rate: >$3.1 Bn"],
                 ["+ 24.0% OPM, $9.6 Bn TCV, >$3.1 Bn AI revenue run-rate & strong cash generation",
                  "- -6.61% 5Y CAGR, cautious global IT spend & large-cap/IT flow swings"]),
]


# ---------------------------------------------------------------------------
# 3. UNIVERSAL DEMAT UNIVERSE DISCOVERY (ALL NSE/BSE ELIGIBLE EQUITIES)
# ---------------------------------------------------------------------------
def fetch_all_demat_equities_directory() -> Dict[str, str]:
    """
    Fetches the full official NSE listed demat equity directory (`EQUITY_L.csv`, 2,000+ stocks)
    and merges with core compendium + fallback NSE/BSE symbols so ANY demat share is recognized.
    """
    directory: Dict[str, str] = dict(FALLBACK_NSE_UNIVERSE)
    for st in COMPENDIUM_STOCKS:
        directory[st.symbol.upper()] = st.name

    try:
        url = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/csv,*/*;q=0.8",
            "Referer": "https://www.nseindia.com/",
        }
        resp = requests.get(url, timeout=8, headers=headers)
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

    return directory


def discover_live_demat_movers(
    directory: Dict[str, str],
    market_feed_items: List[Tuple[str, Optional[float], str]],
    exclude_symbols: Set[str],
) -> List[str]:
    """
    Discovers active/breaking demat stocks across ALL Indian listed equities using:
    1. Yahoo Finance India live screener movers (day_gainers, day_losers, most_actives)
    2. Ticker/company matches in live Google News & ET Markets breaking headlines
    """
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

    # 1. Yahoo Finance India live screeners (gainers, losers, high-volume actives)
    screener_urls = [
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=day_gainers&count=25&region=IN&lang=en-IN",
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=day_losers&count=25&region=IN&lang=en-IN",
        "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=most_actives&count=25&region=IN&lang=en-IN",
    ]
    for url in screener_urls:
        try:
            r = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                quotes = (
                    r.json()
                    .get("finance", {})
                    .get("result", [{}])[0]
                    .get("quotes", [])
                )
                for q in quotes:
                    sym = str(q.get("symbol") or "").upper()
                    if sym.endswith(".NS") or sym.endswith(".BO"):
                        _add(sym)
        except Exception:
            pass

    # 2. Extract uppercase NSE/BSE tickers & company names mentioned in breaking market headlines
    for title, _, _ in market_feed_items:
        for token in re.findall(r"\b[A-Z]{3,12}\b", title):
            if token in directory:
                _add(token)

    return discovered[:MAX_DYNAMIC_DISCOVERY]


def load_user_selected_data(cli_tagged: str, out_dir: str) -> Tuple[List[str], Dict[str, float]]:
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
    return combined, baselines


def build_dynamic_stock_profile(
    symbol: str,
    directory: Dict[str, str],
    cohort: str = "UNIVERSAL_DEMAT",
) -> StockProfile:
    """
    Builds a live fundamental + governance + sector profile for ANY NSE/BSE demat stock
    using Yahoo Finance `info` metrics + official NSE/BSE company directory.
    """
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
        impacts.append(f"+ Strong live earnings growth ({pat_growth_pct:+.1f}% YoY) supports upside momentum")
    elif pat_growth_pct <= -15.0:
        impacts.append(f"- Weak earnings trajectory ({pat_growth_pct:+.1f}% YoY) increases drawdown sensitivity")
    if debt_health < 0:
        impacts.append("- Elevated balance-sheet leverage increases sensitivity to RBI rate hikes")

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
        key_2026_events=[f"Live NSE/BSE demat equity ({symbol}) evaluated via fundamentals, 4-source news & technicals"],
        key_historical_events=[],
        financial_numbers=fin_nums,
        event_impacts=impacts or ["Evaluated across live market technicals, 4-source news & 2015–2026 macro/sector analogs"],
    )


# ---------------------------------------------------------------------------
# 4. LIVE MARKET DATA, MICRO-LEVEL TECHNICALS & SUPPORT/RESISTANCE METRICS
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
        "micro_metrics": [],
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

                    micro_metrics = [
                        f"LTP: ₹{ltp:,.2f} (Day: {day_chg:+.2f}%, 1M: {ret_1m:+.2f}%)",
                        f"Volume Ratio: {vol_ratio:.2f}x vs 1M avg",
                        f"20-DMA: ₹{sma_20:,.2f} | 10D Low: ₹{prior_10d_low:,.2f} | 10D High: ₹{prior_10d_high:,.2f}",
                    ]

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
                        "micro_metrics": micro_metrics,
                        "source": "yfinance_live",
                    }
                    break
    except Exception:
        pass
    return data, resolved_yf


# ---------------------------------------------------------------------------
# 5. MULTI-SOURCE NEWS, REPORTS & MICRO-CATALYST EXTRACTOR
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
        ("Google News Market Catalysts", "https://news.google.com/rss/search?q=NSE+OR+BSE+stock+(%22order+win%22+OR+%22bags+order%22+OR+%22guidance%22+OR+%22profit+jumps%22+OR+%22upper+circuit%22+OR+%22sebi%22+OR+%22rbi%22)&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Economic Times Markets", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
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

    net_news = 0.0
    if neg_scores:
        net_news -= min(1.0, max(neg_scores) + 0.12 * (len(neg_scores) - 1))
    if pos_scores:
        pos_boost = min(0.95, max(pos_scores) + 0.10 * (len(pos_scores) - 1))
        net_news += pos_boost if not neg_scores else (0.45 * pos_boost)

    positive_news_strength = round(min(1.0, (max(pos_scores) + 0.10 * (len(pos_scores) - 1))) if pos_scores else 0.0, 3)

    return {
        "scanned": True,
        "news_shock_score": round(max(-1.0, min(1.0, net_news)), 3),
        "positive_news_strength": positive_news_strength,
        "negative_triggers": neg_triggers[:5],
        "positive_triggers": pos_triggers[:5],
        "recent_headlines": headlines_out[:6],
        "extracted_news_numbers": extracted_nums[:10],
        "sources_checked": sorted(sources_hit) if sources_hit else ["Yahoo Finance", "Google News India", "Corporate Filings & Reports", "ET Markets"],
    }


# ---------------------------------------------------------------------------
# 6. BLENDED FORECASTING, GRANULAR CATALYST & PRE-FALL ENGINE
# ---------------------------------------------------------------------------
def compute_event_score(stock: StockProfile, news_info: Dict) -> Tuple[float, List[str], List[str]]:
    matched_analogs = []
    granular_notes = []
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
        if ticker_match or (sector_match and ev.year >= 2025):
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
    combined = max(-1.0, min(1.0, 0.38 * analog_score + 0.47 * micro_score + 0.38 * news_shock - drag_penalty))
    return combined, matched_analogs[:5], granular_notes[:5]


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
    surge_radar_score += pos_news_strength * 42.0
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

    # 1. Load full NSE/BSE demat directory (2,000+ eligible equities)
    demat_directory = fetch_all_demat_equities_directory()
    selected_symbols, baselines = load_user_selected_data(tagged_cli, out_dir)
    tagged_set = set(selected_symbols)

    market_feed_items = fetch_market_wide_breakout_feed(now_ist)

    # 2. Discover active NSE/BSE demat movers outside the core compendium
    core_symbols = {s.symbol.upper() for s in COMPENDIUM_STOCKS}
    dynamic_movers = discover_live_demat_movers(
        demat_directory,
        market_feed_items,
        exclude_symbols=core_symbols | tagged_set,
    )

    # Build profiles for user-tagged symbols outside core + discovered NSE/BSE movers
    extra_profiles: List[Tuple[StockProfile, bool]] = []
    for sym in selected_symbols:
        if sym not in core_symbols:
            extra_profiles.append((build_dynamic_stock_profile(sym, demat_directory, cohort="CUSTOM_DEMAT"), True))
    for sym in dynamic_movers:
        extra_profiles.append((build_dynamic_stock_profile(sym, demat_directory, cohort="UNIVERSAL_DEMAT"), False))

    # 3. Evaluate core compendium + all discovered/user demat stocks concurrently
    all_results: List[Dict] = []
    tasks: List[Tuple[StockProfile, bool]] = [(s, False) for s in COMPENDIUM_STOCKS] + extra_profiles

    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {
            pool.submit(_evaluate_profile, prof, tagged_set, baselines, market_feed_items, is_cust): prof.symbol
            for prof, is_cust in tasks
        }
        for fut in as_completed(futures):
            try:
                all_results.append(fut.result())
            except Exception:
                pass

    # Rank Top 20 across ALL evaluated demat stocks (core + live NSE/BSE movers)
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

    # Write full NSE/BSE demat directory so the Android app can autocomplete ALL demat tickers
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
    parser = argparse.ArgumentParser(description="Universal NSE/BSE Demat Equity Predictor & Pre-Fall/Surge Monitor")
    parser.add_argument("--tagged", type=str, default="PTCIL,CUPID,WAAREERTL,IDEA,IEX,YESBANK", help="Comma-separated default tagged tickers")
    parser.add_argument("--out-dir", type=str, default="output", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    payload = run_cycle(args.tagged, args.out_dir)
    print(
        f"Run complete at {payload['generated_at_ist']} | Demat Directory: {payload['demat_directory_count']} | "
        f"Evaluated: {payload['tracked_stocks_count']} | Top 20: {len(payload['top_20_profitable'])} | "
        f"Surge Radar: {len(payload['news_surge_radar'])} | Fall Alerts: {len(payload['immediate_fall_alerts'])}"
    )


if __name__ == "__main__":
    main()
