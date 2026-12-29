import argparse
import csv
import datetime as dt
import email.utils
import html
import io
import json
import os
import re
import time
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

# Tickers that collide with common English words, market terms, or news outlets
AMBIGUOUS_TICKERS: Set[str] = {
    "IDEA", "FACT", "DRL", "NDTV", "ALL", "NEW", "TOP", "NOW", "FOR", "NOT", "OUT",
    "BIG", "KEY", "WIN", "BUY", "BSE", "NSE", "CAS", "FII", "DII", "IPO", "GDP",
    "CPI", "RBI", "GST", "STT", "SEBI", "CERC", "PSU", "ETF", "API", "USD", "INR",
    "USA", "CEO", "CFO", "QIP", "EHV", "MFI", "NPA", "PAT", "ROE", "EPS", "OPM",
    "AGM", "EGM", "YOY", "QOQ", "B2B", "PLI", "BIT", "ONE", "YES", "MAX", "RED",
    "SUN", "HIT", "RUN", "GET", "SET", "LOW", "HIGH", "INFO", "TECH", "GOLD", "STAR",
    "TIPS", "CHOICE", "OIL", "GAS", "POWER", "TI", "LT", "RV", "BEL", "HAL", "DLF",
}

# Generic or conglomerate first words that must NOT match a single stock on their own
GENERIC_PREFIX_WORDS: Set[str] = {
    "tata", "adani", "reliance", "bajaj", "birla", "aditya", "india", "indian", "bharat",
    "national", "hindustan", "state", "union", "punjab", "bank", "power", "energy", "solar",
    "global", "multi", "choice", "pearl", "green", "united", "asian", "ultra", "macro",
    "first", "south", "central", "supreme", "metro", "prime", "royal", "apollo", "fortis",
    "deepak", "shree", "shri", "jindal", "welspun", "kirloskar", "lloyds", "garware",
    "garden", "interglobe", "computer", "channel", "disha", "cyient", "sterlite", "solar",
    "container", "fertilisers", "fert", "chennai", "gujarat", "navin", "himadri", "coromandel",
    "chambal", "oberoi", "prestige", "phoenix", "macrotech", "godrej", "mahindra", "maruti",
}

# Non-actionable boilerplate headlines to ignore in scoring / display
NOISE_HEADLINE_PATTERNS: Tuple[str, ...] = (
    r"^compare\s+.+\s+with\s+",
    r"\btrading\s+window\s+closure\b",
    r"\bshare\s+price,\s*stock\s+price\s+today\s*-\s*nse/bse\s+live\b",
    r"\bhighest\s+dividend\s+yield\b.*\bincome\s+generators\b",
    r"\bfour\s+blind\s+spots\s+for\s+investors\b",
)

# Stock-specific false-positive exclusions (symbol -> forbidden headline substrings)
STOCK_EXCLUDED_PHRASES: Dict[str, Tuple[str, ...]] = {
    "CUPID": ("cupid breweries", "cupid brewer"),
    "NDTV": ("ndtv profit", "ndtv 24x7", "ndtv business"),
    "DRL": ("adani ports, drl", "dr. reddy", "dr reddy"),
    "PVRINOX": ("cinema halls reopen in maharashtra",),
    "IDEA": ("good idea", "great idea", "bad idea", "no idea", "big idea", "best idea", "bright idea"),
}

# Extra exact aliases for reliable headline matching (Compendium + major names)
STOCK_ALIASES: Dict[str, Tuple[str, ...]] = {
    "YESBANK": ("yes bank",),
    "IDEA": ("vodafone idea",),
    "TCS": ("tcs", "tata consultancy"),
    "INFY": ("infosys",),
    "TATAELXSI": ("tata elxsi",),
    "PVRINOX": ("pvr inox", "pvr-inox"),
    "ZEEL": ("zee entertainment", "zeel"),
    "BANDHANBNK": ("bandhan bank",),
    "OLECTRA": ("olectra greentech", "olectra"),
    "SHILCHAR": ("shilchar technologies", "shilchar", "shilctech"),
    "WAAREERTL": ("waaree renewable", "waareertl"),
    "ADANIPOWER": ("adani power",),
    "ADANIENSOL": ("adani energy solutions", "adani energy", "aesl"),
    "LLOYDSME": ("lloyds metals",),
    "GVT&D": ("ge vernova t&d", "ge vernova", "gvt&d"),
    "TIPSMUSIC": ("tips music",),
    "TANFACIND": ("tanfac",),
    "CHOICEIN": ("choice international",),
    "PICCADIL": ("piccadily agro", "piccadily"),
    "GRWRHITECH": ("garware hi-tech", "garware hi tech"),
    "BBOX": ("black box",),
    "THANGAMAYL": ("thangamayil",),
    "TDPOWERSYS": ("td power systems", "td power"),
    "USHAMART": ("usha martin",),
    "DEEPAKNTR": ("deepak nitrite",),
    "CHOLAFIN": ("cholamandalam", "chola finance"),
    "IEX": ("indian energy exchange", "iex"),
    "ABFRL": ("aditya birla fashion", "abfrl"),
    "DRREDDY": ("dr. reddy", "dr reddy"),
    "CYIENTDLM": ("cyient dlm",),
    "M&M": ("mahindra & mahindra", "m&m"),
    "LT": ("larsen & toubro", "l&t"),
    "SBIN": ("state bank of india", "sbi"),
    "HDFCBANK": ("hdfc bank",),
    "ICICIBANK": ("icici bank",),
    "KOTAKBANK": ("kotak mahindra bank", "kotak bank"),
    "AXISBANK": ("axis bank",),
    "BAJFINANCE": ("bajaj finance",),
    "BHARTIARTL": ("bharti airtel", "airtel"),
    "SUNPHARMA": ("sun pharma",),
    "HINDUNILVR": ("hindustan unilever", "hul"),
    "TATAMOTORS": ("tata motors",),
    "TATASTEEL": ("tata steel",),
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
        r"\b(repo\s+hike|rate\s+hike|bps\s+hike|tightening|liquidity\s+deficit|inflation\s+may\s+breach|rbi\s+red\s+line)\b",
        -0.65,
        ["Private Banking", "Financials"],
        ["Financial Services", "Real Estate", "Automobiles", "Consumer Cyclical", "Consumer Electronics"],
        "Higher policy rates / inflation breach risk raise NBFC borrowing costs and temper leveraged auto/housing/durable demand",
    ),
    (
        r"\b(cpi\s+surges|inflation\s+rises|food\s+inflation|vegetable\s+prices|cpi\s+above\s+6%|retail\s+inflation\s+spikes)\b",
        -0.55,
        [],
        ["Consumer Defensive", "FMCG", "Financial Services", "Automobiles"],
        "Sticky food/retail inflation constrains RBI rate cuts and squeezes FMCG/discretionary input margins",
    ),
    (
        r"\b(gst\s+collection|gst\s+revenue|manufacturing\s+pmi|services\s+pmi|gdp\s+grows|gdp\s+beats|gdp\s+expands|grow\s+\d+(?:\.\d+)?%\s+in\s+fy|credit\s+growth)\b",
        0.58,
        ["Industrials", "Capital Goods", "Cables", "Cement", "Basic Materials", "Financials", "Private Banking", "Financial Services", "Consumer Cyclical", "Heavy Electrical Equipment", "Power"],
        [],
        "Expanding GDP, GST collections, and PMI prints confirm industrial, freight, power, and credit expansion",
    ),
    (
        r"\b(pli\s+scheme|atmanirbhar|import\s+substitution|defence\s+indigenisation|capex\s+outlay|budget\s+capex)\b",
        0.78,
        ["Industrials", "Capital Goods", "Defence", "Heavy Electrical Equipment", "Consumer Electronics", "Cables", "Basic Materials", "Iron & Steel Products"],
        [],
        "PLI capital subsidies and public capex outlays accelerate domestic order books and multi-year capacity scaling",
    ),
    (
        r"\b(crude\s+falls|oil\s+plunges|brent\s+drops|crude\s+below|oil\s+prices\s+ease)\b",
        0.62,
        ["Commodity Chemicals", "Basic Materials", "Oil & Gas Refining", "Automobiles", "Consumer Cyclical", "Aviation"],
        ["Energy", "Oil & Gas Exploration"],
        "Lower crude/feedstock costs expand gross margins for chemicals, paints, tyres, and downstream OMCs",
    ),
    (
        r"\b(crude\s+surges|oil\s+spikes|brent\s+rises|red\s+sea|freight\s+surcharge|shipping\s+costs)\b",
        -0.60,
        ["Energy", "Power"],
        ["Commodity Chemicals", "Basic Materials", "Automobiles", "Aviation", "Consumer Electronics", "Heavy Electrical Equipment"],
        "Higher crude and shipping freight inflate imported raw-material costs and pressure chemical/auto/aviation/equipment margins",
    ),
    (
        r"\b(rupee\s+falls|rupee\s+weakens|inr\s+depreciat|rupee\s+hits\s+low|rupee\s+slips)\b",
        0.55,
        ["Technology", "IT Services", "IT-Enabled Services", "Healthcare", "Pharmaceuticals"],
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
        ["Private Banking", "Financials", "Financial Services", "Technology", "IT Services", "Energy"],
        "Foreign institutional outflows trigger late-session block pressure in high-weightage index constituents",
    ),
    (
        r"\b(fii\s+inflow|fpi\s+buying|record\s+fpi|sip\s+inflow|cooling\s+volatility|india\s+vix\s+(?:sees|falls|drops|eases))\b",
        0.55,
        ["Private Banking", "Financials", "Financial Services", "Industrials", "Basic Materials", "Consumer Cyclical"],
        [],
        "Sustained FPI/SIP inflows and easing VIX support valuation expansion across large- and mid-cap leaders",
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
    (r"\b(cgst\s+penalty|gst\s+penalty|gst\s+demand|tax\s+penalty|tax\s+demand|penalty\s+order|regulatory\s+fine|imposes?\s+(?:a\s+)?penalty)\b", 0.62, "Tax/Penalty Notice", "Regulatory tax demand or penalty order adds overhang and cash/legal drag"),
    (r"\b(loss\s+widens|net\s+loss|pat\s+falls|profit\s+drops|earnings\s+miss|weak\s+q[1-4]|guidance\s+cut|revenue\s+dip|profit\s+dip|sales\s+dip|profit\s+slump|margin\s+dip)\b", 0.72, "Earnings/Guidance", "Profit/revenue drop, wider loss, or guidance cut pressures near-term price"),
    (r"\b(margin\s+compress|margin\s+pressure|cost\s+surge|order\s+cancel|plant\s+shutdown|usfda\s+warning)\b", 0.68, "Margin/Operations", "Margin compression, input cost spike, or plant/FDA disruption hurts profitability"),
    (r"\b(shares?|stock)\s+(?:fall|falls|fell|drop|drops|dropped|slip|slips|slipped|tumble|tumbles|plunge|plunges|tank|tanks|crash|crashes|slide|slides|sink|sinks)\s+(?:over\s+|nearly\s+|about\s+|around\s+|by\s+)?(?:[3-9]|\d{2})(?:\.\d+)?%", 0.68, "Sharp Sell-Off", "Headline flags an active sharp sell-off / profit-booking wave"),
    (r"\b(multi-?year\s+low|52-?week\s+low|all-?time\s+low|lower\s+circuit|extend(?:s|ed)?\s+slide|worst\s+(?:nifty|sensex|stock)\s+losers?)\b", 0.66, "Technical Breakdown", "New multi-year/52-week low or sustained slide signals weak demand"),
    (r"\b(promoter\s+sell|stake\s+sale|block\s+deal\s+discount|downgrades\s+to\s+sell|target\s+cut)\b", 0.60, "Supply/Rating", "Stake sale, block supply, or target cut adds selling pressure"),
]

# Granular rapid-rise / breakout catalyst patterns (regex -> (weight, tag, detail))
POSITIVE_CATALYST_PATTERNS: List[Tuple[str, float, str, str]] = [
    (r"\b(bags\s+(?:₹|rs\.?\s*)?[\d,\.]*\s*(?:cr|crore|bn|mn)?\s*order|wins\s+(?:₹|rs\.?\s*)?[\d,\.]*\s*(?:cr|crore|bn|mn)?\s*order|bags\s+order|wins\s+order|order\s+win|loa\s+received|mega\s+order|order\s+book\s+surges|contract\s+win|awards\s+[\d,]+\s*-?\s*(?:bus|mw|mwp|gw)\s+order|\d+(?:\.\d+)?\s*(?:mw|mwp|gw)\s+(?:order|project|contract|win|loa|solar|wind|ppa))\b", 0.85, "Order/Contract", "Fresh order win or expanding order book improves revenue visibility"),
    (r"\b(guidance\s+hiked|raises\s+guidance|hikes\s+fy\d+\s+guidance|strong\s+outlook|upward\s+revision)\b", 0.85, "Guidance Hike", "Upward revenue/PAT/volume guidance triggers re-rating"),
    (r"\b(pat\s+surges|profit\s+jumps|net\s+profit\s+doubles|record\s+pat|record\s+revenue|earnings\s+beat|blowout\s+q[1-4]|beats\s+estimates)\b", 0.80, "Earnings Beat", "Strong PAT/revenue beat or margin expansion supports momentum"),
    (r"\b(plans?\s+.*\bacquisition\b|to\s+acquire\b|acquires\s+|stake\s+hike|open\s+offer|strategic\s+(?:stake|investment)|promoter\s+(?:group\s+)?stake\s+rises|raises?\s+stake|buys?\s+stake)\b", 0.82, "M&A/Stake Hike", "Strategic acquisition, open offer, or promoter/institutional stake hike boosts demand"),
    (r"\b(upper\s+circuit|breakout|52-?week\s+high|all-?time\s+high|multi-?year\s+high|200\s*dma)\b", 0.72, "Price/Technical Breakout", "Price breakout above resistance/moving averages signals buyers in control"),
    (r"\b(shares?|stock)\s+(?:surge|surges|soar|soars|rally|rallies|jump|jumps|spike|spikes|zoom|zooms)\s+(?:over\s+|nearly\s+|about\s+|around\s+|by\s+)?(?:[4-9]|\d{2})(?:\.\d+)?%", 0.70, "Sharp Rally", "Strong headline-backed surge indicates heavy buyer momentum"),
    (r"\b(fii\s+buying|bulk\s+deal\s+buy|block\s+deal\s+buy|institutional\s+buying|mutual\s+fund\s+buys|volumes?\s+surge)\b", 0.75, "Institutional Flow", "Institutional accumulation or volume surge adds demand support"),
    (r"\b(rating\s+upgrade|upgrades\s+to\s+buy|target\s+hiked|initiates\s+with\s+buy|outperform)\b", 0.68, "Analyst/Credit Upgrade", "Brokerage target hike or credit rating upgrade attracts fresh flows"),
    (r"\b(debt\s+free|net\s+cash|buyback|bonus\s+issue|stock\s+split|pli\s+approval|capacity\s+expansion|declares\s+(?:interim\s+|final\s+|special\s+)?dividend|approves\s+.*dividend|dividend\s+payout)\b", 0.62, "Corporate Action/Capex", "Deleveraging, capacity expansion, declared dividend, buyback, split, or bonus acts as catalyst"),
]

# Broad NSE/BSE seed directory (merged with live NSE EQUITY_L.csv & BSE active list)
FALLBACK_NSE_UNIVERSE: Dict[str, str] = {
    "RELIANCE": "Reliance Industries", "HDFCBANK": "HDFC Bank", "ICICIBANK": "ICICI Bank",
    "SBIN": "State Bank of India", "BHARTIARTL": "Bharti Airtel", "ITC": "ITC",
    "LT": "Larsen & Toubro", "AXISBANK": "Axis Bank", "KOTAKBANK": "Kotak Mahindra Bank",
    "BAJFINANCE": "Bajaj Finance", "BAJAJFINSV": "Bajaj Finserv", "SUNPHARMA": "Sun Pharmaceutical",
    "MARUTI": "Maruti Suzuki India", "M&M": "Mahindra & Mahindra", "TMPV": "Tata Motors Passenger Vehicles", "TMCV": "Tata Motors Limited",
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
    StockProfile("SHILCHAR", "SHILCTECH.NS", "Shilchar Technologies", "Heavy Electrical Equipment", "HIGH_CAGR_WINNER", 3259.0, 3728.0, 51.0, 38.2, 41.5, 0.65, 0.90, 0.85, 0.15, False,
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
def fetch_demat_universe(out_dir: str = "output") -> Tuple[Dict[str, str], List[str]]:
    """
    Fetches ALL demat-eligible equities from BOTH NSE (`EQUITY_L.csv`) and BSE.
    Falls back to the cached `output/nse_universe.json` when NSE/BSE blocks cloud
    IPs (e.g. GitHub Actions) so Stage 1 still scans all ~2,470 NSE EQ stocks.
    """
    directory: Dict[str, str] = dict(FALLBACK_NSE_UNIVERSE)
    for st in COMPENDIUM_STOCKS:
        directory[st.symbol.upper()] = st.name
    nse_eq_symbols: List[str] = []
    seen_eq: Set[str] = set()
    cached_eq_symbols: List[str] = []

    cache_path = os.path.join(out_dir, "nse_universe.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as cf:
                cached = json.load(cf)
            for row in (cached.get("equities") or []):
                sym = str(row.get("symbol") or "").strip().upper()
                name = str(row.get("name") or "").strip()
                if sym and sym != "TATAMOTORS":
                    directory[sym] = name or sym
            for raw_sym in (cached.get("nse_eq_symbols") or []):
                sym = str(raw_sym).strip().upper()
                if sym and sym != "TATAMOTORS" and sym not in cached_eq_symbols and re.match(r"^[A-Z0-9&-]{2,15}$", sym):
                    cached_eq_symbols.append(sym)
        except Exception:
            pass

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
                    if series == "EQ" and sym not in seen_eq and re.match(r"^[A-Z0-9&-]{2,15}$", sym):
                        seen_eq.add(sym)
                        nse_eq_symbols.append(sym)
    except Exception:
        pass

    if not nse_eq_symbols:
        if cached_eq_symbols:
            nse_eq_symbols = list(cached_eq_symbols)
        else:
            # Build clean ticker list from cached NSE+BSE directory when live CSV is blocked
            nse_eq_symbols = [
                sym for sym in sorted(directory.keys())
                if re.match(r"^[A-Z][A-Z0-9&-]{1,14}$", sym) and "-RE" not in sym and not sym.isdigit()
            ][:2800]
    if not nse_eq_symbols:
        nse_eq_symbols = sorted(FALLBACK_NSE_UNIVERSE.keys())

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

    return directory, nse_eq_symbols


def fetch_all_demat_equities_directory() -> Dict[str, str]:
    directory, _ = fetch_demat_universe()
    return directory


def _scan_spark_batch(batch: List[str]) -> Tuple[List[Dict], bool]:
    encoded = ",".join(urllib.parse.quote(f"{s}.NS") for s in batch)
    url = f"https://query1.finance.yahoo.com/v7/finance/spark?symbols={encoded}&range=3mo&interval=1d"
    headers = {"User-Agent": "Mozilla/5.0"}

    for attempt in range(2):
        try:
            r = requests.get(url, timeout=8, headers=headers)
            if r.status_code == 429 and attempt == 0:
                time.sleep(0.6)
                continue
            if r.status_code != 200:
                return [], False
            items = (r.json().get("spark") or {}).get("result") or []
            parsed: List[Dict] = []
            for item in items:
                raw_sym = str(item.get("symbol") or "").upper()
                sym = re.sub(r"\.(NS|BO)$", "", raw_sym).strip()
                resps = item.get("response") or []
                if not sym or not resps:
                    continue
                resp0 = resps[0]
                meta = resp0.get("meta") or {}
                raw_closes = ((resp0.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
                closes = [float(c) for c in raw_closes if c is not None and float(c) > 0]
                if len(closes) < 20:
                    continue
                ltp = float(meta.get("regularMarketPrice") or closes[-1])
                vol = float(meta.get("regularMarketVolume") or 0.0)
                if ltp < 20.0 or vol <= 0.0:
                    continue
                daily_val_inr = ltp * vol
                if daily_val_inr < 1e7:  # require >= ₹1 Cr daily traded value (liquid demat stock)
                    continue
                prev = closes[-2]
                day_chg = ((ltp - prev) / prev) * 100.0 if prev else 0.0
                if abs(day_chg) > 25.0:  # skip corporate-action / split anomalies
                    continue
                base_5d = closes[-6] if len(closes) >= 6 else closes[0]
                base_1m = closes[-22] if len(closes) >= 22 else closes[0]
                base_3m = closes[0]
                ret_5d = ((ltp - base_5d) / base_5d) * 100.0 if base_5d else 0.0
                ret_1m = ((ltp - base_1m) / base_1m) * 100.0 if base_1m else 0.0
                ret_3m = ((ltp - base_3m) / base_3m) * 100.0 if base_3m else 0.0
                sma_20 = float(np.mean(closes[-20:]))
                sma_50 = float(np.mean(closes[-50:])) if len(closes) >= 50 else sma_20
                hi_20 = float(max(closes[-21:-1])) if len(closes) >= 21 else float(max(closes[:-1]))
                hi_52 = float(meta.get("fiftyTwoWeekHigh") or max(closes))
                pct_of_hi = (ltp / hi_52) if hi_52 > 0 else 0.5
                rsi = _compute_rsi_14(closes)

                # Short-term ("next days") quantitative breakout & trend score
                score = (
                    0.26 * (max(-15.0, min(15.0, day_chg)) / 4.0)
                    + 0.28 * (max(-25.0, min(25.0, ret_5d)) / 8.0)
                    + 0.24 * (max(-35.0, min(45.0, ret_1m)) / 15.0)
                    + 0.22 * (max(-45.0, min(70.0, ret_3m)) / 25.0)
                )
                if ltp > sma_20:
                    score += 0.45
                if ltp > sma_50:
                    score += 0.40
                if sma_20 > sma_50:
                    score += 0.35
                if ltp > hi_20 and day_chg > 0:
                    score += 0.45
                if pct_of_hi >= 0.72:
                    score += 0.50 * min(1.0, (pct_of_hi - 0.65) / 0.35)
                elif pct_of_hi < 0.45:
                    score -= 0.45
                if rsi is not None:
                    if 52.0 <= rsi <= 74.0:
                        score += 0.40
                    elif rsi > 82.0:
                        score -= 0.50
                    elif rsi < 30.0:
                        score -= 0.25
                if daily_val_inr >= 5e8:  # >= ₹50 Cr liquidity
                    score += 0.45
                elif daily_val_inr >= 1e8:  # >= ₹10 Cr liquidity
                    score += 0.25

                # Fresh rapid-rise starter score (catches stocks JUST breaking out before +40% rally!)
                fresh_breakout = (
                    day_chg >= 2.0
                    and day_chg <= 16.0
                    and ltp >= hi_20 * 0.995
                    and ltp > sma_20
                    and daily_val_inr >= 5e7
                    and (rsi is None or rsi <= 78.0)
                )
                starter_score = (
                    day_chg * 0.8 + max(0.0, ret_5d) * 0.35 + (1.0 if ltp > sma_50 else 0.0)
                    + (0.8 if daily_val_inr >= 2e8 else 0.0)
                ) if fresh_breakout else -1.0

                parsed.append({
                    "symbol": sym,
                    "ltp": ltp,
                    "day_chg": day_chg,
                    "ret_5d": ret_5d,
                    "ret_1m": ret_1m,
                    "ret_3m": ret_3m,
                    "daily_val_inr": daily_val_inr,
                    "score": score,
                    "fresh_breakout": fresh_breakout,
                    "starter_score": starter_score,
                })
            return parsed, True
        except Exception:
            if attempt == 0:
                time.sleep(0.4)
                continue
    return [], False


def scan_full_demat_universe(
    nse_eq_symbols: List[str],
    exclude_symbols: Set[str],
    top_n: int = 30,
    starter_n: int = 12,
    crash_n: int = 12,
) -> Tuple[List[str], List[str], Dict]:
    """
    Stage-1 scan across ALL active NSE EQ demat stocks (~2,470) via batched Yahoo spark calls.
    Returns (top_and_fresh_breakout_candidates, sharp_crash_candidates, scan_stats).
    """
    t0 = time.time()
    clean_syms = [s for s in nse_eq_symbols if s and s not in exclude_symbols and "-RE" not in s]
    batches = [clean_syms[i:i + 20] for i in range(0, len(clean_syms), 20)]

    rows: List[Dict] = []
    batches_ok = 0
    batches_failed = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_scan_spark_batch, b) for b in batches]
        for fut in as_completed(futs):
            try:
                batch_rows, ok = fut.result()
                if ok:
                    batches_ok += 1
                    rows.extend(batch_rows)
                else:
                    batches_failed += 1
            except Exception:
                batches_failed += 1

    # Top liquid profitable / trend leaders
    trend_picks = [
        r["symbol"]
        for r in sorted(rows, key=lambda x: x["score"], reverse=True)[:top_n]
    ]
    # Fresh rapid-rise breakout starters (just crossing 20-day high on strong liquidity!)
    starters = [
        r["symbol"]
        for r in sorted(
            [r for r in rows if r["fresh_breakout"] and r["symbol"] not in trend_picks],
            key=lambda x: x["starter_score"],
            reverse=True,
        )[:starter_n]
    ]
    top_picks = trend_picks + starters

    # Sharp liquid sell-offs across the full market for Fall Alerts
    crash_pool = [
        r for r in rows
        if r["daily_val_inr"] >= 5e7 and (r["day_chg"] <= -4.0 or r["ret_5d"] <= -10.0)
    ]
    crash_picks = [
        r["symbol"]
        for r in sorted(crash_pool, key=lambda x: (x["day_chg"] + 0.35 * x["ret_5d"]))[:crash_n]
    ]

    stats = {
        "scan_scope": "ALL_ACTIVE_NSE_EQ_DEMAT",
        "demat_universe_total": len(nse_eq_symbols),
        "batches_ok": batches_ok,
        "batches_failed": batches_failed,
        "demat_liquid_qualified": len(rows),
        "trend_candidates_selected": len(trend_picks),
        "fresh_breakout_starters_selected": len(starters),
        "top_candidates_selected": len(top_picks),
        "crash_candidates_selected": len(crash_picks),
        "elapsed_sec": round(time.time() - t0, 2),
        "status": "ok" if rows else "unavailable",
    }
    return top_picks, crash_picks, stats


def _strip_rss_publisher(raw_title: str) -> Tuple[str, str]:
    """HTML-unescape an RSS title and separate a trailing ' - Publisher' suffix."""
    text = re.sub(r"\s+", " ", html.unescape(raw_title or "")).strip()
    if " - " in text:
        head, tail = text.rsplit(" - ", 1)
        if 1 <= len(tail.split()) <= 6 and len(head) >= 12:
            return head.strip(), tail.strip()
    return text, ""


def _is_noise_headline(clean_title: str) -> bool:
    low = clean_title.lower()
    return any(re.search(pat, low) for pat in NOISE_HEADLINE_PATTERNS)


def _stock_match_phrases(stock: StockProfile) -> List[str]:
    phrases: List[str] = list(STOCK_ALIASES.get(stock.symbol.upper(), ()))
    raw_name = re.sub(r"\b(limited|ltd\.?|corp\.?|corporation|india|industries|pvt\.?|private)\b", "", stock.name, flags=re.IGNORECASE)
    raw_name = re.sub(r"\s+", " ", raw_name).strip(" ,.-").lower()
    if len(raw_name) >= 5 and raw_name not in GENERIC_PREFIX_WORDS and raw_name not in phrases:
        phrases.append(raw_name)
    words = [w.lower().strip(".,()") for w in re.split(r"[\s/]+", stock.name) if w.strip(".,()")]
    meaningful = [w for w in words if len(w) >= 3 and w not in ("the", "and", "india", "indian", "limited", "ltd", "corp", "corporation", "company", "industries", "enterprises", "technologies", "solutions", "services", "holdings", "international", "products", "infra", "infrastructure")]
    if len(meaningful) >= 2:
        pair = f"{meaningful[0]} {meaningful[1]}"
        if pair not in phrases:
            phrases.append(pair)
    elif len(meaningful) == 1 and len(meaningful[0]) >= 6 and meaningful[0] not in GENERIC_PREFIX_WORDS:
        if meaningful[0] not in phrases:
            phrases.append(meaningful[0])
    return phrases


def _is_headline_relevant_to_stock(title: str, stock: StockProfile) -> bool:
    clean_title, _ = _strip_rss_publisher(title)
    if not clean_title or _is_noise_headline(clean_title):
        return False
    low = clean_title.lower()
    sym_up = stock.symbol.upper()

    for excluded in STOCK_EXCLUDED_PHRASES.get(sym_up, ()):
        if excluded in low:
            return False

    # Explicit exchange ticker tag: NSE:SYM, BSE:SYM, (SYM)
    if re.search(rf"(?:nse:|bse:|\()\s*{re.escape(sym_up.lower())}\s*(?:\)|\b)", low):
        return True

    # Standalone ticker match only for non-ambiguous symbols (>=4 chars)
    if len(sym_up) >= 4 and sym_up not in AMBIGUOUS_TICKERS:
        if re.search(rf"\b{re.escape(sym_up.lower())}\b", low):
            return True

    for phrase in _stock_match_phrases(stock):
        if len(phrase) >= 4 and re.search(rf"\b{re.escape(phrase.strip())}\b", low):
            return True
    return False


def _fetch_nse_live_movers(
    directory: Dict[str, str],
    exclude_symbols: Set[str],
    limit_per_bucket: int = 12,
) -> Tuple[List[str], Dict]:
    """Fetch real Indian live gainers, losers, and most-active NSE equities."""
    found: List[str] = []
    stats = {"nse_gainers": 0, "nse_losers": 0, "nse_active": 0, "status": "unavailable"}

    def _is_valid_equity(sym: str, price: float) -> bool:
        if not sym or sym in exclude_symbols or sym in found:
            return False
        if "-RE" in sym or sym.endswith(("BE", "SM", "ST")) and sym not in directory:
            return False
        if not re.match(r"^[A-Z0-9&-]{2,15}$", sym):
            return False
        if sym in AMBIGUOUS_TICKERS:
            return False
        if price > 0 and price < 20.0:
            return False
        return sym in directory

    try:
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "application/json,text/plain,*/*",
            "Referer": "https://www.nseindia.com/",
        })
        try:
            sess.get("https://www.nseindia.com", timeout=5)
        except Exception:
            pass

        def _pull_bucket(url: str, key_name: str, sections: Tuple[str, ...], price_key: str) -> None:
            r = sess.get(url, timeout=7)
            if r.status_code != 200:
                return
            body = r.json()
            added = 0
            if sections:
                for sec in sections:
                    rows = (body.get(sec) or {}).get("data") or []
                    for row in rows:
                        if added >= limit_per_bucket:
                            break
                        sym = re.sub(r"\.(NS|BO)$", "", str(row.get("symbol") or "").strip().upper())
                        try:
                            px = float(row.get(price_key) or 0.0)
                        except Exception:
                            px = 0.0
                        if _is_valid_equity(sym, px):
                            found.append(sym)
                            added += 1
            else:
                rows = body.get("data") or []
                for row in rows:
                    if added >= limit_per_bucket:
                        break
                    sym = re.sub(r"\.(NS|BO)$", "", str(row.get("symbol") or "").strip().upper())
                    try:
                        px = float(row.get(price_key) or 0.0)
                    except Exception:
                        px = 0.0
                    if _is_valid_equity(sym, px):
                        found.append(sym)
                        added += 1
            stats[key_name] = added

        _pull_bucket(
            "https://www.nseindia.com/api/live-analysis-variations?index=gainers",
            "nse_gainers",
            ("FOSec", "NIFTY", "SecGtr20"),
            "ltp",
        )
        _pull_bucket(
            "https://www.nseindia.com/api/live-analysis-variations?index=loosers",
            "nse_losers",
            ("FOSec", "NIFTY", "SecGtr20"),
            "ltp",
        )
        _pull_bucket(
            "https://www.nseindia.com/api/live-analysis-most-active-securities?index=volume",
            "nse_active",
            (),
            "lastPrice",
        )
        if stats["nse_gainers"] or stats["nse_losers"] or stats["nse_active"]:
            stats["status"] = "ok"
    except Exception as exc:
        stats["status"] = f"error:{type(exc).__name__}"

    return found, stats


def discover_live_demat_movers(
    directory: Dict[str, str],
    market_feed_items: List[Tuple[str, Optional[float], str]],
    exclude_symbols: Set[str],
) -> Tuple[List[str], Dict]:
    nse_movers, stats = _fetch_nse_live_movers(directory, exclude_symbols, limit_per_bucket=10)
    discovered: List[str] = list(nse_movers)
    rss_added = 0

    # Safe fallback/supplement from publisher-stripped RSS titles (full multi-word company names only)
    for raw_title, _, _ in market_feed_items:
        if len(discovered) >= MAX_DYNAMIC_DISCOVERY:
            break
        clean_title, _ = _strip_rss_publisher(raw_title)
        low = clean_title.lower()
        for sym, name in STOCK_ALIASES.items():
            if sym in exclude_symbols or sym in discovered:
                continue
            if any(len(alias.strip()) >= 5 and re.search(rf"\b{re.escape(alias.strip())}\b", low) for alias in name):
                discovered.append(sym)
                rss_added += 1
                break
        if len(discovered) >= MAX_DYNAMIC_DISCOVERY:
            break
        # Match explicit NSE:SYMBOL or BSE:SYMBOL tags in business news headlines
        for m in re.findall(r"\b(?:NSE|BSE):([A-Z0-9&-]{2,15})\b", clean_title.upper()):
            if m in directory and m not in exclude_symbols and m not in discovered and m not in AMBIGUOUS_TICKERS:
                discovered.append(m)
                rss_added += 1

    stats["rss_movers"] = rss_added
    stats["total_discovered"] = min(len(discovered), MAX_DYNAMIC_DISCOVERY)
    return discovered[:MAX_DYNAMIC_DISCOVERY], stats


def load_user_selected_data(cli_tagged: str, out_dir: str) -> Tuple[List[str], Dict[str, float]]:
    """
    Loads up to 25 stocks tagged/selected by the user from `selected_stocks.json`.
    When `selected_stocks.json` exists and parses cleanly, ONLY those exact symbols
    are returned (even if empty []) — never auto-adding hardcoded defaults or removing user tags.
    """
    app_symbols: List[str] = []
    baselines: Dict[str, float] = {}
    file_loaded = False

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
                file_loaded = True
                break
            except Exception:
                pass

    if file_loaded:
        return app_symbols[:MAX_CUSTOM_SELECTED], baselines

    combined: List[str] = []
    for s in [x.strip() for x in (cli_tagged or "").split(",") if x.strip()]:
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
    ref_price = 0.0
    roce_pct: Optional[float] = None
    rev_growth_pct = 0.0
    pat_growth_pct = 0.0
    margin_signal = 0.0
    debt_health = 0.10
    governance_score = 0.60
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

                eg = info.get("earningsGrowth")
                if eg is None:
                    eg = info.get("earningsQuarterlyGrowth")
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
        key_2026_events=[f"Live NSE/BSE demat equity ({symbol}) evaluated via fundamentals, multi-source news & cause-effect engine"],
        key_historical_events=[],
        financial_numbers=fin_nums,
        event_impacts=impacts or ["Evaluated across live 6M technicals, multi-source news & 2015–2026 cause-and-effect rules"],
    )


# ---------------------------------------------------------------------------
# 4. LIVE MARKET DATA & TECHNICAL BREAKOUT / DISTRIBUTION DETECTOR
# ---------------------------------------------------------------------------
def _compute_rsi_14(closes: List[float]) -> Optional[float]:
    if len(closes) < 15:
        return None
    deltas = np.diff(closes[-15:])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(np.mean(gains))
    avg_loss = float(np.mean(losses))
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 1)


def _resolve_yf_via_search(stock: StockProfile) -> Optional[str]:
    """Fallback ticker lookup via Yahoo Finance search if both .NS and .BO fail."""
    query = urllib.parse.quote(stock.name or stock.symbol)
    url = f"https://query1.finance.yahoo.com/v1/finance/search?q={query}&quotesCount=5&newsCount=0"
    try:
        r = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            for q in (r.json().get("quotes") or []):
                sym = str(q.get("symbol") or "").upper()
                qtype = str(q.get("quoteType") or "").upper()
                if qtype == "EQUITY" and (sym.endswith(".NS") or sym.endswith(".BO")):
                    return sym
    except Exception:
        pass
    return None


def _fetch_yahoo_chart_ohlcv(yf_sym: str) -> Optional[Tuple[List[float], List[float], List[float], List[float]]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yf_sym)}?range=6mo&interval=1d"
    try:
        r = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        results = (r.json().get("chart") or {}).get("result") or []
        if not results:
            return None
        quote = ((results[0].get("indicators") or {}).get("quote") or [{}])[0]
        raw_c = quote.get("close") or []
        raw_l = quote.get("low") or []
        raw_h = quote.get("high") or []
        raw_v = quote.get("volume") or []
        closes: List[float] = []
        lows: List[float] = []
        highs: List[float] = []
        vols: List[float] = []
        for idx, c in enumerate(raw_c):
            if c is None or float(c) <= 0:
                continue
            cf = float(c)
            lf = float(raw_l[idx]) if idx < len(raw_l) and raw_l[idx] is not None else cf
            hf = float(raw_h[idx]) if idx < len(raw_h) and raw_h[idx] is not None else cf
            vf = float(raw_v[idx]) if idx < len(raw_v) and raw_v[idx] is not None else 0.0
            closes.append(cf)
            lows.append(lf)
            highs.append(hf)
            vols.append(vf)
        if len(closes) >= 2:
            return closes, lows, highs, vols
    except Exception:
        pass
    return None


def fetch_nifty_benchmark() -> Dict:
    """Fetch Nifty 50 (^NSEI) 6M history once per run for Relative Strength & market regime."""
    bench = {
        "nifty_last": 0.0,
        "nifty_5d_pct": 0.0,
        "nifty_1m_pct": 0.0,
        "nifty_3m_pct": 0.0,
        "nifty_above_50dma": False,
        "regime": "NEUTRAL",
    }
    ohlcv = _fetch_yahoo_chart_ohlcv("^NSEI")
    if ohlcv is not None:
        closes = ohlcv[0]
        if len(closes) >= 2:
            last = closes[-1]
            b5 = closes[-6] if len(closes) >= 6 else closes[0]
            b1m = closes[-22] if len(closes) >= 22 else closes[0]
            b3m = closes[-64] if len(closes) >= 64 else closes[0]
            sma50 = float(np.mean(closes[-50:])) if len(closes) >= 50 else float(np.mean(closes))
            r5 = ((last - b5) / b5) * 100.0 if b5 else 0.0
            r1m = ((last - b1m) / b1m) * 100.0 if b1m else 0.0
            r3m = ((last - b3m) / b3m) * 100.0 if b3m else 0.0
            above_50 = last >= sma50
            if r1m >= 2.0 and above_50:
                regime = "BULLISH"
            elif r1m <= -3.0 or (not above_50 and r5 <= -1.5):
                regime = "RISK_OFF"
            else:
                regime = "NEUTRAL"
            bench = {
                "nifty_last": round(last, 2),
                "nifty_5d_pct": round(r5, 2),
                "nifty_1m_pct": round(r1m, 2),
                "nifty_3m_pct": round(r3m, 2),
                "nifty_above_50dma": above_50,
                "regime": regime,
            }
    return bench


def fetch_live_market_snapshot(stock: StockProfile) -> Tuple[Dict, str]:
    fallback_ltp = stock.ref_price if stock.ref_price > 0 else 0.0
    data = {
        "ltp": fallback_ltp,
        "day_change_pct": 0.0,
        "ret_5d_pct": 0.0,
        "ret_1m_pct": 0.0,
        "ret_3m_pct": 0.0,
        "ret_6m_pct": 0.0,
        "pct_from_6m_high": 0.0,
        "vol_ratio": 1.0,
        "sma_20": fallback_ltp,
        "sma_50": fallback_ltp,
        "rsi_14": None,
        "atr_14_pct": None,
        "volatility_20d_pct": None,
        "close_pos_in_range": 0.5,
        "support_10d": round(fallback_ltp * 0.96, 2) if fallback_ltp else 0.0,
        "resistance_10d": round(fallback_ltp * 1.04, 2) if fallback_ltp else 0.0,
        "below_20dma": False,
        "below_50dma": False,
        "above_50dma": False,
        "golden_cross_20_50": False,
        "above_20dma_breakout": False,
        "broke_10d_low": False,
        "broke_20d_low": False,
        "broke_10d_high": False,
        "breakout_20d_high": False,
        "distribution_warning": False,
        "accumulation_breakout": False,
        "tech_warning_reasons": [],
        "tech_bullish_reasons": [],
        "source": "compendium_baseline",
    }
    resolved_yf = stock.yf_ticker

    def _populate_from_ohlcv(yf_sym: str, closes: List[float], lows: List[float], highs: List[float], vols: List[float]) -> None:
        nonlocal data, resolved_yf
        resolved_yf = yf_sym
        ltp = closes[-1]
        prev = closes[-2]
        base_5d = closes[-6] if len(closes) >= 6 else closes[0]
        base_1m = closes[-22] if len(closes) >= 22 else closes[0]
        base_3m = closes[-64] if len(closes) >= 64 else closes[0]
        base_6m = closes[0]
        day_chg = ((ltp - prev) / prev) * 100.0 if prev else 0.0
        ret_5d = ((ltp - base_5d) / base_5d) * 100.0 if base_5d else 0.0
        ret_1m = ((ltp - base_1m) / base_1m) * 100.0 if base_1m else 0.0
        ret_3m = ((ltp - base_3m) / base_3m) * 100.0 if base_3m else 0.0
        ret_6m = ((ltp - base_6m) / base_6m) * 100.0 if base_6m else 0.0
        high_6m = max(highs) if highs else max(closes)
        pct_from_high = ((ltp - high_6m) / high_6m) * 100.0 if high_6m else 0.0

        # Ignore incomplete/zero intraday volume bars so vol_ratio does not collapse to 0.0
        vol_ratio = 1.0
        if len(vols) >= 6 and vols[-1] > 0:
            prior_vols = [v for v in vols[-21:-1] if v > 0]
            if prior_vols:
                avg_vol = float(np.mean(prior_vols))
                if avg_vol > 0:
                    vol_ratio = float(vols[-1] / avg_vol)

        # ATR-14 % and annualized 20-day volatility for real stop-loss & risk-adjusted ranking
        atr_14_pct = None
        if len(closes) >= 15 and len(highs) == len(closes) and len(lows) == len(closes):
            trs = []
            for idx in range(-14, 0):
                h_i, l_i, pc = highs[idx], lows[idx], closes[idx - 1]
                trs.append(max(h_i - l_i, abs(h_i - pc), abs(l_i - pc)))
            if trs and ltp > 0:
                atr_14_pct = round((float(np.mean(trs)) / ltp) * 100.0, 2)

        vol_20d_pct = None
        if len(closes) >= 21:
            rets = np.diff(closes[-21:]) / np.array(closes[-21:-1])
            vol_20d_pct = round(float(np.std(rets)) * (252.0 ** 0.5) * 100.0, 1)

        # Close position within today's high-low range (1.0 = closed at highs, 0.0 = closed at lows)
        day_hi = highs[-1] if highs else ltp
        day_lo = lows[-1] if lows else ltp
        close_pos = round((ltp - day_lo) / (day_hi - day_lo), 2) if (day_hi - day_lo) > 0 else 0.5

        sma_20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else float(np.mean(closes))
        sma_50 = float(np.mean(closes[-50:])) if len(closes) >= 50 else sma_20
        rsi_14 = _compute_rsi_14(closes)
        prior_10d_low = float(min(lows[-11:-1])) if len(lows) >= 11 else float(min(lows[:-1]))
        prior_20d_low = float(min(lows[-21:-1])) if len(lows) >= 21 else prior_10d_low
        prior_10d_high = float(max(highs[-11:-1])) if len(highs) >= 11 else float(max(highs[:-1]))
        prior_20d_high = float(max(highs[-21:-1])) if len(highs) >= 21 else prior_10d_high

        below_20dma = ltp < (sma_20 * 0.985)
        below_50dma = len(closes) >= 50 and ltp < (sma_50 * 0.98)
        above_50dma = len(closes) >= 50 and ltp > (sma_50 * 1.01)
        golden_cross = len(closes) >= 50 and sma_20 > (sma_50 * 1.005)
        above_20dma_breakout = ltp > (sma_20 * 1.015) and day_chg > 0
        broke_10d_low = ltp < prior_10d_low
        broke_20d_low = len(lows) >= 21 and ltp < prior_20d_low
        broke_10d_high = ltp > prior_10d_high
        breakout_20d_high = len(highs) >= 21 and ltp > prior_20d_high and day_chg > 0
        distribution_warning = (
            (day_chg <= -1.5 and vol_ratio >= 1.55)
            or (day_chg <= -4.0 and vol_ratio >= 1.2)
            or (day_chg <= -2.5 and close_pos <= 0.20 and vol_ratio >= 1.3)
        )
        accumulation_breakout = (
            (day_chg >= 2.0 and vol_ratio >= 1.60 and close_pos >= 0.55)
            or (day_chg >= 3.5 and vol_ratio >= 1.80)
        )

        tech_warnings = []
        if distribution_warning:
            tech_warnings.append(f"Heavy selling / distribution: {day_chg:+.2f}% on {vol_ratio:.2f}x volume")
        if broke_20d_low:
            tech_warnings.append(f"Broke 20-day support low (₹{prior_20d_low:.2f})")
        elif broke_10d_low:
            tech_warnings.append(f"Broke 10-day support low (₹{prior_10d_low:.2f})")
        if below_20dma and day_chg < 0:
            tech_warnings.append(f"Trading below 20-DMA (₹{sma_20:.2f})")
        if below_50dma and ret_1m <= -5.0:
            tech_warnings.append(f"Below 50-DMA (₹{sma_50:.2f}) with 1M drop {ret_1m:+.1f}%")
        if day_chg <= -1.5 and close_pos <= 0.20:
            tech_warnings.append("Weak closing near day's low (sellers in control)")

        tech_bullish = []
        if accumulation_breakout:
            tech_bullish.append(f"Volume breakout: {day_chg:+.2f}% on {vol_ratio:.2f}x volume accumulation")
        if breakout_20d_high:
            tech_bullish.append(f"Cleared 20-day resistance high (₹{prior_20d_high:.2f})")
        elif broke_10d_high:
            tech_bullish.append(f"Cleared 10-day resistance high (₹{prior_10d_high:.2f})")
        if above_20dma_breakout:
            tech_bullish.append(f"Momentum above 20-DMA (₹{sma_20:.2f})")
        if golden_cross and above_50dma and day_chg > 0:
            tech_bullish.append(f"Trend aligned (20-DMA > 50-DMA ₹{sma_50:.2f})")

        data = {
            "ltp": round(ltp, 2),
            "day_change_pct": round(day_chg, 2),
            "ret_5d_pct": round(ret_5d, 2),
            "ret_1m_pct": round(ret_1m, 2),
            "ret_3m_pct": round(ret_3m, 2),
            "ret_6m_pct": round(ret_6m, 2),
            "pct_from_6m_high": round(pct_from_high, 2),
            "vol_ratio": round(vol_ratio, 2),
            "sma_20": round(sma_20, 2),
            "sma_50": round(sma_50, 2),
            "rsi_14": rsi_14,
            "atr_14_pct": atr_14_pct,
            "volatility_20d_pct": vol_20d_pct,
            "close_pos_in_range": close_pos,
            "support_10d": round(prior_10d_low, 2),
            "resistance_10d": round(prior_10d_high, 2),
            "below_20dma": below_20dma,
            "below_50dma": below_50dma,
            "above_50dma": above_50dma,
            "golden_cross_20_50": golden_cross,
            "above_20dma_breakout": above_20dma_breakout,
            "broke_10d_low": broke_10d_low,
            "broke_20d_low": broke_20d_low,
            "broke_10d_high": broke_10d_high,
            "breakout_20d_high": breakout_20d_high,
            "distribution_warning": distribution_warning,
            "accumulation_breakout": accumulation_breakout,
            "tech_warning_reasons": tech_warnings,
            "tech_bullish_reasons": tech_bullish,
            "source": "yfinance_live",
        }

    candidates = [stock.yf_ticker]
    if stock.yf_ticker.endswith(".NS"):
        candidates.append(f"{stock.symbol}.BO")
    elif stock.yf_ticker.endswith(".BO"):
        candidates.append(f"{stock.symbol}.NS")

    # 1. Primary: fast thread-safe Yahoo v8 chart JSON API
    for yf_sym in candidates:
        ohlcv = _fetch_yahoo_chart_ohlcv(yf_sym)
        if ohlcv is not None:
            _populate_from_ohlcv(yf_sym, *ohlcv)
            return data, resolved_yf

    # 2. Fallback: Yahoo symbol search (handles renames like SHILCHAR -> SHILCTECH.NS)
    searched = _resolve_yf_via_search(stock)
    if searched and searched not in candidates:
        ohlcv = _fetch_yahoo_chart_ohlcv(searched)
        if ohlcv is not None:
            _populate_from_ohlcv(searched, *ohlcv)
            return data, resolved_yf
        candidates.append(searched)

    # 3. Last-resort fallback: yfinance library
    try:
        import yfinance as yf
        for yf_sym in candidates:
            hist = yf.Ticker(yf_sym).history(period="6mo", interval="1d", timeout=7)
            if hist is not None and len(hist) >= 2:
                hist = hist.dropna(subset=["Close"])
                closes = [float(x) for x in hist["Close"].tolist() if x is not None and float(x) > 0]
                lows = [float(x) for x in hist["Low"].dropna().tolist() if x is not None]
                highs = [float(x) for x in hist["High"].dropna().tolist() if x is not None]
                vols = [float(x) for x in hist["Volume"].dropna().tolist() if x is not None]
                if len(closes) >= 2:
                    _populate_from_ohlcv(yf_sym, closes, lows, highs, vols)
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


def _title_tokens(clean_title: str) -> Set[str]:
    stop = {"the", "and", "for", "with", "that", "from", "after", "amid", "into", "over", "says", "said", "stock", "stocks", "share", "shares", "india", "indian", "today", "market", "report", "news", "live", "buy", "sell", "hold", "check", "what", "why", "how"}
    return {
        w for w in re.findall(r"[a-z0-9]{3,}", clean_title.lower())
        if w not in stop
    }


def _is_similar_story(tokens: Set[str], seen_clusters: List[Set[str]]) -> bool:
    if len(tokens) < 3:
        return False
    for prev in seen_clusters:
        union = len(tokens | prev)
        if union > 0 and (len(tokens & prev) / union) >= 0.50:
            return True
    return False


def fetch_market_wide_breakout_feed(now_ist: dt.datetime) -> Tuple[List[Tuple[str, Optional[float], str]], Dict[str, int]]:
    feeds = [
        ("Google News Market Catalysts", "https://news.google.com/rss/search?q=(NSE+OR+BSE)+stock+(%22order+win%22+OR+%22bags+order%22+OR+%22guidance%22+OR+%22profit+jumps%22+OR+%22upper+circuit%22+OR+%22crash%22+OR+%22sebi%22)+when:3d&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Google News India Macro", "https://news.google.com/rss/search?q=(%22RBI+repo%22+OR+%22India+CPI%22+OR+%22inflation%22+OR+%22GST+collection%22+OR+%22India+GDP%22+OR+%22FII%22+OR+%22crude+oil%22+OR+%22rupee%22)+India+when:3d&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Economic Times Markets", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
        ("Livemint Markets", "https://www.livemint.com/rss/markets"),
        ("Business Standard Markets", "https://www.business-standard.com/rss/markets-106.rss"),
        ("Moneycontrol Markets", "https://www.moneycontrol.com/rss/marketreports.xml"),
    ]
    collected: List[Tuple[str, Optional[float], str]] = []
    feed_counts: Dict[str, int] = {}
    for source_name, url in feeds:
        count = 0
        try:
            resp = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and resp.content:
                root = ET.fromstring(resp.content)
                for item in root.findall(".//item")[:30]:
                    title_el = item.find("title")
                    pub_el = item.find("pubDate")
                    raw_title = (title_el.text or "").strip() if title_el is not None else ""
                    clean_title, _ = _strip_rss_publisher(raw_title)
                    age_h = _parse_pub_age_hours(pub_el.text if pub_el is not None else "", now_ist)
                    if clean_title and (age_h is None or age_h <= 72.0):
                        collected.append((raw_title, age_h, source_name))
                        count += 1
        except Exception:
            pass
        feed_counts[source_name] = count
    return collected, feed_counts


def evaluate_macro_cause_effect_signals(
    stock: StockProfile,
    market_feed_items: List[Tuple[str, Optional[float], str]],
) -> Tuple[float, List[str]]:
    sector_low = stock.sector.lower()
    net_ce = 0.0
    notes: List[str] = []
    matched_rules = set()

    for raw_title, age_h, src in market_feed_items:
        clean_title, _ = _strip_rss_publisher(raw_title)
        low_t = clean_title.lower()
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
                    notes.append(f"Cause-Effect {sign_label} ({src}): \"{clean_title}\" -> {mechanism}")

    return round(max(-1.0, min(1.0, net_ce)), 3), notes[:4]


def _build_stock_search_name(stock: StockProfile) -> str:
    if stock.symbol.upper() == "IDEA":
        return "Vodafone Idea"
    if stock.symbol.upper() == "SHILCHAR":
        return "Shilchar Technologies"
    if stock.symbol.upper() == "CUPID":
        return "Cupid Limited"
    if stock.symbol.upper() == "DRL":
        return "Disha Resources"
    return stock.name if (stock.name and stock.name != stock.symbol) else stock.symbol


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
        for item in yf_news[:10]:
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
            if title and _is_headline_relevant_to_stock(title, stock):
                raw_items.append((title, age_h, "Yahoo Finance"))
    except Exception:
        pass

    search_name = _build_stock_search_name(stock)
    try:
        query_parts = f'"{search_name}"'
        if len(stock.symbol) >= 4 and stock.symbol.upper() not in AMBIGUOUS_TICKERS:
            query_parts = f'"{search_name}" OR "{stock.symbol}"'
        query = urllib.parse.quote(f'({query_parts}) (stock OR share OR NSE OR BSE) when:3d')
        rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"
        resp = requests.get(rss_url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code == 200 and resp.text:
            root = ET.fromstring(resp.text)
            for item in root.findall(".//item")[:10]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                title = (title_el.text or "").strip() if title_el is not None else ""
                age_h = _parse_pub_age_hours(pub_el.text if pub_el is not None else "", now_ist)
                if title and _is_headline_relevant_to_stock(title, stock):
                    raw_items.append((title, age_h, "Google News India"))
    except Exception:
        pass

    try:
        q2 = urllib.parse.quote(f'"{search_name}" (order OR profit OR results OR guidance OR SEBI OR penalty OR acquisition OR dividend OR crash OR surge) when:3d')
        rss_url2 = f"https://news.google.com/rss/search?q={q2}&hl=en-IN&gl=IN&ceid=IN:en"
        resp2 = requests.get(rss_url2, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
        if resp2.status_code == 200 and resp2.text:
            root2 = ET.fromstring(resp2.text)
            for item in root2.findall(".//item")[:8]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                title = (title_el.text or "").strip() if title_el is not None else ""
                age_h = _parse_pub_age_hours(pub_el.text if pub_el is not None else "", now_ist)
                if title and _is_headline_relevant_to_stock(title, stock):
                    raw_items.append((title, age_h, "Corporate Filings & Reports"))
    except Exception:
        pass

    for m_title, m_age, m_src in market_feed_items:
        if _is_headline_relevant_to_stock(m_title, stock):
            raw_items.append((m_title, m_age, m_src))

    seen_titles: Set[str] = set()
    neg_clusters: List[Set[str]] = []
    pos_clusters: List[Set[str]] = []
    neg_scores: List[float] = []
    pos_scores: List[float] = []
    neg_corroboration = 0
    pos_corroboration = 0
    neg_triggers: List[str] = []
    pos_triggers: List[str] = []
    headlines_out: List[str] = []
    extracted_nums: List[str] = []
    sources_hit: Set[str] = set()

    for raw_title, age_h, src in raw_items:
        clean_title, publisher = _strip_rss_publisher(raw_title)
        if not clean_title or _is_noise_headline(clean_title):
            continue
        key = clean_title.lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)

        if age_h is not None and age_h > 72.0:
            continue

        recency_mult = 1.0 if (age_h is None or age_h <= 24.0) else (0.82 if age_h <= 48.0 else 0.65)
        sources_hit.add(src)
        age_tag = f"{age_h:.1f}h ago" if age_h is not None else "recent"
        pub_suffix = f" ({publisher})" if publisher else ""
        headlines_out.append(f"[{src} · {age_tag}] {clean_title}{pub_suffix}")

        for n in _extract_numbers_from_text(clean_title):
            if n not in extracted_nums:
                extracted_nums.append(n)

        tokens = _title_tokens(clean_title)

        for pattern, weight, tag, detail in NEGATIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                if tag == "Technical Breakdown" and re.search(r"\b(climb|rebound|bounce|recover|rally|rallies|rise|rises|up)\b.*\b(from|off)\b.*\blow\b", key):
                    continue
                score = round(weight * recency_mult, 3)
                if _is_similar_story(tokens, neg_clusters):
                    neg_corroboration += 1
                else:
                    neg_clusters.append(tokens)
                    neg_scores.append(score)
                    neg_triggers.append(f"[{tag}] \"{clean_title}\" -> Impact: {detail}")
                break

        for pattern, weight, tag, detail in POSITIVE_CATALYST_PATTERNS:
            if re.search(pattern, key):
                if tag == "Order/Contract" and "order from " in key:
                    after_from = key.split("order from ", 1)[1]
                    if any(ph in after_from for ph in _stock_match_phrases(stock)):
                        continue
                score = round(weight * recency_mult, 3)
                if _is_similar_story(tokens, pos_clusters):
                    pos_corroboration += 1
                else:
                    pos_clusters.append(tokens)
                    pos_scores.append(score)
                    pos_triggers.append(f"[{tag}] \"{clean_title}\" -> Impact: {detail}")
                break

    ce_score, ce_notes = evaluate_macro_cause_effect_signals(stock, market_feed_items)

    net_news = 0.0
    neg_strength = 0.0
    pos_strength = 0.0
    if neg_scores:
        neg_strength = min(1.0, max(neg_scores) + 0.12 * (len(neg_scores) - 1) + min(0.15, 0.05 * neg_corroboration))
        net_news -= neg_strength
    if pos_scores:
        pos_strength = min(0.95, max(pos_scores) + 0.10 * (len(pos_scores) - 1) + min(0.12, 0.04 * pos_corroboration))
        net_news += pos_strength if not neg_scores else (0.45 * pos_strength)

    blended_news_shock = round(max(-1.0, min(1.0, 0.78 * net_news + 0.22 * ce_score)), 3)

    return {
        "scanned": True,
        "news_shock_score": blended_news_shock,
        "cause_effect_score": ce_score,
        "cause_effect_notes": ce_notes,
        "positive_news_strength": round(pos_strength, 3),
        "negative_news_strength": round(neg_strength, 3),
        "negative_triggers": neg_triggers[:5],
        "positive_triggers": pos_triggers[:5],
        "recent_headlines": headlines_out[:6],
        "extracted_news_numbers": extracted_nums[:10],
        "sources_checked": sorted(sources_hit) if sources_hit else ["Yahoo Finance", "Google News India", "Corporate Filings & Reports", "ET Markets", "Livemint", "Business Standard", "Moneycontrol"],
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

    # news_shock already blends 78% stock news + 22% macro cause-effect (avoid double-counting ce_score)
    news_shock = news_info.get("news_shock_score", 0.0)
    combined = max(
        -1.0,
        min(1.0, 0.28 * analog_score + 0.38 * micro_score + 0.34 * news_shock - drag_penalty),
    )
    return combined, matched_analogs[:5], (news_info.get("cause_effect_notes", []) + granular_notes)[:6]


def predict_horizons(
    stock: StockProfile,
    market: Dict,
    news_info: Dict,
    is_tagged: bool,
    is_custom: bool = False,
    tagged_baseline_price: Optional[float] = None,
    nifty_bench: Optional[Dict] = None,
) -> Dict:
    bench = nifty_bench or {}
    nifty_1m = float(bench.get("nifty_1m_pct") or 0.0)
    nifty_3m = float(bench.get("nifty_3m_pct") or 0.0)
    nifty_regime = str(bench.get("regime") or "NEUTRAL")

    event_score, analogs, granular_notes = compute_event_score(stock, news_info)

    roce_norm = 0.0
    if stock.roce_pct is not None:
        roce_norm = max(-0.8, min(1.0, (stock.roce_pct - 12.0) / 35.0))
    fund_score = max(-1.0, min(1.0, 0.45 * roce_norm + 0.35 * stock.margin_signal + 0.20 * stock.debt_health))

    is_live = market["source"] == "yfinance_live"
    rs_1m = round(market["ret_1m_pct"] - nifty_1m, 2) if is_live else 0.0
    rs_3m = round(market.get("ret_3m_pct", 0.0) - nifty_3m, 2) if is_live else 0.0
    close_pos = float(market.get("close_pos_in_range", 0.5))

    mom_raw = (
        0.18 * (market.get("ret_5d_pct", 0.0) / 8.0)
        + 0.30 * (market["ret_1m_pct"] / 15.0)
        + 0.18 * (market.get("ret_3m_pct", 0.0) / 25.0)
        + 0.20 * (market["day_change_pct"] / 4.0)
        + 0.14 * (rs_1m / 12.0)
    )
    if market.get("golden_cross_20_50") and market.get("above_50dma"):
        mom_raw += 0.10
    if market["day_change_pct"] >= 1.5 and close_pos >= 0.72:
        mom_raw += 0.08
    elif market["day_change_pct"] <= -1.5 and close_pos <= 0.22:
        mom_raw -= 0.08

    rsi = market.get("rsi_14")
    if rsi is not None and rsi > 80.0 and mom_raw > 0:
        mom_raw *= 0.78  # avoid chasing parabolic exhaustion spikes
    vol_boost = 1.15 if market["vol_ratio"] >= 1.5 else (0.85 if market["vol_ratio"] < 0.6 else 1.0)
    mom_score = max(-1.0, min(1.0, mom_raw * vol_boost))

    regime_adj = 0.08 if nifty_regime == "BULLISH" else (-0.08 if nifty_regime == "RISK_OFF" else 0.0)
    regime_score = (0.25 * stock.debt_health) - (0.30 * stock.regulatory_risk) + (0.15 if stock.cohort != "WEALTH_DESTROYER" else -0.25) + regime_adj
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
        # Small short-term catalyst nudge (avoid triple-counting news_shock already inside event_score)
        if h_key == "1W":
            composite += 0.18 * news_shock
        elif h_key == "1M":
            composite += 0.10 * news_shock

        if nifty_regime == "RISK_OFF" and composite > 0:
            composite *= 0.90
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
                    + max(0.0, -news_shock) * 22.0
                    + (4.0 if nifty_regime == "RISK_OFF" else 0.0),
                ),
            ),
            1,
        )
        confidence = round(
            max(30.0, min(90.0, 56.0 + abs(composite) * 22.0 + (8.0 if is_live else -14.0))),
            1,
        )

        horizon_forecasts[h_key] = {
            "trading_days": cfg["days"],
            "expected_return_pct": expected_ret_pct,
            "target_price": target_price,
            "downside_risk_pct": downside_prob,
            "confidence_pct": confidence,
        }

    # ATR-based dynamic stop-loss & risk-reward ratio (based on 1M expected upside vs stop distance)
    atr_pct = market.get("atr_14_pct")
    sup_10d = float(market.get("support_10d") or 0.0)
    suggested_stop_loss = None
    risk_reward_ratio = None
    if ltp > 0:
        atr_stop = ltp * (1.0 - max(0.035, min(0.11, (atr_pct or 3.0) * 1.8 / 100.0)))
        sup_stop = sup_10d * 0.99 if (0 < sup_10d < ltp) else atr_stop
        stop_val = max(atr_stop, sup_stop) if (sup_stop >= ltp * 0.89 and sup_stop <= ltp * 0.975) else atr_stop
        suggested_stop_loss = round(min(ltp * 0.975, max(ltp * 0.85, stop_val)), 2)
        stop_dist_pct = ((ltp - suggested_stop_loss) / ltp) * 100.0
        if stop_dist_pct > 0 and horizon_forecasts["1M"]["expected_return_pct"] > 0:
            risk_reward_ratio = round(horizon_forecasts["1M"]["expected_return_pct"] / stop_dist_pct, 2)

    neg_news_strength = news_info.get("negative_news_strength", 0.0)
    pre_fall_risk_score = 0.0
    pre_fall_risk_score += max(max(0.0, -news_shock), 0.75 * neg_news_strength) * 46.0
    pre_fall_risk_score += 18.0 if market.get("distribution_warning") else 0.0
    pre_fall_risk_score += 14.0 if market.get("broke_20d_low") else (10.0 if market.get("broke_10d_low") else 0.0)
    pre_fall_risk_score += 8.0 if (market.get("below_20dma") and market["day_change_pct"] < 0) else 0.0
    pre_fall_risk_score += 6.0 if (market.get("below_50dma") and market["ret_1m_pct"] <= -5.0) else 0.0
    pre_fall_risk_score += 6.0 if (market["day_change_pct"] <= -1.5 and close_pos <= 0.20) else 0.0
    pre_fall_risk_score += 6.0 if (is_live and rs_1m <= -8.0) else 0.0
    pre_fall_risk_score += 5.0 if (rsi is not None and rsi < 38.0 and market["day_change_pct"] < 0) else 0.0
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

    early_warning_flags: List[str] = []
    if market.get("distribution_warning"):
        early_warning_flags.append("HEAVY_SELLING_VOLUME")
    if market.get("broke_20d_low"):
        early_warning_flags.append("BROKE_20D_SUPPORT")
    elif market.get("broke_10d_low"):
        early_warning_flags.append("BROKE_10D_SUPPORT")
    if market.get("below_50dma") and market["ret_1m_pct"] <= -5.0:
        early_warning_flags.append("BELOW_50DMA_DOWNTREND")
    if market["day_change_pct"] <= -1.5 and close_pos <= 0.20:
        early_warning_flags.append("CLOSED_NEAR_DAY_LOW")
    if is_live and rs_1m <= -8.0:
        early_warning_flags.append("LAGGING_NIFTY_SHARPLY")
    if news_info.get("negative_triggers"):
        early_warning_flags.append("NEGATIVE_NEWS_CATALYST")

    fall_reasons: List[str] = []
    fall_reasons.extend(news_info.get("negative_triggers", []))
    fall_reasons.extend(market.get("tech_warning_reasons", []))
    fall_reasons.extend([n for n in news_info.get("cause_effect_notes", []) if "Headwind" in n])
    if is_live and rs_1m <= -8.0:
        fall_reasons.append(f"Underperforming Nifty 50 by {rs_1m:+.1f}% over 1M -> Impact: Relative weakness warning")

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

    # Volatility- & RS-adjusted profitability score for Top 20 ranking
    vol_20d = market.get("volatility_20d_pct")
    profit_score = (
        (0.30 * horizon_forecasts["1W"]["expected_return_pct"]
         + 0.30 * horizon_forecasts["1M"]["expected_return_pct"]
         + 0.25 * horizon_forecasts["3M"]["expected_return_pct"]
         + 0.15 * horizon_forecasts["6M"]["expected_return_pct"])
        * (horizon_forecasts["1M"]["confidence_pct"] / 100.0)
    )
    if profit_score > 0:
        if is_live and rs_1m >= 5.0:
            profit_score *= 1.08
        if market.get("golden_cross_20_50") and market.get("above_50dma"):
            profit_score *= 1.06
        if vol_20d is not None and vol_20d > 65.0:
            profit_score *= 0.88  # prefer cleaner risk-adjusted returns over erratic whipsaws
        if fall_warning_level in ("CRITICAL", "ELEVATED"):
            profit_score *= 0.35
        elif major_fall_alert:
            profit_score *= 0.65
    profit_score = round(profit_score, 2)

    pos_news_strength = news_info.get("positive_news_strength", 0.0)
    surge_radar_score = 0.0
    surge_radar_score += pos_news_strength * 36.0
    surge_radar_score += max(0.0, news_info.get("cause_effect_score", 0.0)) * 10.0
    surge_radar_score += 20.0 if market.get("accumulation_breakout") else 0.0
    surge_radar_score += 12.0 if market.get("breakout_20d_high") else (8.0 if market.get("broke_10d_high") else 0.0)
    surge_radar_score += 8.0 if market.get("above_20dma_breakout") else 0.0
    surge_radar_score += 6.0 if (market["day_change_pct"] >= 1.5 and close_pos >= 0.72) else 0.0
    surge_radar_score += 6.0 if (is_live and rs_1m >= 5.0 and market["day_change_pct"] >= 0.5) else 0.0
    surge_radar_score += max(0.0, horizon_forecasts["1W"]["expected_return_pct"]) * 3.0
    surge_radar_score += max(0.0, horizon_forecasts["1M"]["expected_return_pct"]) * 1.2
    surge_radar_score += max(0.0, fund_score) * 8.0
    if news_shock < 0:
        surge_radar_score *= 0.45

    # Prevent yesterday's positive headlines from putting a stock that is FALLING sharply today into Surge Radar!
    selling_override = (
        market["day_change_pct"] <= -3.5
        or (market["day_change_pct"] <= -2.0 and market["vol_ratio"] >= 1.5)
        or fall_warning_level in ("CRITICAL", "ELEVATED")
    )
    if selling_override:
        surge_radar_score *= 0.25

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
    if not selling_override:
        surge_reasons.extend(news_info.get("positive_triggers", []))
        surge_reasons.extend([n for n in news_info.get("cause_effect_notes", []) if "Tailwind" in n])
        surge_reasons.extend(market.get("tech_bullish_reasons", []))
        if is_live and rs_1m >= 5.0:
            surge_reasons.append(f"Beating Nifty 50 by {rs_1m:+.1f}% over 1M -> Impact: Relative institutional strength")
        if horizon_forecasts["1W"]["expected_return_pct"] >= 3.0:
            surge_reasons.append(f"Blended 1W upside +{horizon_forecasts['1W']['expected_return_pct']:.2f}% (Target ₹{horizon_forecasts['1W']['target_price']:.2f}) -> Impact: Short-term breakout upside")
        if stock.pat_growth_pct >= 50.0:
            surge_reasons.append(f"PAT growth +{stock.pat_growth_pct:.1f}% YoY -> Impact: Earnings compounding tailwind")

    rapid_rise_alert = (not selling_override) and (
        surge_radar_score >= 50.0
        or (pos_news_strength >= 0.60 and market["day_change_pct"] >= 1.0 and horizon_forecasts["1W"]["expected_return_pct"] >= 1.8)
        or (bool(market.get("accumulation_breakout")) and market["day_change_pct"] >= 4.5 and neg_news_strength < 0.3)
    )

    if fall_warning_level == "CRITICAL":
        entry_signal = "AVOID"
    elif fall_warning_level == "ELEVATED" or selling_override:
        entry_signal = "CAUTION"
    elif rapid_rise_alert and (market.get("breakout_20d_high") or market.get("accumulation_breakout")):
        entry_signal = "BREAKOUT"
    elif rapid_rise_alert or (profit_score >= 3.5 and is_live and rs_1m >= 3.0):
        entry_signal = "ACCUMULATION"
    elif profit_score >= 2.0 and not major_fall_alert:
        entry_signal = "MOMENTUM"
    else:
        entry_signal = "WATCH"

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
            f"RSI(14): {rsi}" if rsi is not None else "",
            f"ATR(14): {atr_pct}%" if atr_pct is not None else "",
            f"RS vs Nifty 1M: {rs_1m:+.1f}%" if is_live else "",
            f"Stop Loss: ₹{suggested_stop_loss}" if suggested_stop_loss is not None else "",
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
        "price_source": market["source"],
        "ltp": ltp,
        "tagged_baseline_price": tagged_baseline_price,
        "since_tagged_change_inr": since_tagged_change_inr,
        "since_tagged_change_pct": since_tagged_change_pct,
        "day_change_pct": market["day_change_pct"],
        "ret_5d_pct": market.get("ret_5d_pct", 0.0),
        "ret_1m_pct": market["ret_1m_pct"],
        "ret_3m_pct": market.get("ret_3m_pct", 0.0),
        "ret_6m_pct": market.get("ret_6m_pct", 0.0),
        "pct_from_6m_high": market.get("pct_from_6m_high", 0.0),
        "relative_strength_1m_vs_nifty": rs_1m,
        "relative_strength_3m_vs_nifty": rs_3m,
        "vol_ratio": market["vol_ratio"],
        "sma_20": market["sma_20"],
        "sma_50": market.get("sma_50", market["sma_20"]),
        "rsi_14": rsi,
        "atr_14_pct": atr_pct,
        "volatility_20d_pct": vol_20d,
        "close_pos_in_range": close_pos,
        "support_10d": market["support_10d"],
        "resistance_10d": market["resistance_10d"],
        "suggested_stop_loss": suggested_stop_loss,
        "risk_reward_ratio": risk_reward_ratio,
        "entry_signal": entry_signal,
        "early_warning_flags": early_warning_flags,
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
        "all_granular_numbers": all_numbers[:18],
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
    nifty_bench: Optional[Dict] = None,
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
        nifty_bench=nifty_bench,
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

    demat_directory, nse_eq_symbols = fetch_demat_universe(out_dir)
    selected_symbols, baselines = load_user_selected_data(tagged_cli, out_dir)
    tagged_set = set(selected_symbols)
    nifty_bench = fetch_nifty_benchmark()

    market_feed_items, feed_counts = fetch_market_wide_breakout_feed(now_ist)

    core_symbols = {s.symbol.upper() for s in COMPENDIUM_STOCKS}
    stage1_top, stage1_crashes, stage1_stats = scan_full_demat_universe(
        nse_eq_symbols,
        exclude_symbols=core_symbols | tagged_set,
        top_n=30,
        starter_n=12,
        crash_n=12,
    )
    stage1_set = set(stage1_top) | set(stage1_crashes)
    supp_movers, discovery_stats = discover_live_demat_movers(
        demat_directory,
        market_feed_items,
        exclude_symbols=core_symbols | tagged_set | stage1_set,
    )
    dynamic_movers: List[str] = []
    for sym in stage1_top + stage1_crashes + supp_movers[:10]:
        if sym not in dynamic_movers and sym not in core_symbols and sym not in tagged_set:
            dynamic_movers.append(sym)
    dynamic_movers = dynamic_movers[:MAX_DYNAMIC_DISCOVERY]

    extra_profiles: List[Tuple[StockProfile, bool]] = []
    for sym in selected_symbols:
        if sym not in core_symbols:
            extra_profiles.append((build_dynamic_stock_profile(sym, demat_directory, cohort="CUSTOM_DEMAT"), True))
    for sym in dynamic_movers:
        extra_profiles.append((build_dynamic_stock_profile(sym, demat_directory, cohort="UNIVERSAL_DEMAT"), False))

    raw_results: List[Dict] = []
    tasks: List[Tuple[StockProfile, bool]] = [(s, False) for s in COMPENDIUM_STOCKS] + extra_profiles

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_evaluate_profile, prof, tagged_set, baselines, market_feed_items, is_cust, nifty_bench): prof.symbol
            for prof, is_cust in tasks
        }
        for fut in as_completed(futures):
            try:
                raw_results.append(fut.result())
            except Exception:
                pass

    # Always preserve user-tagged stocks even if a quote temporarily fails
    all_results = [r for r in raw_results if (r.get("ltp") or 0.0) > 0 or r.get("is_tagged")]
    invalid_price_dropped = len(raw_results) - len(all_results)

    live_candidates = [
        r for r in all_results
        if (r.get("ltp") or 0.0) > 0
        and r.get("price_source") == "yfinance_live"
        and r.get("fall_warning_level") not in ("CRITICAL", "ELEVATED")
    ]
    live_only = [r for r in all_results if (r.get("ltp") or 0.0) > 0 and r.get("price_source") == "yfinance_live"]
    top_20_pool = live_candidates if len(live_candidates) >= 20 else (live_only or all_results)
    top_20_overall = sorted(top_20_pool, key=lambda x: x["profit_score"], reverse=True)[:20]

    # Dedicated "next days" (1W) risk-adjusted Top 20 excluding active crashes
    top_20_next_days = sorted(
        top_20_pool,
        key=lambda x: x["forecasts"]["1W"]["expected_return_pct"] * (x["forecasts"]["1W"]["confidence_pct"] / 100.0),
        reverse=True,
    )[:20]

    horizon_pool = live_only if len(live_only) >= 20 else all_results
    top_20_by_horizon = {
        h: sorted(
            (top_20_pool if h == "1W" else horizon_pool),
            key=lambda x: x["forecasts"][h]["expected_return_pct"],
            reverse=True,
        )[:20]
        for h in HORIZONS
    }

    news_surge_radar = sorted(
        [r for r in all_results if (r["surge_radar_score"] >= 34.0 or r["rapid_rise_alert"]) and r["entry_signal"] not in ("AVOID", "CAUTION")],
        key=lambda x: x["surge_radar_score"],
        reverse=True,
    )[:20]
    if not news_surge_radar:
        news_surge_radar = sorted(
            [r for r in all_results if r["entry_signal"] not in ("AVOID", "CAUTION")] or all_results,
            key=lambda x: x["surge_radar_score"],
            reverse=True,
        )[:15]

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

    data_quality = {
        "live_price_count": sum(1 for r in all_results if r.get("price_source") == "yfinance_live"),
        "fallback_price_count": sum(1 for r in all_results if r.get("price_source") != "yfinance_live"),
        "invalid_price_dropped": invalid_price_dropped,
        "stocks_with_headlines": sum(1 for r in all_results if r.get("recent_headlines")),
        "macro_ce_active_count": sum(1 for r in all_results if r.get("cause_effect_score", 0.0) != 0.0),
        "nifty_benchmark": nifty_bench,
        "stage1_scan": stage1_stats,
        "discovery": discovery_stats,
        "feeds": feed_counts,
        "tagged_count": len(tagged_details),
    }

    nse_dir_list = [{"symbol": k, "name": v} for k, v in sorted(demat_directory.items())]
    with open(os.path.join(out_dir, "nse_universe.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S %Z"),
                "total_demat_equities": len(nse_dir_list),
                "nse_eq_symbols": sorted(set(nse_eq_symbols)),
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
        "demat_scanned_count": stage1_stats.get("demat_universe_total", 0),
        "max_tagged_stocks": MAX_CUSTOM_SELECTED,
        "horizons_supported": ["1W", "1M", "3M", "6M"],
        "historical_events_indexed": len(HISTORICAL_EVENTS),
        "tracked_stocks_count": len(all_results),
        "custom_selected_symbols": selected_symbols,
        "data_quality": data_quality,
        "all_stocks": all_results,
        "top_20_profitable": top_20_overall,
        "top_20_next_days": top_20_next_days,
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
                "data_quality": data_quality,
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
    parser.add_argument("--tagged", type=str, default="", help="Optional comma-separated tickers (used only if selected_stocks.json is missing)")
    parser.add_argument("--out-dir", type=str, default="output", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    payload = run_cycle(args.tagged, args.out_dir)
    print(
        f"Run complete at {payload['generated_at_ist']} | Demat Directory: {payload['demat_directory_count']} | "
        f"Stage1 Scanned: {payload['demat_scanned_count']} | Evaluated: {payload['tracked_stocks_count']} | "
        f"Tagged ({len(payload['tagged_stocks_monitoring'])}/{payload['max_tagged_stocks']}) | "
        f"Top 20: {len(payload['top_20_profitable'])} | Surge Radar: {len(payload['news_surge_radar'])} | Fall Alerts: {len(payload['immediate_fall_alerts'])}"
    )


if __name__ == "__main__":
    main()
